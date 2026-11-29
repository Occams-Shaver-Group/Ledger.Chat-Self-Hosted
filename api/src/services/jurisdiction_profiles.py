"""What each supported jurisdiction offers a new company — F63-3.

Pure functions, no database and no I/O: the create route, the setup-options
route and the validators all read the same table, so the form cannot offer a
legal type the API would then refuse, and a template name is never guessed in
the browser.

Only the jurisdictions the tax seed already carries are here (GB, US and the
four EU countries). Adding a country is one entry in :data:`JURISDICTION_PROFILES`
plus a COA template — not a new branch in a route.
"""

from __future__ import annotations

from dataclasses import dataclass

GB_LEGAL_TYPES = ("limited_company", "sole_trader", "partnership",
                  "micro_entity", "property_landlord", "other")
US_LEGAL_TYPES = ("llc", "s_corp", "c_corp", "sole_prop")
EU_LEGAL_TYPES = ("eu_limited", "eu_sole_trader")


class JurisdictionProfileError(ValueError):
    """A value the jurisdiction profile refuses (the route turns it into 422)."""


class UnknownJurisdictionError(JurisdictionProfileError):
    """The jurisdiction has no profile."""


class InvalidLegalTypeError(JurisdictionProfileError):
    """The legal type does not exist in this jurisdiction."""


class InvalidFrameworkError(JurisdictionProfileError):
    """The framework is not offered by this jurisdiction."""


class InvalidCurrencyError(JurisdictionProfileError):
    """The currency is not the jurisdiction's own (no FX, owner decision)."""


@dataclass(frozen=True)
class JurisdictionProfile:
    """Everything the Add Company form and the template resolver may vary by."""

    code: str                 # ISO 3166-1 alpha-2
    name: str                 # "United States"
    region: str               # "UK" | "US" | "EU"
    tax_system: str           # "vat" | "sales_tax"
    legal_types: tuple[str, ...]
    frameworks: tuple[str, ...]
    currency: str             # "GBP" | "USD" | "EUR"
    fiscal_year_default: str  # "MM-DD"
    tax_registration: str     # "vat_number" | "states" | "vat_id"


JURISDICTION_PROFILES: dict[str, JurisdictionProfile] = {
    "GB": JurisdictionProfile(
        code="GB",
        name="United Kingdom",
        region="UK",
        tax_system="vat",
        legal_types=GB_LEGAL_TYPES,
        frameworks=("uk-gaap", "ifrs"),
        currency="GBP",
        fiscal_year_default="04-06",
        tax_registration="vat_number",
    ),
    "US": JurisdictionProfile(
        code="US",
        name="United States",
        region="US",
        tax_system="sales_tax",
        legal_types=US_LEGAL_TYPES,
        frameworks=("us-gaap",),
        currency="USD",
        fiscal_year_default="01-01",
        tax_registration="states",
    ),
    # The four EU countries the tax seed carries. One profile shape and one
    # chart: per-country charts are F63-4/F63-5 work, not this iteration's.
    "DE": JurisdictionProfile(
        code="DE",
        name="Germany",
        region="EU",
        tax_system="vat",
        legal_types=EU_LEGAL_TYPES,
        frameworks=("ifrs",),
        currency="EUR",
        fiscal_year_default="01-01",
        tax_registration="vat_id",
    ),
    "FR": JurisdictionProfile(
        code="FR",
        name="France",
        region="EU",
        tax_system="vat",
        legal_types=EU_LEGAL_TYPES,
        frameworks=("ifrs",),
        currency="EUR",
        fiscal_year_default="01-01",
        tax_registration="vat_id",
    ),
    "IE": JurisdictionProfile(
        code="IE",
        name="Ireland",
        region="EU",
        tax_system="vat",
        legal_types=EU_LEGAL_TYPES,
        frameworks=("ifrs",),
        currency="EUR",
        fiscal_year_default="01-01",
        tax_registration="vat_id",
    ),
    "NL": JurisdictionProfile(
        code="NL",
        name="Netherlands",
        region="EU",
        tax_system="vat",
        legal_types=EU_LEGAL_TYPES,
        frameworks=("ifrs",),
        currency="EUR",
        fiscal_year_default="01-01",
        tax_registration="vat_id",
    ),
}


def profile_for(jurisdiction: str) -> JurisdictionProfile:
    """Return the profile for an ISO code, upper-cased; unknown is an error.

    The error names the supported codes so a 422 tells the caller what it can
    send instead of just what it sent wrong.
    """
    code = (jurisdiction or "").strip().upper()
    profile = JURISDICTION_PROFILES.get(code)
    if profile is None:
        raise UnknownJurisdictionError(
            "jurisdiction must be one of "
            + ", ".join(JURISDICTION_PROFILES)
            + f"; got '{jurisdiction}'"
        )
    return profile


def validate_legal_type(jurisdiction: str, legal_type: str) -> str:
    """Normalise a legal type and require it to exist in this jurisdiction."""
    profile = profile_for(jurisdiction)
    normalized = (legal_type or "").strip().lower()
    if normalized not in profile.legal_types:
        raise InvalidLegalTypeError(
            f"legal_type must be one of {', '.join(profile.legal_types)} "
            f"for jurisdiction {profile.code}; got '{legal_type}'"
        )
    return normalized


def validate_framework(jurisdiction: str, framework: str) -> str:
    """Normalise a reporting framework and require it for this jurisdiction."""
    profile = profile_for(jurisdiction)
    normalized = (framework or "").strip().lower()
    if normalized not in profile.frameworks:
        raise InvalidFrameworkError(
            f"framework must be one of {', '.join(profile.frameworks)} "
            f"for jurisdiction {profile.code}; got '{framework}'"
        )
    return normalized


def validate_currency(jurisdiction: str, currency: str) -> str:
    """Require the jurisdiction's own currency.

    One book, one currency: a USD entity cannot be declared in GBP. FX and
    conversion are explicitly out of scope (F63), so accepting the value would
    promise arithmetic the system does not do.
    """
    profile = profile_for(jurisdiction)
    normalized = (currency or "").strip().upper()
    if normalized != profile.currency:
        raise InvalidCurrencyError(
            f"currency must be {profile.currency} for jurisdiction "
            f"{profile.code}; got '{currency}'"
        )
    return normalized


def default_fiscal_year(jurisdiction: str) -> str:
    """The fiscal-year start a company in this jurisdiction starts with."""
    return profile_for(jurisdiction).fiscal_year_default


def resolve_template_name(
    jurisdiction: str,
    legal_type: str,
    tax_registered: bool,
) -> str:
    """The COA template for a jurisdiction/legal-type/registration triple.

    This is a table, not a heuristic — the client used to build
    ``uk_<type>_<vat>`` itself, which is how every non-UK company became a
    bookless entity. The two special cases:

    * ``property_landlord`` has only a VAT chart, so an unregistered landlord
      gets the sole-trader no-VAT chart: same trade, fewer VAT accounts.
    * ``other`` is a catch-all with no chart of its own (there is no
      ``uk_other_*`` file), so it takes the sole-trader chart — the same
      fallback, and for the same reason: a real chart beats a missing one.
    * An S-corp books like a pass-through, so it shares the LLC chart; the
      C-corp chart is the one with common stock and income-tax expense.

    Existence is NOT checked here: that is CoaService's knowledge, and the
    create route checks it before writing the entity (the whole point of
    F63-3).
    """
    profile = profile_for(jurisdiction)
    legal = validate_legal_type(profile.code, legal_type)

    if profile.region == "UK":
        if legal == "micro_entity":
            return "micro_entity_simplified"
        if legal == "property_landlord":
            return (
                "property_landlord_vat" if tax_registered
                else "uk_sole_trader_no_vat"
            )
        if legal == "other":
            return "uk_sole_trader_vat" if tax_registered else "uk_sole_trader_no_vat"
        return f"uk_{legal}_{'vat' if tax_registered else 'no_vat'}"
    if profile.region == "US":
        return "us_c_corp_accrual" if legal == "c_corp" else "us_llc_accrual"
    return "eu_generic_ifrs"


def setup_options() -> list[dict]:
    """The profile rows GET /entities/setup-options returns.

    Pure: the state rows a ``states`` jurisdiction needs come from the
    database and are attached by the route, which is the only layer that has
    a session.
    """
    return [
        {
            "code": profile.code,
            "name": profile.name,
            "region": profile.region,
            "tax_system": profile.tax_system,
            "legal_types": list(profile.legal_types),
            "frameworks": list(profile.frameworks),
            "currency": profile.currency,
            "fiscal_year_default": profile.fiscal_year_default,
            "tax_registration": profile.tax_registration,
        }
        for profile in JURISDICTION_PROFILES.values()
    ]
