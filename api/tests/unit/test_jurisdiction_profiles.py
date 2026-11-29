"""F63-3 — the jurisdiction profile table and the template-resolution table.

The profile is the single source of truth the create route, the setup-options
route and the validators all read. These tests pin the two tables from the
contract: what each jurisdiction offers, and which COA template a
(jurisdiction, legal type, registration) triple resolves to. The resolved name
must be a file the loader can actually find — that is the assertion that would
have caught the old client-side ``uk_<type>_<vat>`` formula before it became a
bookless company.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from src.models.entity import Entity
from src.services.coa_service import CoaService
from src.services.jurisdiction_profiles import (
    EU_LEGAL_TYPES,
    GB_LEGAL_TYPES,
    JURISDICTION_PROFILES,
    US_LEGAL_TYPES,
    InvalidCurrencyError,
    InvalidFrameworkError,
    InvalidLegalTypeError,
    UnknownJurisdictionError,
    default_fiscal_year,
    profile_for,
    resolve_template_name,
    setup_options,
    validate_currency,
    validate_framework,
    validate_legal_type,
)

PROFILE_TABLE = {
    # code: (region, tax_system, legal_types, frameworks, currency, FY, registration)
    "GB": ("UK", "vat", GB_LEGAL_TYPES, ("uk-gaap", "ifrs"), "GBP", "04-06", "vat_number"),
    "US": ("US", "sales_tax", US_LEGAL_TYPES, ("us-gaap",), "USD", "01-01", "states"),
    "DE": ("EU", "vat", EU_LEGAL_TYPES, ("ifrs",), "EUR", "01-01", "vat_id"),
    "FR": ("EU", "vat", EU_LEGAL_TYPES, ("ifrs",), "EUR", "01-01", "vat_id"),
    "IE": ("EU", "vat", EU_LEGAL_TYPES, ("ifrs",), "EUR", "01-01", "vat_id"),
    "NL": ("EU", "vat", EU_LEGAL_TYPES, ("ifrs",), "EUR", "01-01", "vat_id"),
}


# ---------------------------------------------------------------------------
# The profile table
# ---------------------------------------------------------------------------


def test_exactly_the_six_seeded_jurisdictions_have_profiles() -> None:
    assert set(JURISDICTION_PROFILES) == set(PROFILE_TABLE)


@pytest.mark.parametrize("code", list(PROFILE_TABLE))
def test_profile_matches_the_contract_table(code: str) -> None:
    profile = profile_for(code)
    region, tax_system, legal_types, frameworks, currency, fiscal, registration = (
        PROFILE_TABLE[code]
    )
    assert profile.code == code
    assert profile.region == region
    assert profile.tax_system == tax_system
    assert profile.legal_types == legal_types
    assert profile.frameworks == frameworks
    assert profile.currency == currency
    assert profile.fiscal_year_default == fiscal
    assert profile.tax_registration == registration


def test_profile_lookup_is_case_insensitive() -> None:
    assert profile_for("us") is profile_for("Us") is JURISDICTION_PROFILES["US"]


@pytest.mark.parametrize("bad", ["ZZ", "", "GBR", "1A"])
def test_unknown_jurisdiction_names_the_supported_codes(bad: str) -> None:
    with pytest.raises(UnknownJurisdictionError) as excinfo:
        profile_for(bad)
    for code in PROFILE_TABLE:
        assert code in str(excinfo.value)


# ---------------------------------------------------------------------------
# Legal types, frameworks and currency are per jurisdiction
# ---------------------------------------------------------------------------


def test_gb_refuses_a_us_legal_type() -> None:
    with pytest.raises(InvalidLegalTypeError) as excinfo:
        validate_legal_type("GB", "llc")
    assert "limited_company" in str(excinfo.value)


def test_us_refuses_a_uk_legal_type() -> None:
    with pytest.raises(InvalidLegalTypeError) as excinfo:
        validate_legal_type("US", "limited_company")
    assert "llc" in str(excinfo.value)


def test_eu_accepts_only_the_two_eu_legal_types() -> None:
    for legal_type in ("eu_limited", "eu_sole_trader"):
        assert validate_legal_type("DE", legal_type) == legal_type
    for legal_type in ("llc", "limited_company", "s_corp", "property_landlord"):
        with pytest.raises(InvalidLegalTypeError):
            validate_legal_type("DE", legal_type)


def test_legal_type_is_normalised() -> None:
    assert validate_legal_type("US", " LLC ") == "llc"
    assert validate_legal_type("GB", "LIMITED_COMPANY") == "limited_company"


def test_us_refuses_uk_gaap() -> None:
    with pytest.raises(InvalidFrameworkError):
        validate_framework("US", "uk-gaap")
    assert validate_framework("US", "us-gaap") == "us-gaap"


def test_gb_refuses_us_gaap() -> None:
    with pytest.raises(InvalidFrameworkError):
        validate_framework("GB", "us-gaap")


def test_us_refuses_gbp() -> None:
    with pytest.raises(InvalidCurrencyError):
        validate_currency("US", "GBP")
    assert validate_currency("US", "USD") == "USD"


def test_fiscal_year_defaults_follow_the_jurisdiction() -> None:
    assert default_fiscal_year("GB") == "04-06"
    assert default_fiscal_year("US") == "01-01"
    assert default_fiscal_year("NL") == "01-01"


# ---------------------------------------------------------------------------
# Template resolution — the table, parametrised over every profile × every
# legal type × {registered, unregistered}
# ---------------------------------------------------------------------------


def _expected_template(code: str, legal_type: str, registered: bool) -> str:
    """The contract's resolution table, written independently of the code."""
    if code == "GB":
        if legal_type == "micro_entity":
            return "micro_entity_simplified"
        if legal_type == "property_landlord":
            return "property_landlord_vat" if registered else "uk_sole_trader_no_vat"
        if legal_type == "other":
            # No uk_other_* chart exists; the catch-all uses the sole-trader one.
            return "uk_sole_trader_vat" if registered else "uk_sole_trader_no_vat"
        return f"uk_{legal_type}_{'vat' if registered else 'no_vat'}"
    if code == "US":
        return "us_c_corp_accrual" if legal_type == "c_corp" else "us_llc_accrual"
    return "eu_generic_ifrs"


def _cases() -> list[tuple[str, str, bool]]:
    return [
        (code, legal_type, registered)
        for code, profile in JURISDICTION_PROFILES.items()
        for legal_type in profile.legal_types
        for registered in (True, False)
    ]


@pytest.mark.parametrize("code,legal_type,registered", _cases())
def test_resolution_table(code: str, legal_type: str, registered: bool) -> None:
    assert (
        resolve_template_name(code, legal_type, registered)
        == _expected_template(code, legal_type, registered)
    )


@pytest.mark.parametrize("code,legal_type,registered", _cases())
def test_every_resolved_template_exists(
    code: str, legal_type: str, registered: bool
) -> None:
    """Resolution alone is not enough: the loader must be able to find it."""
    name = resolve_template_name(code, legal_type, registered)
    assert name in CoaService.list_available_templates()


def test_resolution_normalises_the_legal_type() -> None:
    assert (
        resolve_template_name("us", " LLC ", True)
        == "us_llc_accrual"
    )


def test_resolution_refuses_a_legal_type_from_another_jurisdiction() -> None:
    with pytest.raises(InvalidLegalTypeError):
        resolve_template_name("US", "limited_company", True)


# ---------------------------------------------------------------------------
# setup_options() — the JSON the route enriches
# ---------------------------------------------------------------------------


def test_setup_options_is_the_profile_table_without_states() -> None:
    options = setup_options()
    assert [option["code"] for option in options] == list(PROFILE_TABLE)
    for option in options:
        assert "states" not in option
        assert set(option) == {
            "code",
            "name",
            "region",
            "tax_system",
            "legal_types",
            "frameworks",
            "currency",
            "fiscal_year_default",
            "tax_registration",
        }
        # Fresh lists, not the frozen tuples: JSON-serialisable and mutable
        # only by the caller that owns this copy.
        assert isinstance(option["legal_types"], list)
        assert isinstance(option["frameworks"], list)


def test_setup_options_returns_a_fresh_copy_each_call() -> None:
    first = setup_options()
    first[0]["legal_types"].append("mutated")
    assert "mutated" not in setup_options()[0]["legal_types"]


# ---------------------------------------------------------------------------
# Migration 037 — the UK-only legal_type CHECK leaves the database
# ---------------------------------------------------------------------------


def test_the_legal_type_check_is_gone_from_the_model() -> None:
    names = {constraint.name for constraint in Entity.__table__.constraints}
    assert "ck_entities_legal_type" not in names
    # The framework CHECK stays: one framework list is shared by all three.
    assert "ck_entities_framework" in names


def test_migration_037_drops_the_check_and_restores_it_on_downgrade() -> None:
    """A recording op stands in for a database (the real apply is separate)."""
    path = Path(__file__).resolve().parents[2] / "alembic" / "versions" / (
        "037_legal_types_per_jurisdiction.py"
    )
    spec = importlib.util.spec_from_file_location("migration_037", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    assert migration.revision == "037"
    assert migration.down_revision == "036"

    calls: list[tuple] = []

    class _RecordingOp:
        def drop_constraint(self, name, table, type_):
            calls.append(("drop_constraint", name, table, type_))

        def create_check_constraint(self, name, table, condition):
            calls.append(("create_check_constraint", name, table, condition))

    original = migration.op
    migration.op = _RecordingOp()
    try:
        migration.upgrade()
        assert calls[-1] == ("drop_constraint", "ck_entities_legal_type", "entities", "check")

        migration.downgrade()
        kind, name, table, condition = calls[-1]
        assert (kind, name, table) == (
            "create_check_constraint",
            "ck_entities_legal_type",
            "entities",
        )
        for legal_type in GB_LEGAL_TYPES:
            assert f"'{legal_type}'" in condition
    finally:
        migration.op = original
