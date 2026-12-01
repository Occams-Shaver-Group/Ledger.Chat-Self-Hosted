"""F3 — seed the live sandbox with three balanced demo companies.

Run it inside the API image, where the API, the Formance ledger and the seed
secret are reachable::

    docker compose exec -T accounting-api python -m scripts.sandbox_seed

The seed is **idempotent**: every request carries ``X-Sandbox-Seed-Secret``
(the sandbox guard's only bypass), companies are matched by their exact name,
and every journal has a deterministic ``uuid5`` idempotency key derived from
the entity id and the journal slug. Running it twice adds no company and no
journal.

Configuration (environment):

=========================  ========  =====================================
``API_BASE_URL``           optional  default ``http://127.0.0.1:8000``
``SANDBOX_OWNER_EMAIL``    required  the seed owner's login
``SANDBOX_OWNER_PASSWORD`` required  the seed owner's password
``SANDBOX_REDEEM_SECRET``  required  value of ``X-Sandbox-Seed-Secret``
``SANDBOX_SEED_DATE``      optional  ``YYYY-MM-DD``; today when unset
``FORNANCE_LEDGER_URL``    optional  polled at ``/_info`` when set
=========================  ========  =====================================

Amounts are integer minor units (pence/cents). Tax is ``round(net * rate)``
with **half-up** rounding, not Python's half-to-even ``round`` — the sum of a
journal's legs must balance exactly. The owner password and the JWT are never
printed. Success prints one JSON summary line to stdout; any failure prints a
JSON error line to stderr and exits non-zero.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

import httpx

#: Every request carries this header: the sandbox guard's only bypass.
SEED_HEADER = "X-Sandbox-Seed-Secret"

DEFAULT_API_BASE_URL = "http://127.0.0.1:8000"
HEALTH_TIMEOUT_SECONDS = 60.0
POLL_INTERVAL_SECONDS = 1.0
REQUEST_TIMEOUT_SECONDS = 60.0
PAGE_SIZE = 200

#: Account codes the seed posts against, resolved from the entity's own COA.
BANK_CODE = "1000"
REVENUE_CODE = "4000"
EXPENSE_CODE = "6400"
EQUITY_CODE = "3000"
EQUITY_FALLBACK_CODE = "3010"

#: Amounts in minor units (pence/cents) — this is a demo, not a real book.
CAPITAL_PENCE = 1_500_000
SALE_1_NET_PENCE = 100_000
SALE_2_NET_PENCE = 75_000
EXPENSE_PENCE = 30_000
PENDING_GROSS_PENCE = 90_000

#: Fictional identity shared by the three demo companies (CONTRACT-F3).
ADDRESS_LINE1 = "1 Demo Street"
CITY = "Demo City"
POSTCODE = "00000"
EMAIL = "demo@ledger-chat.com"
PHONE = "+00 0000 0000"

OWNER_DISPLAY_NAME = "Sandbox owner"


class SeedError(RuntimeError):
    """A refused or impossible step. The CLI prints it and exits non-zero."""


# ---------------------------------------------------------------------------
# Company specifications
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CompanySpec:
    """One demo company, exactly as CONTRACT-F3 fixes it."""

    key: str
    name: str
    jurisdiction: str
    legal_type: str
    framework: str
    currency: str
    tax_rate_bp: int
    tax_number: Optional[str]
    tax_states: tuple[str, ...]
    tax_code: str
    fiscal_year_start: str
    template: str
    bank_name: str
    company_number: str
    address_line1: str
    city: str
    postcode: str

    @property
    def vat_registered(self) -> bool:
        """A company with a tax number is VAT registered; the US one is not."""
        return self.tax_number is not None


COMPANIES: tuple[CompanySpec, ...] = (
    CompanySpec(
        key="us",
        name="DEMO — US Inc.",
        jurisdiction="US",
        legal_type="c_corp",
        framework="us-gaap",
        currency="USD",
        tax_rate_bp=800,
        tax_number=None,
        tax_states=("CA",),
        tax_code="2200",  # Sales Tax Payable in us_c_corp_accrual
        fiscal_year_start="01-01",
        template="us_c_corp_accrual",
        bank_name="Demo US Bank",
        company_number="DEMO-US",
        address_line1="1 Market Street",
        city="San Francisco",
        postcode="94105",
    ),
    CompanySpec(
        key="uk",
        name="DEMO — UK Ltd",
        jurisdiction="GB",
        legal_type="limited_company",
        framework="uk-gaap",
        currency="GBP",
        tax_rate_bp=2000,
        tax_number="GB999999999",
        tax_states=(),
        tax_code="2210",  # Output VAT
        fiscal_year_start="04-06",
        template="uk_limited_company_vat",
        bank_name="Demo UK Bank",
        company_number="DEMO-UK",
        address_line1="1 Finsbury Avenue",
        city="London",
        postcode="EC2M 2PF",
    ),
    CompanySpec(
        key="eu",
        name="DEMO — EU GmbH",
        jurisdiction="DE",
        legal_type="eu_limited",
        framework="ifrs",
        currency="EUR",
        tax_rate_bp=1900,
        tax_number="DE999999999",
        tax_states=(),
        tax_code="2210",  # Output VAT
        fiscal_year_start="01-01",
        template="eu_generic_ifrs",
        bank_name="Demo EU Bank",
        company_number="DEMO-EU",
        address_line1="Friedrichstraße 1",
        city="Berlin",
        postcode="10117",
    ),
)


# ---------------------------------------------------------------------------
# Arithmetic — integer minor units, half-up, exact
# ---------------------------------------------------------------------------

def round_half_up(numerator: int, denominator: int) -> int:
    """``numerator / denominator`` rounded half-up, in integer arithmetic.

    Python's ``round`` is half-to-even, so a tax of exactly half a minor unit
    would depend on the parity of the penny. ROUND_HALF_UP is ``floor(x + 1/2)``
    for non-negative values, i.e. ``(2n + d) // (2d)`` — exact, no float.
    """
    if numerator < 0 or denominator <= 0:
        raise ValueError(
            "round_half_up expects a non-negative numerator and a positive denominator"
        )
    return (2 * numerator + denominator) // (2 * denominator)


def tax_amount(net_pence: int, rate_bp: int) -> int:
    """Tax on a net amount at ``rate_bp`` basis points, rounded half-up."""
    if net_pence < 0 or rate_bp < 0:
        raise ValueError("tax_amount expects non-negative amounts")
    return round_half_up(net_pence * rate_bp, 10_000)


def net_from_gross(gross_pence: int, rate_bp: int) -> int:
    """The net inside a tax-inclusive gross, rounded half-up.

    The draft sells a round gross, so its net is derived from the gross and
    the tax is the exact remainder: ``net + tax == gross`` to the penny.
    """
    if gross_pence < 0 or rate_bp < 0:
        raise ValueError("net_from_gross expects non-negative amounts")
    return round_half_up(gross_pence * 10_000, 10_000 + rate_bp)


# ---------------------------------------------------------------------------
# Request payloads
# ---------------------------------------------------------------------------

def setup_payload(spec: CompanySpec) -> dict[str, Any]:
    """The initial-ledger setup: template, one zero-balance bank, registrations.

    ``template_name`` is explicit because the dedicated setup route does not
    resolve it; the resolved name is fixed by the contract's template column.
    """
    payload: dict[str, Any] = {
        "template_name": spec.template,
        "bank_accounts": [{"name": spec.bank_name, "opening_balance": 0}],
    }
    if spec.tax_states:
        payload["tax_registrations"] = list(spec.tax_states)
    return payload


def company_payload(spec: CompanySpec) -> dict[str, Any]:
    """The ``POST /api/v1/entities/`` body — fictional identity only."""
    payload: dict[str, Any] = {
        "name": spec.name,
        "legal_type": spec.legal_type,
        "framework": spec.framework,
        "fiscal_year_start": spec.fiscal_year_start,
        "jurisdiction": spec.jurisdiction,
        "currency": spec.currency,
        "vat_registered": spec.vat_registered,
        "company_number": spec.company_number,
        "address_line1": spec.address_line1,
        "city": spec.city,
        "postcode": spec.postcode,
        "email": EMAIL,
        "phone": PHONE,
        "setup": setup_payload(spec),
    }
    if spec.tax_number is not None:
        payload["vat_number"] = spec.tax_number
    return payload


# ---------------------------------------------------------------------------
# Journals
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class JournalLine:
    """One posting leg, by COA code, in minor units."""

    code: str
    debit: int = 0
    credit: int = 0

    def __post_init__(self) -> None:
        if self.debit < 0 or self.credit < 0:
            raise ValueError("posting amounts are non-negative integer minor units")
        if bool(self.debit) == bool(self.credit):
            raise ValueError("exactly one side of a posting must be positive")


@dataclass(frozen=True)
class JournalSpec:
    """A journal the seed guarantees exists, with its date offset and fate."""

    slug: str
    day_offset: int
    description: str
    lines: tuple[JournalLine, ...]
    post: bool = True

    @property
    def total_debits(self) -> int:
        return sum(line.debit for line in self.lines)

    @property
    def total_credits(self) -> int:
        return sum(line.credit for line in self.lines)

    def is_balanced(self) -> bool:
        return self.total_debits == self.total_credits > 0

    def line_for(self, code: str) -> JournalLine:
        for line in self.lines:
            if line.code == code:
                return line
        raise SeedError(f"journal {self.slug!r} has no line for account {code}")


def build_journals(
    spec: CompanySpec, *, equity_code: str = EQUITY_CODE
) -> tuple[JournalSpec, ...]:
    """The five journals per company: four to post, one draft.

    ``equity_code`` is resolved from the company's own COA (3000, falling
    back to 3010) — never guessed from the template's name.
    """
    rate = spec.tax_rate_bp
    sale_1_tax = tax_amount(SALE_1_NET_PENCE, rate)
    sale_2_tax = tax_amount(SALE_2_NET_PENCE, rate)
    pending_net = net_from_gross(PENDING_GROSS_PENCE, rate)
    pending_tax = PENDING_GROSS_PENCE - pending_net

    journals = (
        JournalSpec(
            slug="opening-capital",
            day_offset=-60,
            description="Opening capital",
            lines=(
                JournalLine(BANK_CODE, debit=CAPITAL_PENCE),
                JournalLine(equity_code, credit=CAPITAL_PENCE),
            ),
        ),
        JournalSpec(
            slug="sale-1",
            day_offset=-30,
            description="Sale — consulting services",
            lines=(
                JournalLine(BANK_CODE, debit=SALE_1_NET_PENCE + sale_1_tax),
                JournalLine(REVENUE_CODE, credit=SALE_1_NET_PENCE),
                JournalLine(spec.tax_code, credit=sale_1_tax),
            ),
        ),
        JournalSpec(
            slug="expense-1",
            day_offset=-12,
            description="Bank charges",
            lines=(
                JournalLine(EXPENSE_CODE, debit=EXPENSE_PENCE),
                JournalLine(BANK_CODE, credit=EXPENSE_PENCE),
            ),
        ),
        JournalSpec(
            slug="sale-2",
            day_offset=-3,
            description="Sale — support retainer",
            lines=(
                JournalLine(BANK_CODE, debit=SALE_2_NET_PENCE + sale_2_tax),
                JournalLine(REVENUE_CODE, credit=SALE_2_NET_PENCE),
                JournalLine(spec.tax_code, credit=sale_2_tax),
            ),
        ),
        JournalSpec(
            slug="pending-1",
            day_offset=-1,
            description="Pending approval — website project",
            lines=(
                JournalLine(BANK_CODE, debit=PENDING_GROSS_PENCE),
                JournalLine(REVENUE_CODE, credit=pending_net),
                JournalLine(spec.tax_code, credit=pending_tax),
            ),
            post=False,
        ),
    )

    for journal in journals:
        if not journal.is_balanced():
            raise SeedError(
                f"journal {spec.name!r}/{journal.slug}: debits "
                f"{journal.total_debits} != credits {journal.total_credits}"
            )
    return journals


def idempotency_key(entity_id: uuid.UUID, slug: str) -> uuid.UUID:
    """Deterministic key: the same journal always maps to the same UUID."""
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"ledger.chat/sandbox/{entity_id}/{slug}"
    )


def journal_date(seed_date: date, journal: JournalSpec) -> date:
    return seed_date + timedelta(days=journal.day_offset)


def transaction_payload(
    journal: JournalSpec,
    key: uuid.UUID,
    accounts: Mapping[str, uuid.UUID],
    effective_date: date,
) -> dict[str, Any]:
    """The ``POST /api/v1/transactions/`` body for one journal."""
    return {
        "description": journal.description,
        "effective_date": effective_date.isoformat(),
        "idempotency_key": str(key),
        "postings": [
            {
                "account_id": str(_account_id(accounts, line.code, journal.slug)),
                "debit_amount": line.debit,
                "credit_amount": line.credit,
            }
            for line in journal.lines
        ],
    }


def _account_id(
    accounts: Mapping[str, uuid.UUID], code: str, slug: str
) -> uuid.UUID:
    try:
        return accounts[code]
    except KeyError as exc:
        raise SeedError(
            f"journal {slug!r}: account code {code} is not in the resolved COA"
        ) from exc


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SeedConfig:
    """Everything the seed needs, resolved once from the environment."""

    api_base_url: str
    owner_email: str
    owner_password: str
    seed_secret: str
    seed_date: date
    formance_url: Optional[str] = None
    health_timeout: float = HEALTH_TIMEOUT_SECONDS
    poll_interval: float = POLL_INTERVAL_SECONDS

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "SeedConfig":
        values = os.environ if env is None else env
        missing = [
            name
            for name in (
                "SANDBOX_OWNER_EMAIL",
                "SANDBOX_OWNER_PASSWORD",
                "SANDBOX_REDEEM_SECRET",
            )
            if not (values.get(name) or "").strip()
        ]
        if missing:
            raise SeedError(
                "missing required environment variable(s): " + ", ".join(missing)
            )

        seed_date_raw = (values.get("SANDBOX_SEED_DATE") or "").strip()
        if seed_date_raw:
            try:
                seed_date = date.fromisoformat(seed_date_raw)
            except ValueError as exc:
                raise SeedError(
                    f"SANDBOX_SEED_DATE must be YYYY-MM-DD, got {seed_date_raw!r}"
                ) from exc
        else:
            seed_date = date.today()

        formance_url = (values.get("FORNANCE_LEDGER_URL") or "").strip() or None
        return cls(
            api_base_url=(
                (values.get("API_BASE_URL") or "").strip()
                or DEFAULT_API_BASE_URL
            ).rstrip("/"),
            owner_email=values["SANDBOX_OWNER_EMAIL"].strip(),
            owner_password=values["SANDBOX_OWNER_PASSWORD"],
            seed_secret=values["SANDBOX_REDEEM_SECRET"].strip(),
            seed_date=seed_date,
            formance_url=formance_url.rstrip("/") if formance_url else None,
        )


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

async def _send(
    client: httpx.AsyncClient,
    config: SeedConfig,
    method: str,
    path: str,
    **kwargs: Any,
) -> httpx.Response:
    """One request, with transport errors turned into a seed failure."""
    url = f"{config.api_base_url}{path}"
    try:
        return await client.request(
            method, url, timeout=REQUEST_TIMEOUT_SECONDS, **kwargs
        )
    except httpx.HTTPError as exc:
        raise SeedError(f"{method} {path}: transport error: {exc}") from exc


def _json(response: httpx.Response, what: str) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise SeedError(
            f"{what}: the API answered {response.status_code} with a non-JSON body"
        ) from exc


def _describe(response: httpx.Response) -> str:
    """A short, secret-free description of a refused response."""
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code}: {response.text[:200]}"
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        message = detail.get("message") or detail.get("type")
        return f"HTTP {response.status_code}: {message}"
    if detail is not None:
        return f"HTTP {response.status_code}: {detail}"
    return f"HTTP {response.status_code}: {str(body)[:200]}"


def approval_id_from(response: httpx.Response) -> Optional[str]:
    """The approval id of a 409 ``approval_required`` refusal, if this is one."""
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, dict) or detail.get("type") != "approval_required":
        return None
    value = detail.get("approval_id")
    return str(value) if value else None


async def _wait_for(
    client: httpx.AsyncClient,
    url: str,
    name: str,
    timeout: float,
    interval: float,
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    """Poll ``url`` until it answers 200, or fail after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    last = "no response"
    while True:
        try:
            response = await client.get(url, timeout=5.0)
            if response.status_code == 200:
                return
            last = f"HTTP {response.status_code}"
        except httpx.HTTPError as exc:
            last = exc.__class__.__name__
        if time.monotonic() >= deadline:
            raise SeedError(
                f"{name} did not become ready within {timeout:.0f}s ({last})"
            )
        await sleep(interval)


# ---------------------------------------------------------------------------
# Owner bootstrap
# ---------------------------------------------------------------------------

async def ensure_owner(client: httpx.AsyncClient, config: SeedConfig) -> str:
    """Log in as the owner, bootstrapping it on an empty deployment.

    The login is tried first because ``/auth/register`` answers **403**, not
    409, whenever the deployment already has users and the request carries no
    token: the route's admin check runs before it looks at the email. Only a
    401 from login means "no such user (or wrong password)", and on an empty
    deployment that is the signal to create the first — always owner — user.
    A role other than ``owner`` is fatal: the seed creates companies and must
    not run as a downgraded account.
    """
    login = await _login(client, config)
    if login.status_code == 200:
        return _owner_token(login, config)
    if login.status_code != 401:
        raise SeedError(
            f"owner login failed: {_describe(login)}; check "
            "SANDBOX_OWNER_EMAIL and SANDBOX_OWNER_PASSWORD"
        )

    record = {
        "email": config.owner_email,
        "password": config.owner_password,
        "display_name": OWNER_DISPLAY_NAME,
        "role": "owner",
    }
    registered = await _send(
        client, config, "POST", "/api/v1/auth/register", json=record
    )
    if registered.status_code != 201:
        raise SeedError(
            "the seed owner cannot log in and could not be registered: "
            f"{_describe(registered)}; an empty deployment bootstraps its first "
            "user, a non-empty one must already have SANDBOX_OWNER_EMAIL as an "
            "owner"
        )

    login = await _login(client, config)
    if login.status_code != 200:
        raise SeedError(
            f"the owner was created but login failed: {_describe(login)}"
        )
    return _owner_token(login, config)


async def _login(
    client: httpx.AsyncClient, config: SeedConfig
) -> httpx.Response:
    return await _send(
        client,
        config,
        "POST",
        "/api/v1/auth/login",
        json={
            "email": config.owner_email,
            "password": config.owner_password,
        },
    )


def _owner_token(response: httpx.Response, config: SeedConfig) -> str:
    payload = _json(response, "owner login")
    token = payload.get("access_token") if isinstance(payload, dict) else None
    user = payload.get("user") if isinstance(payload, dict) else None
    role = user.get("role") if isinstance(user, dict) else None
    if not token:
        raise SeedError("owner login returned no access_token")
    if role != "owner":
        raise SeedError(
            f"the login {config.owner_email!r} resolved to role {role!r}, "
            "not 'owner'; refusing to seed as a non-owner"
        )
    return str(token)


# ---------------------------------------------------------------------------
# Companies and their chart of accounts
# ---------------------------------------------------------------------------

async def _list_entities(
    client: httpx.AsyncClient, config: SeedConfig
) -> list[dict[str, Any]]:
    response = await _send(client, config, "GET", "/api/v1/entities/")
    if response.status_code != 200:
        raise SeedError(f"listing companies failed: {_describe(response)}")
    payload = _json(response, "company list")
    if not isinstance(payload, list):
        raise SeedError("company list: expected a JSON array")
    return [entity for entity in payload if isinstance(entity, dict)]


async def ensure_company(
    client: httpx.AsyncClient, config: SeedConfig, spec: CompanySpec
) -> tuple[uuid.UUID, bool]:
    """Return ``(entity_id, created)``; match by the exact contract name."""
    for entity in await _list_entities(client, config):
        if entity.get("name") == spec.name:
            identifier = entity.get("id")
            if not identifier:
                raise SeedError(f"company {spec.name!r} has no id in the listing")
            return uuid.UUID(str(identifier)), False

    response = await _send(
        client, config, "POST", "/api/v1/entities/", json=company_payload(spec)
    )
    if response.status_code != 201:
        raise SeedError(f"creating company {spec.name!r} failed: {_describe(response)}")
    payload = _json(response, f"create company {spec.name!r}")
    entity = payload.get("entity") if isinstance(payload, dict) else None
    if not isinstance(entity, dict) or not entity.get("id"):
        raise SeedError(f"creating company {spec.name!r} returned no entity id")
    resolved = payload.get("resolved_template")
    if resolved != spec.template:
        raise SeedError(
            f"creating company {spec.name!r} resolved COA template "
            f"{resolved!r}, expected {spec.template!r}"
        )
    setup = payload.get("setup")
    if not isinstance(setup, dict) or not setup.get("bank_account_ids"):
        raise SeedError(
            f"creating company {spec.name!r} returned no bank account; "
            "the initial-ledger setup did not complete"
        )
    return uuid.UUID(str(entity["id"])), True


async def ensure_setup(
    client: httpx.AsyncClient,
    config: SeedConfig,
    spec: CompanySpec,
    entity_id: uuid.UUID,
) -> None:
    """Run (or resume) the initial ledger for a company that already exists.

    ``GET /entities/`` does not expose ``setup_state``, so the available
    signal is the setup route itself: it resumes a partial setup and refuses
    a complete one with 409 "already set up", which is exactly the contract's
    "setup_state != complete" check.
    """
    response = await _send(
        client,
        config,
        "POST",
        f"/api/v1/entities/{entity_id}/setup",
        json=setup_payload(spec),
    )
    if response.status_code == 200:
        return
    if response.status_code == 409 and "already set up" in _describe(response):
        return
    raise SeedError(f"setup for {spec.name!r} failed: {_describe(response)}")


async def fetch_account_codes(
    client: httpx.AsyncClient,
    config: SeedConfig,
    entity_id: uuid.UUID,
    entity_name: str,
) -> dict[str, uuid.UUID]:
    """``GET /api/v1/coa/?entity_id=...`` → ``{code: account_id}``."""
    response = await _send(
        client,
        config,
        "GET",
        "/api/v1/coa/",
        params={"entity_id": str(entity_id)},
    )
    if response.status_code != 200:
        raise SeedError(
            f"chart of accounts for {entity_name!r} could not be read: "
            f"{_describe(response)}"
        )
    payload = _json(response, f"COA for {entity_name!r}")
    accounts = payload.get("accounts") if isinstance(payload, dict) else payload
    if not isinstance(accounts, list):
        raise SeedError(f"COA for {entity_name!r}: expected an array of accounts")
    codes: dict[str, uuid.UUID] = {}
    for account in accounts:
        if not isinstance(account, dict) or account.get("is_active") is False:
            continue
        code = str(account.get("code") or "").strip()
        identifier = account.get("id")
        if code and identifier:
            codes[code] = uuid.UUID(str(identifier))
    if not codes:
        raise SeedError(f"entity {entity_name!r}: the chart of accounts is empty")
    return codes


def resolve_accounts(
    codes: Mapping[str, uuid.UUID], entity_name: str, tax_code: str
) -> tuple[dict[str, uuid.UUID], str]:
    """Check the contract's required codes and pick the equity account.

    A missing code is fatal and names the entity and the code — the seed
    never substitutes a lookalike account.
    """
    for code in (BANK_CODE, REVENUE_CODE, EXPENSE_CODE, tax_code):
        if code not in codes:
            raise SeedError(
                f"entity {entity_name!r}: chart of accounts has no account "
                f"{code}; refusing to guess another account"
            )
    if EQUITY_CODE in codes:
        equity_code = EQUITY_CODE
    elif EQUITY_FALLBACK_CODE in codes:
        equity_code = EQUITY_FALLBACK_CODE
    else:
        raise SeedError(
            f"entity {entity_name!r}: chart of accounts has no equity account "
            f"{EQUITY_CODE} (fallback {EQUITY_FALLBACK_CODE})"
        )
    return dict(codes), equity_code


# ---------------------------------------------------------------------------
# Journals
# ---------------------------------------------------------------------------

async def find_transaction(
    client: httpx.AsyncClient,
    config: SeedConfig,
    key: uuid.UUID,
) -> Optional[dict[str, Any]]:
    """Find a transaction by idempotency key across the paged listing.

    The listing route is not entity-scoped, and the key is globally unique,
    so the key alone identifies the row.
    """
    offset = 0
    while True:
        response = await _send(
            client,
            config,
            "GET",
            "/api/v1/transactions/",
            params={"limit": PAGE_SIZE, "offset": offset},
        )
        if response.status_code != 200:
            raise SeedError(
                f"looking up journal {key} failed: {_describe(response)}"
            )
        payload = _json(response, "transaction list")
        transactions = (
            payload.get("transactions") if isinstance(payload, dict) else None
        ) or []
        for transaction in transactions:
            if not isinstance(transaction, dict):
                continue
            if str(transaction.get("idempotency_key") or "").lower() == str(key):
                return transaction
        total = int(payload.get("total") or 0) if isinstance(payload, dict) else 0
        offset += PAGE_SIZE
        if offset >= total:
            return None


async def ensure_journal(
    client: httpx.AsyncClient,
    config: SeedConfig,
    spec: CompanySpec,
    entity_id: uuid.UUID,
    journal: JournalSpec,
    accounts: Mapping[str, uuid.UUID],
) -> tuple[uuid.UUID, str, bool]:
    """Create the journal or reuse the one its idempotency key names.

    Returns ``(transaction_id, status, created)``. A 409 on create is the
    idempotency conflict (the only 409 this route raises): the existing row
    is looked up and its status decides whether it still needs posting.
    """
    key = idempotency_key(entity_id, journal.slug)
    body = transaction_payload(
        journal,
        key,
        accounts,
        journal_date(config.seed_date, journal),
    )
    response = await _send(
        client,
        config,
        "POST",
        "/api/v1/transactions/",
        params={"entity_id": str(entity_id)},
        json=body,
    )
    if response.status_code == 201:
        payload = _json(response, f"{spec.name!r}/{journal.slug} create")
        if not isinstance(payload, dict) or not payload.get("id"):
            raise SeedError(
                f"{spec.name!r}/{journal.slug}: create returned no transaction id"
            )
        return (
            uuid.UUID(str(payload["id"])),
            str(payload.get("status") or "draft"),
            True,
        )
    if response.status_code == 409:
        existing = await find_transaction(client, config, key)
        if existing is None:
            raise SeedError(
                f"{spec.name!r}/{journal.slug}: the API refused the journal as "
                "a duplicate but no transaction carries its idempotency key"
            )
        return (
            uuid.UUID(str(existing["id"])),
            str(existing.get("status") or ""),
            False,
        )
    raise SeedError(
        f"{spec.name!r}/{journal.slug}: creating the journal failed: "
        f"{_describe(response)}"
    )


async def post_journal(
    client: httpx.AsyncClient,
    config: SeedConfig,
    spec: CompanySpec,
    entity_id: uuid.UUID,
    transaction_id: uuid.UUID,
    journal: JournalSpec,
) -> None:
    """Post one draft, approving the threshold gate once when it asks.

    A solo owner is auto-approved when the gate creates the request, so the
    usual path is a plain 200. A 409 ``approval_required`` names the request;
    the owner decides it and the post is retried exactly once.
    """
    path = f"/api/v1/transactions/{transaction_id}/post"
    params = {"entity_id": str(entity_id)}
    response = await _send(client, config, "POST", path, params=params)
    if response.status_code == 200:
        return

    approval_id = approval_id_from(response)
    if response.status_code == 409 and approval_id is not None:
        approved = await _send(
            client,
            config,
            "POST",
            f"/api/v1/approvals/{approval_id}/approve",
            json={},
        )
        if approved.status_code != 200:
            raise SeedError(
                f"{spec.name!r}/{journal.slug}: approving {approval_id} "
                f"failed: {_describe(approved)}"
            )
        retry = await _send(client, config, "POST", path, params=params)
        if retry.status_code == 200:
            return
        raise SeedError(
            f"{spec.name!r}/{journal.slug}: posting still failed after the "
            f"approval decision: {_describe(retry)}"
        )

    raise SeedError(
        f"{spec.name!r}/{journal.slug}: posting failed: {_describe(response)}"
    )


# ---------------------------------------------------------------------------
# The seed
# ---------------------------------------------------------------------------

async def run(
    client: httpx.AsyncClient,
    config: SeedConfig,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Seed the sandbox and return the JSON summary dict."""
    await _wait_for(
        client,
        f"{config.api_base_url}/health",
        "the accounting API",
        config.health_timeout,
        config.poll_interval,
        sleep,
    )
    if config.formance_url:
        # The guard-bypass secret must never reach Formance: it is a hidden
        # header on this client, so the wait gets its own header-free request.
        await _wait_for(
            client,
            f"{config.formance_url}/_info",
            "Formance",
            config.health_timeout,
            config.poll_interval,
            sleep,
        )

    client.headers[SEED_HEADER] = config.seed_secret
    token = await ensure_owner(client, config)
    client.headers["Authorization"] = f"Bearer {token}"

    journals_created = 0
    drafts_left = 0
    companies: list[dict[str, Any]] = []

    for spec in COMPANIES:
        entity_id, entity_created = await ensure_company(client, config, spec)
        if not entity_created:
            await ensure_setup(client, config, spec, entity_id)

        codes = await fetch_account_codes(client, config, entity_id, spec.name)
        accounts, equity_code = resolve_accounts(codes, spec.name, spec.tax_code)

        company_journals = 0
        draft_id: Optional[str] = None
        for journal in build_journals(spec, equity_code=equity_code):
            transaction_id, status, created = await ensure_journal(
                client, config, spec, entity_id, journal, accounts
            )
            if created:
                journals_created += 1
                company_journals += 1

            if journal.post:
                if status == "draft":
                    await post_journal(
                        client, config, spec, entity_id, transaction_id, journal
                    )
                elif status not in ("posted", "reversed"):
                    raise SeedError(
                        f"{spec.name!r}/{journal.slug}: transaction is in "
                        f"status {status!r}, expected draft or posted"
                    )
            else:
                draft_id = str(transaction_id)
                if status == "draft":
                    drafts_left += 1

        companies.append(
            {
                "key": spec.key,
                "name": spec.name,
                "entity_id": str(entity_id),
                "created": entity_created,
                "journals_created": company_journals,
                "draft_id": draft_id,
            }
        )

    return {
        "companies": companies,
        "journals_created": journals_created,
        "drafts_left": drafts_left,
        "status": "ok",
    }


async def _run_with_client(config: SeedConfig) -> dict[str, Any]:
    # No default headers here: ``run`` adds the seed header only after the
    # API and Formance health probes, so the guard-bypass secret never
    # reaches another service on the network.
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS),
    ) as client:
        return await run(client, config)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point: one JSON summary line, or one JSON error line."""
    try:
        config = SeedConfig.from_env()
        summary = asyncio.run(_run_with_client(config))
    except SeedError as exc:
        print(
            json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
