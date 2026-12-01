"""F3 — the sandbox seed, exercised against a mocked HTTP transport.

No network: every request the seed makes is answered by :class:`FakeSandbox`,
which models just enough of the real API — entity create + setup, the COA,
the idempotency-key duplicate, the threshold gate's 409 and the approval
decision — to prove the contract:

* the three company specs (and their payloads) are exactly CONTRACT-F3's;
* idempotency keys are deterministic ``uuid5`` values;
* VAT/tax rounding is half-up and every journal balances to the penny;
* the owner bootstraps on an empty deployment and logs in as owner;
* a 409 ``approval_required`` is approved once and the post retried;
* a second run adds no company and no journal, and a run that dies mid-way
  resumes instead of duplicating.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest

# The full suite also imports the REPO-ROOT ``scripts`` package (the bugfix
# worker tests), which shadows ``api/scripts`` on sys.path. Load the seed by
# its file path so the import is the same module however the suite runs.
_SEED_PATH = Path(__file__).resolve().parents[2] / "scripts" / "sandbox_seed.py"
_SPEC = importlib.util.spec_from_file_location("sandbox_seed_under_test", _SEED_PATH)
assert _SPEC is not None and _SPEC.loader is not None
sandbox_seed = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = sandbox_seed  # dataclasses look their module up here
_SPEC.loader.exec_module(sandbox_seed)

COMPANIES = sandbox_seed.COMPANIES
SEED_HEADER = sandbox_seed.SEED_HEADER
SeedConfig = sandbox_seed.SeedConfig
SeedError = sandbox_seed.SeedError
build_journals = sandbox_seed.build_journals
company_payload = sandbox_seed.company_payload
find_transaction = sandbox_seed.find_transaction
idempotency_key = sandbox_seed.idempotency_key
net_from_gross = sandbox_seed.net_from_gross
round_half_up = sandbox_seed.round_half_up
run = sandbox_seed.run
run_with_client = sandbox_seed._run_with_client
setup_payload = sandbox_seed.setup_payload
tax_amount = sandbox_seed.tax_amount

SECRET = "test-seed-secret"
OWNER_EMAIL = "seed-owner@example.invalid"
OWNER_PASSWORD = "not-a-real-password"
TOKEN = "test-jwt-token"

TODAY = date(2026, 11, 30)

ENTITY_SETUP_RE = re.compile(r"^/api/v1/entities/([^/]+)/setup$")
TRANSACTION_POST_RE = re.compile(r"^/api/v1/transactions/([^/]+)/post$")
APPROVAL_APPROVE_RE = re.compile(r"^/api/v1/approvals/([^/]+)/approve$")

#: The COA every template provides (CONTRACT-F3's required codes + the
#: equity fallback). US tax is 2200 (Sales Tax Payable); the US template's
#: 2210 is Customer Deposits and must not be used for sales tax.
TEMPLATE_CODES = ("1000", "3000", "3010", "4000", "6400", "2200", "2210")


def _config(**overrides: Any) -> SeedConfig:
    values: dict[str, Any] = {
        "api_base_url": "http://api.test",
        "owner_email": OWNER_EMAIL,
        "owner_password": OWNER_PASSWORD,
        "seed_secret": SECRET,
        "seed_date": TODAY,
        "formance_url": "http://formance.test",
        "health_timeout": 0.0,
        "poll_interval": 0.0,
    }
    values.update(overrides)
    return SeedConfig(**values)


async def _no_sleep(_seconds: float) -> None:
    return None


class FakeSandbox:
    """A stateful stand-in for the API endpoints the seed uses."""

    def __init__(
        self,
        *,
        omit_codes: frozenset[str] = frozenset(),
        approval_pending_once: bool = False,
    ) -> None:
        self.omit_codes = set(omit_codes)
        self.approval_pending_once = approval_pending_once
        self.users: dict[str, dict[str, Any]] = {}
        self.entities: dict[str, dict[str, Any]] = {}
        self.transactions: dict[str, dict[str, Any]] = {}
        self.approvals: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.register_calls = 0
        self.login_calls = 0
        self.setup_requests = 0
        self.approve_calls = 0
        self.posted_count = 0
        self.health_status = 200
        self.fail_posts = False
        self.resolved_template_override: Optional[str] = None

    # -- plumbing ---------------------------------------------------------

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def add_user(self, email: str, password: str, role: str) -> None:
        self.users[email] = {
            "id": str(uuid.uuid4()),
            "email": email,
            "display_name": "Existing user",
            "password": password,
            "role": role,
            "is_active": True,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        method, path = request.method, request.url.path

        if path == "/health":
            return httpx.Response(self.health_status, json={"status": "ok"})
        if path == "/_info":
            return httpx.Response(200, json={"version": "v0"})

        if path == "/api/v1/auth/register" and method == "POST":
            return self._register(json.loads(request.content))
        if path == "/api/v1/auth/login" and method == "POST":
            return self._login(json.loads(request.content))

        if path == "/api/v1/entities/" and method == "GET":
            return httpx.Response(
                200,
                json=[self._entity_view(e) for e in self.entities.values()],
            )
        if path == "/api/v1/entities/" and method == "POST":
            return self._create_entity(json.loads(request.content))

        match = ENTITY_SETUP_RE.match(path)
        if match and method == "POST":
            self.setup_requests += 1
            return self._setup(match.group(1), json.loads(request.content))

        if path == "/api/v1/coa/" and method == "GET":
            return self._coa(request.url.params.get("entity_id"))

        if path == "/api/v1/transactions/" and method == "POST":
            return self._create_transaction(
                json.loads(request.content), request.url.params.get("entity_id")
            )
        if path == "/api/v1/transactions/" and method == "GET":
            return self._list_transactions(request.url.params)

        match = TRANSACTION_POST_RE.match(path)
        if match and method == "POST":
            return self._post(match.group(1), request.url.params.get("entity_id"))

        match = APPROVAL_APPROVE_RE.match(path)
        if match and method == "POST":
            return self._approve(match.group(1))

        return httpx.Response(404, json={"detail": f"no fake route for {method} {path}"})

    # -- auth -------------------------------------------------------------

    def _user_view(self, user: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in user.items() if key != "password"}

    def _register(self, body: dict[str, Any]) -> httpx.Response:
        self.register_calls += 1
        # The real route checks the admin right BEFORE the email: any
        # non-empty deployment without a token is a 403, never a 409.
        if self.users:
            return httpx.Response(
                403, json={"detail": "Registration requires an owner or admin"}
            )
        self.users[body["email"]] = {
            "id": str(uuid.uuid4()),
            "email": body["email"],
            "display_name": body.get("display_name", ""),
            "password": body["password"],
            "role": "owner",
            "is_active": True,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        return httpx.Response(201, json=self._user_view(self.users[body["email"]]))

    def _login(self, body: dict[str, Any]) -> httpx.Response:
        self.login_calls += 1
        user = self.users.get(body["email"])
        if user is None or user["password"] != body["password"]:
            return httpx.Response(401, json={"detail": "Invalid credentials"})
        return httpx.Response(
            200,
            json={
                "access_token": TOKEN,
                "token_type": "bearer",
                "user": self._user_view(user),
            },
        )

    # -- entities ---------------------------------------------------------

    def _entity_view(self, entity: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": entity["id"],
            "name": entity["name"],
            "currency": entity.get("currency", "GBP"),
            "is_active": True,
        }

    def _load_accounts(self, entity: dict[str, Any]) -> None:
        codes = [code for code in TEMPLATE_CODES if code not in self.omit_codes]
        entity["accounts"] = {code: str(uuid.uuid4()) for code in codes}
        entity["setup_state"] = "complete"
        entity["bank_accounts"] = [str(uuid.uuid4())]

    def _create_entity(self, body: dict[str, Any]) -> httpx.Response:
        if any(e["name"] == body["name"] for e in self.entities.values()):
            return httpx.Response(409, json={"type": "duplicate_entity"})
        entity = {
            "id": str(uuid.uuid4()),
            "name": body["name"],
            "currency": body.get("currency", "GBP"),
            "setup_state": "pending",
            "accounts": {},
            "bank_accounts": [],
            "payload": body,
        }
        self.entities[entity["id"]] = entity
        if body.get("setup") is not None:
            self._load_accounts(entity)
        return httpx.Response(
            201,
            json={
                "entity": self._entity_view(entity),
                "setup": {
                    "coa_count": len(entity["accounts"]),
                    "bank_account_ids": list(entity["bank_accounts"]),
                },
                "resolved_template": self.resolved_template_override
                or (body.get("setup") or {}).get("template_name"),
            },
        )

    def _setup(self, entity_id: str, body: dict[str, Any]) -> httpx.Response:
        entity = self.entities.get(entity_id)
        if entity is None:
            return httpx.Response(404, json={"detail": "entity not found"})
        if entity["setup_state"] == "complete":
            return httpx.Response(
                409,
                json={
                    "type": "setup_error",
                    "message": f"Entity '{entity_id}' is already set up",
                },
            )
        self._load_accounts(entity)
        return httpx.Response(
            200, json={"entity_id": entity_id, "coa_count": len(entity["accounts"])}
        )

    def _coa(self, entity_id: Optional[str]) -> httpx.Response:
        entity = self.entities.get(entity_id or "")
        if entity is None:
            return httpx.Response(404, json={"detail": "entity not found"})
        return httpx.Response(
            200,
            json={
                "accounts": [
                    {"id": account_id, "code": code, "is_active": True}
                    for code, account_id in entity["accounts"].items()
                ],
                "total": len(entity["accounts"]),
            },
        )

    # -- transactions -----------------------------------------------------

    def _transaction_view(self, transaction: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": transaction["id"],
            "description": transaction["description"],
            "idempotency_key": transaction["idempotency_key"],
            "status": transaction["status"],
            "effective_date": transaction["effective_date"],
            "total_amount": transaction["total_amount"],
            "postings": transaction["postings"],
        }

    def _create_transaction(
        self, body: dict[str, Any], entity_id: Optional[str]
    ) -> httpx.Response:
        for transaction in self.transactions.values():
            if transaction["idempotency_key"] == body["idempotency_key"]:
                return httpx.Response(
                    409,
                    json={
                        "detail": (
                            f"Idempotency key '{body['idempotency_key']}' already "
                            f"used by transaction '{transaction['id']}'"
                        )
                    },
                )
        transaction = {
            "id": str(uuid.uuid4()),
            "entity_id": entity_id,
            "description": body["description"],
            "effective_date": body["effective_date"],
            "idempotency_key": body["idempotency_key"],
            "postings": body["postings"],
            "total_amount": sum(
                posting.get("debit_amount", 0) for posting in body["postings"]
            ),
            "status": "draft",
            "approval": None,
        }
        self.transactions[transaction["id"]] = transaction
        return httpx.Response(201, json=self._transaction_view(transaction))

    def _list_transactions(self, params: httpx.QueryParams) -> httpx.Response:
        limit = int(params.get("limit") or 50)
        offset = int(params.get("offset") or 0)
        items = list(self.transactions.values())
        page = items[offset : offset + limit]
        return httpx.Response(
            200,
            json={
                "transactions": [self._transaction_view(t) for t in page],
                "total": len(items),
            },
        )

    def _post(self, transaction_id: str, entity_id: Optional[str]) -> httpx.Response:
        transaction = self.transactions.get(transaction_id)
        if transaction is None:
            return httpx.Response(404, json={"detail": "transaction not found"})
        if self.fail_posts:
            return httpx.Response(500, json={"detail": "posting backend is down"})
        if transaction["entity_id"] != entity_id:
            return httpx.Response(403, json={"detail": "scope mismatch"})
        if transaction["status"] == "posted":
            return httpx.Response(422, json={"detail": "not in Draft"})

        if transaction["approval"] is None and self.approval_pending_once:
            self.approval_pending_once = False
            approval_id = str(uuid.uuid4())
            transaction["approval"] = {"id": approval_id, "status": "pending"}
            self.approvals[approval_id] = transaction
        if (
            transaction["approval"] is not None
            and transaction["approval"]["status"] != "approved"
        ):
            return httpx.Response(
                409,
                json={
                    "detail": {
                        "type": "approval_required",
                        "approval_id": transaction["approval"]["id"],
                        "message": "posting requires approval",
                    }
                },
            )

        transaction["status"] = "posted"
        self.posted_count += 1
        return httpx.Response(200, json=self._transaction_view(transaction))

    def _approve(self, approval_id: str) -> httpx.Response:
        transaction = self.approvals.get(approval_id)
        if transaction is None:
            return httpx.Response(404, json={"detail": "approval not found"})
        transaction["approval"]["status"] = "approved"
        self.approve_calls += 1
        return httpx.Response(200, json={"id": approval_id, "status": "approved"})


# ---------------------------------------------------------------------------
# Company specifications
# ---------------------------------------------------------------------------

def test_company_specs_match_the_contract() -> None:
    specs = {spec.key: spec for spec in COMPANIES}

    assert set(specs) == {"us", "uk", "eu"}
    us, uk, eu = specs["us"], specs["uk"], specs["eu"]

    assert (us.name, us.jurisdiction, us.legal_type, us.framework, us.currency) == (
        "DEMO — US Inc.",
        "US",
        "c_corp",
        "us-gaap",
        "USD",
    )
    assert (uk.name, uk.jurisdiction, uk.legal_type, uk.framework, uk.currency) == (
        "DEMO — UK Ltd",
        "GB",
        "limited_company",
        "uk-gaap",
        "GBP",
    )
    assert (eu.name, eu.jurisdiction, eu.legal_type, eu.framework, eu.currency) == (
        "DEMO — EU GmbH",
        "DE",
        "eu_limited",
        "ifrs",
        "EUR",
    )

    assert (us.tax_rate_bp, uk.tax_rate_bp, eu.tax_rate_bp) == (800, 2000, 1900)
    assert us.tax_number is None and us.tax_states == ("CA",)
    assert uk.tax_number == "GB999999999" and uk.tax_states == ()
    assert eu.tax_number == "DE999999999" and eu.tax_states == ()

    assert (
        us.fiscal_year_start,
        uk.fiscal_year_start,
        eu.fiscal_year_start,
    ) == ("01-01", "04-06", "01-01")
    assert (us.template, uk.template, eu.template) == (
        "us_c_corp_accrual",
        "uk_limited_company_vat",
        "eu_generic_ifrs",
    )
    assert (us.bank_name, uk.bank_name, eu.bank_name) == (
        "Demo US Bank",
        "Demo UK Bank",
        "Demo EU Bank",
    )
    assert (us.company_number, uk.company_number, eu.company_number) == (
        "DEMO-US",
        "DEMO-UK",
        "DEMO-EU",
    )
    assert len({spec.name for spec in COMPANIES}) == 3


def test_company_payloads_carry_only_the_fictional_identity() -> None:
    us, uk, _eu = COMPANIES

    us_payload = company_payload(us)
    assert us_payload["vat_registered"] is False
    assert "vat_number" not in us_payload
    assert us_payload["setup"]["tax_registrations"] == ["CA"]
    assert us_payload["setup"]["template_name"] == "us_c_corp_accrual"
    assert us_payload["setup"]["bank_accounts"] == [
        {"name": "Demo US Bank", "opening_balance": 0}
    ]

    uk_payload = company_payload(uk)
    assert uk_payload["vat_registered"] is True
    assert uk_payload["vat_number"] == "GB999999999"
    assert "tax_registrations" not in uk_payload["setup"]

    addresses = {
        "DEMO — US Inc.": ("1 Market Street", "San Francisco", "94105"),
        "DEMO — UK Ltd": ("1 Finsbury Avenue", "London", "EC2M 2PF"),
    }
    for payload in (us_payload, uk_payload):
        line1, city, postcode = addresses[payload["name"]]
        assert payload["address_line1"] == line1
        assert payload["city"] == city
        assert payload["postcode"] == postcode
        assert payload["email"] == "demo@ledger-chat.com"
        assert payload["phone"] == "+00 0000 0000"
        assert payload["company_number"].startswith("DEMO-")

    assert setup_payload(uk)["bank_accounts"][0]["opening_balance"] == 0


# ---------------------------------------------------------------------------
# Idempotency keys
# ---------------------------------------------------------------------------

def test_idempotency_keys_are_deterministic_uuid5() -> None:
    entity_id = uuid.UUID("11111111-2222-3333-4444-555555555555")

    key = idempotency_key(entity_id, "sale-1")

    assert key == uuid.uuid5(
        uuid.NAMESPACE_URL, f"ledger.chat/sandbox/{entity_id}/sale-1"
    )
    assert idempotency_key(entity_id, "sale-1") == key
    assert idempotency_key(entity_id, "sale-2") != key
    assert idempotency_key(uuid.uuid4(), "sale-1") != key


# ---------------------------------------------------------------------------
# Arithmetic
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("numerator", "denominator", "expected"),
    [
        (1, 2, 1),
        (3, 2, 2),
        (5, 2, 3),
        (1, 8, 0),
        (7, 8, 1),
        (10_000, 10_000, 1),
    ],
)
def test_round_half_up_rounds_exact_halves_up(
    numerator: int, denominator: int, expected: int
) -> None:
    assert round_half_up(numerator, denominator) == expected


def test_round_half_up_is_not_bankers_rounding() -> None:
    assert round(0.5) == 0
    assert round_half_up(1, 2) == 1
    assert round(1.5) == 2
    assert round_half_up(3, 2) == 2
    assert tax_amount(1, 5000) == 1


@pytest.mark.parametrize(
    ("key", "sale_1_tax", "sale_2_tax"),
    [
        ("us", 8_000, 6_000),
        ("uk", 20_000, 15_000),
        ("eu", 19_000, 14_250),
    ],
)
def test_journal_amounts_use_the_contract_rates_and_balance(
    key: str, sale_1_tax: int, sale_2_tax: int
) -> None:
    spec = next(s for s in COMPANIES if s.key == key)
    journals = {journal.slug: journal for journal in build_journals(spec)}

    sale_1 = journals["sale-1"]
    assert sale_1.line_for("1000").debit == 100_000 + sale_1_tax
    assert sale_1.line_for("4000").credit == 100_000
    assert sale_1.line_for(spec.tax_code).credit == sale_1_tax

    sale_2 = journals["sale-2"]
    assert sale_2.line_for("1000").debit == 75_000 + sale_2_tax
    assert sale_2.line_for("4000").credit == 75_000
    assert sale_2.line_for(spec.tax_code).credit == sale_2_tax

    opening = journals["opening-capital"]
    assert opening.line_for("1000").debit == 1_500_000
    assert opening.line_for("3000").credit == 1_500_000

    expense = journals["expense-1"]
    assert expense.line_for("6400").debit == 30_000
    assert expense.line_for("1000").credit == 30_000

    pending = journals["pending-1"]
    pending_net = pending.line_for("4000").credit
    pending_tax = pending.line_for(spec.tax_code).credit
    assert pending.line_for("1000").debit == 90_000
    assert pending_net + pending_tax == 90_000
    assert pending_net == net_from_gross(90_000, spec.tax_rate_bp)

    for journal in journals.values():
        assert journal.is_balanced()
        assert journal.total_debits == journal.total_credits > 0


def test_equity_falls_back_to_3010_and_the_draft_is_never_posted() -> None:
    spec = COMPANIES[1]
    journals = build_journals(spec, equity_code="3010")

    opening = next(journal for journal in journals if journal.slug == "opening-capital")
    assert opening.line_for("3010").credit == 1_500_000

    drafts = [journal for journal in journals if not journal.post]
    assert len(drafts) == 1
    assert drafts[0].slug == "pending-1"
    assert drafts[0].day_offset == -1
    assert drafts[0].description == "Pending approval — website project"

    assert [journal.day_offset for journal in journals] == [-60, -30, -12, -3, -1]
    assert {journal.slug for journal in journals if journal.post} == {
        "opening-capital",
        "sale-1",
        "expense-1",
        "sale-2",
    }


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def test_config_from_env_parses_the_seed_date() -> None:
    config = SeedConfig.from_env(
        {
            "SANDBOX_OWNER_EMAIL": OWNER_EMAIL,
            "SANDBOX_OWNER_PASSWORD": OWNER_PASSWORD,
            "SANDBOX_REDEEM_SECRET": SECRET,
            "SANDBOX_SEED_DATE": "2026-11-30",
            "API_BASE_URL": "http://api.test/",
        }
    )

    assert config.seed_date == date(2026, 11, 30)
    assert config.api_base_url == "http://api.test"
    assert config.formance_url is None
    assert config.owner_password == OWNER_PASSWORD


def test_config_from_env_names_missing_variables_without_values() -> None:
    with pytest.raises(SeedError) as excinfo:
        SeedConfig.from_env({"SANDBOX_OWNER_PASSWORD": OWNER_PASSWORD})

    message = str(excinfo.value)
    assert "SANDBOX_OWNER_EMAIL" in message
    assert "SANDBOX_REDEEM_SECRET" in message
    assert OWNER_PASSWORD not in message


def test_config_rejects_a_bad_seed_date() -> None:
    with pytest.raises(SeedError, match="YYYY-MM-DD"):
        SeedConfig.from_env(
            {
                "SANDBOX_OWNER_EMAIL": OWNER_EMAIL,
                "SANDBOX_OWNER_PASSWORD": OWNER_PASSWORD,
                "SANDBOX_REDEEM_SECRET": SECRET,
                "SANDBOX_SEED_DATE": "30/11/2026",
            }
        )


# ---------------------------------------------------------------------------
# The full seed against the fake API
# ---------------------------------------------------------------------------

async def test_seed_creates_three_companies_three_journals_and_a_draft() -> None:
    fake = FakeSandbox()

    summary = await run(fake.client(), _config(), sleep=_no_sleep)

    assert summary["status"] == "ok"
    assert [company["key"] for company in summary["companies"]] == ["us", "uk", "eu"]
    assert summary["journals_created"] == 15
    assert summary["drafts_left"] == 3
    assert all(company["created"] for company in summary["companies"])

    assert len(fake.entities) == 3
    assert sorted(entity["name"] for entity in fake.entities.values()) == sorted(
        spec.name for spec in COMPANIES
    )

    assert fake.register_calls == 1
    assert fake.login_calls == 2  # the empty-deployment 401, then the real login
    assert fake.setup_requests == 0  # setup arrived with the create
    assert fake.posted_count == 12
    assert len(fake.transactions) == 15
    assert sum(1 for t in fake.transactions.values() if t["status"] == "draft") == 3

    # Every API request carries the seed header; the health and Formance
    # probes must not, or the guard-bypass secret would reach another service.
    assert all(
        request.headers.get(SEED_HEADER.lower()) == SECRET
        for request in fake.requests
        if request.url.path.startswith("/api/")
    )
    assert all(
        request.headers.get(SEED_HEADER.lower()) is None
        for request in fake.requests
        if request.url.path in ("/health", "/_info")
    )
    authenticated = [
        request
        for request in fake.requests
        if request.url.path.startswith(("/api/v1/entities", "/api/v1/coa/"))
        or request.url.path.startswith("/api/v1/transactions/")
    ]
    assert authenticated
    assert all(
        request.headers.get("authorization") == f"Bearer {TOKEN}"
        for request in authenticated
    )

    # The summary never carries the password or the JWT.
    assert OWNER_PASSWORD not in json.dumps(summary)
    assert TOKEN not in json.dumps(summary)


async def test_journals_are_dated_relative_to_the_seed_date() -> None:
    fake = FakeSandbox()

    await run(fake.client(), _config(), sleep=_no_sleep)

    dates = {
        transaction["description"]: transaction["effective_date"]
        for transaction in fake.transactions.values()
    }
    assert dates["Opening capital"] == "2026-10-01"  # -60 days
    assert dates["Sale — consulting services"] == "2026-10-31"  # -30
    assert dates["Bank charges"] == "2026-11-18"  # -12
    assert dates["Sale — support retainer"] == "2026-11-27"  # -3
    assert dates["Pending approval — website project"] == "2026-11-29"  # -1


async def test_second_run_adds_no_company_and_no_journal() -> None:
    fake = FakeSandbox()
    client = fake.client()
    config = _config()

    first = await run(client, config, sleep=_no_sleep)
    second = await run(client, config, sleep=_no_sleep)

    assert first["journals_created"] == 15
    assert second["journals_created"] == 0
    assert second["drafts_left"] == 3
    assert all(company["created"] is False for company in second["companies"])

    assert len(fake.entities) == 3
    assert len(fake.transactions) == 15
    assert len({t["idempotency_key"] for t in fake.transactions.values()}) == 15
    assert fake.posted_count == 12

    # Second run: the owner logs in straight away; every existing company is
    # probed with the setup route and answers "already set up".
    assert fake.register_calls == 1
    assert fake.login_calls == 3
    assert fake.setup_requests == 3


async def test_posting_approves_once_and_retries_when_the_gate_asks() -> None:
    fake = FakeSandbox(approval_pending_once=True)

    summary = await run(fake.client(), _config(), sleep=_no_sleep)

    assert summary["status"] == "ok"
    assert fake.approve_calls == 1
    assert fake.posted_count == 12
    assert len(fake.approvals) == 1

    approve_requests = [
        request for request in fake.requests if request.url.path.endswith("/approve")
    ]
    assert len(approve_requests) == 1
    approval_id = approve_requests[0].url.path.split("/")[4]
    assert approval_id in fake.approvals

    post_requests = [
        request
        for request in fake.requests
        if request.url.path.endswith("/post")
    ]
    assert len(post_requests) == 13  # twelve posts + one retry


async def test_resume_after_a_failed_post_reuses_the_existing_journals() -> None:
    fake = FakeSandbox()
    fake.fail_posts = True
    client = fake.client()
    config = _config()

    with pytest.raises(SeedError, match="posting failed"):
        await run(client, config, sleep=_no_sleep)

    # The first journal was created, then its post failed: the seed stops
    # before creating anything else for that company.
    assert len(fake.transactions) == 1
    assert fake.posted_count == 0

    fake.fail_posts = False
    second = await run(client, config, sleep=_no_sleep)

    assert second["journals_created"] == 14  # the first company's remaining 4 + 10
    assert second["drafts_left"] == 3
    assert len(fake.transactions) == 15
    assert len({t["idempotency_key"] for t in fake.transactions.values()}) == 15
    assert fake.posted_count == 12


async def test_an_existing_unset_up_company_resumes_through_the_setup_route() -> None:
    fake = FakeSandbox()
    spec = COMPANIES[0]
    entity_id = str(uuid.uuid4())
    fake.entities[entity_id] = {
        "id": entity_id,
        "name": spec.name,
        "currency": spec.currency,
        "setup_state": "pending",
        "accounts": {},
        "bank_accounts": [],
        "payload": {},
    }

    summary = await run(fake.client(), _config(), sleep=_no_sleep)

    assert summary["companies"][0]["entity_id"] == entity_id
    assert summary["companies"][0]["created"] is False
    assert fake.setup_requests == 1
    assert len(fake.entities) == 3
    assert fake.posted_count == 12


async def test_missing_coa_code_fails_naming_the_entity_and_code() -> None:
    fake = FakeSandbox(omit_codes=frozenset({"2200"}))

    with pytest.raises(SeedError) as excinfo:
        await run(fake.client(), _config(), sleep=_no_sleep)

    message = str(excinfo.value)
    assert "DEMO — US Inc." in message
    assert "2200" in message
    assert fake.transactions == {}


async def test_find_transaction_pages_the_listing() -> None:
    fake = FakeSandbox()
    for index in range(205):
        transaction_id = str(uuid.uuid4())
        fake.transactions[transaction_id] = {
            "id": transaction_id,
            "entity_id": None,
            "description": f"filler {index}",
            "effective_date": "2026-01-01",
            "idempotency_key": str(uuid.uuid4()),
            "postings": [],
            "total_amount": 0,
            "status": "draft",
            "approval": None,
        }
    wanted = uuid.uuid4()
    last_id = str(uuid.uuid4())
    fake.transactions[last_id] = {
        "id": last_id,
        "entity_id": None,
        "description": "the one",
        "effective_date": "2026-01-01",
        "idempotency_key": str(wanted),
        "postings": [],
        "total_amount": 0,
        "status": "draft",
        "approval": None,
    }

    found = await find_transaction(fake.client(), _config(), wanted)

    assert found is not None and found["id"] == last_id


async def test_non_owner_login_is_a_hard_error() -> None:
    fake = FakeSandbox()
    fake.add_user(OWNER_EMAIL, OWNER_PASSWORD, "accountant")

    with pytest.raises(SeedError, match="not 'owner'"):
        await run(fake.client(), _config(), sleep=_no_sleep)

    assert fake.entities == {}


async def test_seed_waits_for_health_before_touching_the_api() -> None:
    fake = FakeSandbox()
    fake.health_status = 503

    with pytest.raises(SeedError, match="accounting API"):
        await run(fake.client(), _config(health_timeout=0.0), sleep=_no_sleep)

    assert fake.register_calls == 0
    assert fake.login_calls == 0


async def test_failures_never_echo_the_owner_password_or_token() -> None:
    fake = FakeSandbox()
    fake.add_user(OWNER_EMAIL, "a-different-password", "owner")

    with pytest.raises(SeedError) as excinfo:
        await run(fake.client(), _config(), sleep=_no_sleep)

    message = str(excinfo.value)
    assert OWNER_PASSWORD not in message
    assert TOKEN not in message


async def test_the_real_entrypoint_does_not_preset_the_seed_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production client must not carry the bypass header into probes."""
    fake = FakeSandbox()
    captured: dict[str, Any] = {}
    real_client = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        captured.update(kwargs)
        return real_client(transport=httpx.MockTransport(fake.handle))

    monkeypatch.setattr(sandbox_seed.httpx, "AsyncClient", factory)

    summary = await run_with_client(_config())

    assert summary["status"] == "ok"
    assert "headers" not in captured
    probes = [
        request
        for request in fake.requests
        if request.url.path in ("/health", "/_info")
    ]
    assert probes
    assert all(
        request.headers.get(SEED_HEADER.lower()) is None for request in probes
    )


async def test_a_wrong_resolved_template_is_a_hard_error() -> None:
    fake = FakeSandbox()
    fake.resolved_template_override = "uk_sole_trader_vat"

    with pytest.raises(SeedError, match="resolved COA template"):
        await run(fake.client(), _config(), sleep=_no_sleep)

    assert fake.transactions == {}
