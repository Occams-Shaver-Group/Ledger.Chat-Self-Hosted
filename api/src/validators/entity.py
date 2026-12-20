"""Pydantic schemas for Entity + initial-ledger setup (Contract F11)."""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from src.models.entity import (
    VALID_ACCOUNTING_BASES,
    VALID_FRAMEWORKS,
    VALID_TAX_SYSTEMS,
)
from src.services.jurisdiction_profiles import (
    JurisdictionProfile,
    JurisdictionProfileError,
    profile_for,
    validate_currency,
    validate_framework,
    validate_legal_type,
)
from src.validators.bank import BankAccountResponse
from src.validators.contact import EMAIL_MAX, _check_email_text
from src.validators.transaction import TransactionResponse

#: The fields whose value is one of a fixed set (F63 adds the last two).
_CHOICES: dict[str, tuple[str, ...]] = {
    "framework": VALID_FRAMEWORKS,
    "tax_system": VALID_TAX_SYSTEMS,
    "accounting_basis": VALID_ACCOUNTING_BASES,
}


def _choice(value: str, field_name: str) -> str:
    """Normalise and check a fixed-set field; a bad value is a 422."""
    normalized = value.strip().lower()
    allowed = _CHOICES[field_name]
    if normalized not in allowed:
        raise ValueError(f"{field_name} must be one of {', '.join(allowed)}")
    return normalized


#: ``MM-DD``; a real calendar date is not required (29 February is a valid
#: fiscal-year start in a leap year and the parser downstream only needs MM-DD).
_FISCAL_YEAR_RE = re.compile(r"^(\d{2})-(\d{2})$")


#: The only characters a Formance ledger name may contain (Kolega M31).
#: ``ledger_name`` is spliced into URL paths such as
#: ``{base}/{ledger}/transactions``; a name with ``/``, ``..`` or a query
#: character re-points the request at a different Formance resource. The
#: same shape the auto-derived ``entity-<hex>`` name already has.
_LEDGER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

#: Ledger names the platform owns and a company must never claim. ``main`` is
#: the legacy/global ledger the pre-entity rows are mirrored to; an entity
#: attaching to it would merge its book (and its parity check) with every
#: unscoped row.
RESERVED_LEDGER_NAMES = frozenset({"main"})


def validate_ledger_name(value: str) -> str:
    """Return ``value`` if it is a safe, unreserved ledger name; else raise.

    One rule for the API schema (:class:`EntityCreate`) and for the service
    that writes the column: a value that never passes through pydantic (a
    script, a test double, a future caller) must hit the same refusal.
    """
    if not _LEDGER_NAME_RE.fullmatch(value):
        raise ValueError(
            "ledger_name must match ^[a-z0-9][a-z0-9_-]{0,63}$ "
            "(lower-case letters, digits, '_' and '-'; it becomes a URL path "
            "segment in the Formance ledger)"
        )
    if value in RESERVED_LEDGER_NAMES:
        raise ValueError(
            f"ledger_name '{value}' is reserved for the platform's global "
            "ledger; choose another name"
        )
    return value


def _fiscal_year_format(value: str) -> str:
    """Return a validated ``MM-DD`` or raise.

    The single format rule, shared by CREATE (through :func:`_fiscal_year`)
    and by PATCH: nothing validated fiscal_year_start before F63-3, so an
    impossible month reached the report-period parser.
    """
    normalized = (value or "").strip()
    match = _FISCAL_YEAR_RE.match(normalized)
    if (
        match is None
        or not 1 <= int(match.group(1)) <= 12
        or not 1 <= int(match.group(2)) <= 31
    ):
        raise ValueError(
            "fiscal_year_start must be MM-DD with month 01-12 and day 01-31"
        )
    return normalized


def _fiscal_year(value: Optional[str], profile: JurisdictionProfile) -> str:
    """Return a validated ``MM-DD`` or the jurisdiction's default."""
    if value is None or not value.strip():
        return profile.fiscal_year_default
    return _fiscal_year_format(value)


def _entity_email(value: Optional[str]) -> Optional[str]:
    """Normalise/refuse an entity email before :class:`EmailStr` parses it.

    The entity email is the seller contact printed on invoices and used as
    the sender/contact when an invoice is e-mailed, so it reaches mail
    headers and documents. A CR/LF or any other control character is a
    header-injection shape; the rule is the same one the contact email path
    applies (``_check_email_text``), and a blank value means "no address"
    (the column is nullable) rather than an invalid empty string.
    """
    if isinstance(value, str) and not value.strip():
        return None
    return _check_email_text(value)


def _jurisdiction(value: str) -> str:
    """Normalise to upper case and require exactly two letters (ISO 3166-1)."""
    normalized = value.strip().upper()
    if len(normalized) != 2 or not normalized.isalpha():
        raise ValueError(
            "jurisdiction must be a 2-letter ISO 3166-1 alpha-2 code"
        )
    return normalized


class EntityCreate(BaseModel):
    """Schema for creating a new accounting entity."""

    name: str = Field(..., min_length=1, max_length=255)
    legal_type: str = Field(default="limited_company")
    framework: str = Field(default="uk-gaap")
    # F63-3 — None means "the jurisdiction's default", applied below. Before
    # this every entity got the UK tax year even when it was a US LLC.
    fiscal_year_start: Optional[str] = Field(default=None, max_length=5)
    # Year-end close: the reference date anchoring periods (e.g. incorporation
    # or first period date). On create it also drives the Ltd's default
    # fiscal_year_start (day after the ARD).
    accounting_reference_date: Optional[date] = None
    vat_registered: bool = False
    vat_number: Optional[str] = Field(default=None, max_length=20)
    vat_scheme: Optional[str] = Field(default=None, max_length=10)
    # None means "the jurisdiction's currency"; a provided value must match it.
    currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    ledger_name: Optional[str] = Field(default=None, max_length=64)
    # F63 — where and how the entity is taxed. UK defaults keep an old
    # client working unchanged.
    jurisdiction: str = Field(default="GB")
    tax_system: str = Field(default="vat")
    accounting_basis: str = Field(default="accrual")
    # F52 — the seller identity printed on invoices.
    address_line1: Optional[str] = Field(default=None, max_length=255)
    address_line2: Optional[str] = Field(default=None, max_length=255)
    city: Optional[str] = Field(default=None, max_length=100)
    postcode: Optional[str] = Field(default=None, max_length=20)
    # None means "the jurisdiction's name" (issue #15): the literal that used
    # to stand here made a US company print "United Kingdom" in the Company
    # tab and on every invoice. An explicit value stays free text.
    country: Optional[str] = Field(default=None, max_length=100)
    company_number: Optional[str] = Field(default=None, max_length=20)
    # The seller contact on invoices and in outbound invoice mail headers:
    # parsed and header-safe, never free text (CWE-113).
    email: Optional[EmailStr] = Field(default=None, max_length=EMAIL_MAX)
    phone: Optional[str] = Field(default=None, max_length=50)

    @field_validator("framework", "tax_system", "accounting_basis", mode="after")
    @classmethod
    def _valid_choice(cls, v: str, info) -> str:
        return _choice(v, info.field_name)

    @field_validator("email", mode="before")
    @classmethod
    def _valid_email(cls, v: Optional[str]) -> Optional[str]:
        return _entity_email(v)

    @field_validator("jurisdiction", mode="after")
    @classmethod
    def _valid_jurisdiction(cls, v: str) -> str:
        return _jurisdiction(v)

    @field_validator("ledger_name", mode="after")
    @classmethod
    def _valid_ledger_name(cls, v: Optional[str]) -> Optional[str]:
        """Constrain the Formance ledger name (Kolega M31).

        An omitted or blank value still means "derive it from the entity's
        id", exactly as before. A supplied one must be a safe URL path
        segment and must not claim a reserved platform ledger.
        """
        if v is None or not v.strip():
            return None
        return validate_ledger_name(v)

    @model_validator(mode="after")
    def _apply_jurisdiction_profile(self) -> EntityCreate:
        """Make every jurisdiction-dependent field agree, or raise a 422.

        The profile is the single source of truth: it supplies the currency,
        the fiscal year, the tax system and the printed postal country when
        omitted, and it refuses a legal type, framework or currency that
        belongs to another country. An unknown jurisdiction lists the
        supported codes in the message.
        """
        try:
            profile = profile_for(self.jurisdiction)
            self.legal_type = validate_legal_type(
                self.jurisdiction, self.legal_type
            )
            self.framework = validate_framework(self.jurisdiction, self.framework)
            if self.currency is None or not self.currency.strip():
                self.currency = profile.currency
            else:
                self.currency = validate_currency(self.jurisdiction, self.currency)
            if self.fiscal_year_start is None or not self.fiscal_year_start.strip():
                # Imported here, not at module scope: ``src.services.__init__``
                # pulls in services that import this validator, so a top-level
                # import would be circular when this module loads first.
                from src.services.fiscal_year_service import FiscalYearService

                self.fiscal_year_start = (
                    FiscalYearService.default_accounting_year_start(
                        self.jurisdiction,
                        self.legal_type,
                        self.accounting_reference_date,
                    )
                )
            else:
                self.fiscal_year_start = _fiscal_year_format(self.fiscal_year_start)
        except JurisdictionProfileError as exc:
            raise ValueError(str(exc)) from exc

        # Issue #15 — ``country`` is the seller address printed on invoices,
        # and it is free text: a caller that names one is obeyed (a US company
        # with a UK establishment prints the UK). What it must NOT do is fall
        # back to the UK literal for every jurisdiction, which is what marked
        # a US company as British in the Company tab.
        if self.country is None or not self.country.strip():
            self.country = profile.name
        else:
            self.country = self.country.strip()

        # Only an EXPLICIT tax_system is checked: omitting it (the old client)
        # means the profile decides. A US company must never land on UK VAT
        # just because the field had a "vat" default.
        if "tax_system" in self.model_fields_set:
            if self.tax_system != profile.tax_system:
                raise ValueError(
                    f"tax_system must be '{profile.tax_system}' for "
                    f"jurisdiction {profile.code}; got '{self.tax_system}'"
                )
        else:
            self.tax_system = profile.tax_system
        return self


class EntityUpdate(BaseModel):
    """Schema for partially updating an entity."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    legal_type: Optional[str] = None
    framework: Optional[str] = None
    fiscal_year_start: Optional[str] = Field(default=None, max_length=5)
    accounting_reference_date: Optional[date] = None
    vat_registered: Optional[bool] = None
    vat_number: Optional[str] = Field(default=None, max_length=20)
    vat_scheme: Optional[str] = Field(default=None, max_length=10)
    currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    is_active: Optional[bool] = None
    # F63 — NOT NULL columns, so an explicit null is refused here rather
    # than escaping to the database as a 500.
    jurisdiction: Optional[str] = None
    tax_system: Optional[str] = None
    accounting_basis: Optional[str] = None
    # F52 — the seller identity printed on invoices.
    address_line1: Optional[str] = Field(default=None, max_length=255)
    address_line2: Optional[str] = Field(default=None, max_length=255)
    city: Optional[str] = Field(default=None, max_length=100)
    postcode: Optional[str] = Field(default=None, max_length=20)
    country: Optional[str] = Field(default=None, max_length=100)
    company_number: Optional[str] = Field(default=None, max_length=20)
    # Same header-safe address rule as CREATE (CWE-113).
    email: Optional[EmailStr] = Field(default=None, max_length=EMAIL_MAX)
    phone: Optional[str] = Field(default=None, max_length=50)
    # D8 caveat — set true for a migrated stock-holding entity whose COGS is
    # not calculated; cleared only when the entity has managed inventory items.
    inventory_unmanaged: Optional[bool] = None

    @field_validator("framework", "tax_system", "accounting_basis", mode="after")
    @classmethod
    def _valid_choice(cls, v: Optional[str], info) -> Optional[str]:
        if v is None:
            # ``framework`` may legitimately be omitted; the F63 fields are
            # NOT NULL, and null is only reachable by sending it explicitly.
            if info.field_name != "framework":
                raise ValueError(f"{info.field_name} cannot be null")
            return None
        return _choice(v, info.field_name)

    @field_validator("jurisdiction", mode="after")
    @classmethod
    def _valid_jurisdiction(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            raise ValueError("jurisdiction cannot be null")
        return _jurisdiction(v)

    @field_validator("email", mode="before")
    @classmethod
    def _valid_email(cls, v: Optional[str]) -> Optional[str]:
        return _entity_email(v)

    @field_validator("fiscal_year_start", mode="after")
    @classmethod
    def _valid_fiscal_year(cls, v: Optional[str]) -> Optional[str]:
        # NOT NULL column: an explicit null would escape as a 500. The
        # format rule is the same one CREATE applies (_fiscal_year_format).
        if v is None:
            raise ValueError("fiscal_year_start cannot be null")
        return _fiscal_year_format(v)


class EntityResponse(BaseModel):
    """Schema for entity responses (all fields)."""

    id: uuid.UUID
    name: str
    legal_type: str
    framework: str
    fiscal_year_start: str
    accounting_reference_date: Optional[date] = None
    vat_registered: bool
    vat_number: Optional[str] = None
    vat_scheme: Optional[str] = None
    currency: str
    ledger_name: str
    created_by: uuid.UUID
    is_active: bool
    migration_mode: bool = False
    inventory_unmanaged: bool = False

    @field_validator("migration_mode", "inventory_unmanaged", mode="before")
    @classmethod
    def _migration_mode_defaults_false(cls, value: Optional[bool]) -> bool:
        """A freshly constructed ORM row has no value until flushed/defaulted."""
        return False if value is None else value
    created_at: datetime
    updated_at: datetime
    # F63-5 — presentation only. Derived from ``currency`` by the validator
    # below, so the UI reads ONE source (GET /entities) rather than keeping
    # its own symbol map. An unknown stored code prints the code itself (see
    # ``src.services.currency``). Never stored, never client-supplied.
    currency_symbol: str = ""
    currency_locale: str = ""
    # F63 — where and how the entity is taxed.
    jurisdiction: Optional[str] = None
    tax_system: Optional[str] = None
    accounting_basis: Optional[str] = None
    # F52 — the seller identity printed on invoices.
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    postcode: Optional[str] = None
    country: Optional[str] = None
    company_number: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    # Issue #17 — presentation only. The words this jurisdiction prints for
    # its tax (VAT / Sales tax) and for its registration numbers (Company No /
    # EIN), both derived below from jurisdiction + tax_system. The Company
    # Details form and the invoice composer read them from GET /entities
    # instead of holding a UK copy, so the form and the PDF cannot disagree.
    tax_labels: dict[str, str] = Field(default_factory=dict)
    identity_labels: dict[str, str] = Field(default_factory=dict)

    model_config = {"from_attributes": True}

    @field_validator("framework", "tax_system", "accounting_basis", mode="after")
    @classmethod
    def _valid_choice(cls, v: Optional[str], info) -> Optional[str]:
        return None if v is None else _choice(v, info.field_name)

    @field_validator("jurisdiction", mode="after")
    @classmethod
    def _valid_jurisdiction(cls, v: Optional[str]) -> Optional[str]:
        return None if v is None else _jurisdiction(v)

    @model_validator(mode="after")
    def _fill_currency_presentation(self) -> EntityResponse:
        """Fill the display pair from ``currency`` — the only stored fact.

        A symbol stored per-entity would drift from the code; deriving it on
        every response keeps one source of truth (F63-5).

        Imported here, not at module scope: ``src.services.__init__`` pulls
        in ``coa_service`` → ``entity_service``, which imports THIS module —
        a module-level import is a circular import when the validator is the
        first thing loaded.
        """
        from src.services.currency import currency_for

        currency = currency_for(self.currency)
        self.currency_symbol = currency.symbol
        self.currency_locale = currency.locale
        return self

    @model_validator(mode="after")
    def _fill_tax_language(self) -> EntityResponse:
        """Fill the tax and identity words from the jurisdiction (issue #17).

        Derived on every response for the same reason as the currency pair:
        one stored fact (``jurisdiction`` / ``tax_system``), one place that
        turns it into words. Imported here for the same circular-import
        reason as ``currency_for`` above.
        """
        from src.services.report_presentation import (
            identity_labels_for,
            tax_labels_for,
        )

        self.tax_labels = tax_labels_for(self.jurisdiction, self.tax_system)
        self.identity_labels = identity_labels_for(
            self.jurisdiction, self.tax_system
        )
        return self


class SetupBankAccount(BaseModel):
    """A bank account to create during initial-ledger setup."""

    name: str = Field(..., min_length=1, max_length=255)
    sort_code: Optional[str] = Field(default=None, max_length=10)
    account_number: Optional[str] = Field(default=None, max_length=20)
    opening_balance: int = Field(default=0, description="Opening balance in pence")


class SetupOpeningBalanceItem(BaseModel):
    """One opening-balance line: an account code and its brought-forward balance."""

    code: str = Field(..., description="Account code from the loaded COA")
    balance_pence: int = Field(..., description="Balance in pence (positive)")
    name: Optional[str] = Field(
        default=None, description="Account name; defaults to the COA name"
    )


class SetupOpeningBalances(BaseModel):
    """Opening-balance facts for one F4 opening-balances entry."""

    opening_date: date
    equity_account_code: str
    assets: list[SetupOpeningBalanceItem] = Field(default_factory=list)
    liabilities: list[SetupOpeningBalanceItem] = Field(default_factory=list)


class SetupRequest(BaseModel):
    """Body for POST /entities/{id}/setup (or the `setup` field on create).

    ``template_name`` is optional: on CREATE the server resolves it from the
    entity's jurisdiction/legal type/VAT flag (F63-3), so the browser never
    builds a template name. A client that does send one is overriding that
    decision explicitly — and the name must still exist.
    """

    template_name: Optional[str] = Field(default=None, min_length=1)
    #: For a ``states`` jurisdiction (US): the state codes to register in,
    #: e.g. ``["OH", "CA"]``. Ignored where the VAT number already lives on
    #: the entity (GB ``vat_number``, EU ``vat_id``).
    tax_registrations: Optional[list[str]] = None
    bank_accounts: Optional[list[SetupBankAccount]] = None
    opening_balances: Optional[SetupOpeningBalances | list[SetupOpeningBalances]] = None


class EntityCreateWithSetup(EntityCreate):
    """POST /entities body: entity fields plus optional immediate setup."""

    setup: Optional[SetupRequest] = None


class SetupResult(BaseModel):
    """Outcome of setup_entity."""

    entity_id: uuid.UUID
    coa_count: int
    bank_account_ids: list[uuid.UUID]
    ledger_name: str
    opening_transaction_ids: list[uuid.UUID]
    opening_draft_total_pence: int


class EntitySetupResponse(BaseModel):
    """POST /entities response: the entity plus optional setup result.

    ``resolved_template`` is the COA template the server chose (or the
    client's explicit override). It is None when no setup was requested, and
    it exists so the UI and the tests can see the decision instead of
    re-deriving it from the legal type.
    """

    entity: EntityResponse
    setup: Optional[SetupResult] = None
    resolved_template: Optional[str] = None


class EntityStatus(BaseModel):
    """GET /entities/{id}/status response."""

    entity: EntityResponse
    has_coa: bool
    account_count: int
    bank_accounts: list[BankAccountResponse]
    pending_opening_transactions: list[TransactionResponse]
    ledger_name: str
    formance: str
    parity: str
