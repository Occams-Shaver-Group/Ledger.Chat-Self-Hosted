"""The words a report and an invoice print — Contract F63-6.

Three curated tables, no heuristics:

* :data:`FRAMEWORK_LABELS` names the lines of a P&L / balance sheet in the
  reporting framework the entity keeps. A framework changes WORDS only — the
  numbers, the accounts and the arithmetic are identical under every one of
  them, which a test pins.
* :data:`IDENTITY_LABELS` names the seller's registration numbers on an
  invoice by jurisdiction: a UK company prints ``Company No`` / ``VAT``, a US
  company prints ``EIN`` / ``Sales tax permit``, an EU company prints
  ``Registration No`` / ``VAT ID``. The fields themselves do not change
  (``company_number`` still carries the registration number, ``vat_number``
  the tax number) — only what they are called.
* :data:`TAX_LABELS` names the tax itself: a VAT book's rate, number, scheme
  and registration, or the US ``Sales tax`` equivalents. This is the word the
  Company Details form, the invoice composer and the rendered PDF all print
  (issue #17) — the columns used to say ``VAT`` for every company, so a US
  LLC created on ``sales_tax`` read as a UK book.

Unknown framework / jurisdiction falls back to the legacy book (``uk-gaap``
wording, GB identity wording, ``VAT`` tax wording). There is no per-entity
column here and no I/O: this module is pure data plus pure lookups, so the
service and the tests read the same table.
"""

from __future__ import annotations

from src.services.jurisdiction_profiles import (
    JurisdictionProfileError,
    profile_for,
)

DEFAULT_FRAMEWORK = "uk-gaap"

FRAMEWORKS = ("uk-gaap", "us-gaap", "ifrs")

# ---------------------------------------------------------------------------
# Framework → line names
# ---------------------------------------------------------------------------

FRAMEWORK_LABELS: dict[str, dict[str, str]] = {
    "uk-gaap": {
        "revenue": "Turnover",
        "direct_costs": "Cost of Sales",
        "expenses": "Administrative Expenses",
        "gross_profit": "Gross Profit",
        "net_profit": "Net Profit",
        "equity": "Capital and Reserves",
    },
    "us-gaap": {
        "revenue": "Revenue",
        "direct_costs": "Cost of Revenue",
        "expenses": "Operating Expenses",
        "gross_profit": "Gross Profit",
        "net_profit": "Net Income",
        "equity": "Stockholders' Equity",
    },
    "ifrs": {
        "revenue": "Revenue",
        "direct_costs": "Cost of Sales",
        "expenses": "Operating Expenses",
        "gross_profit": "Gross Profit",
        "net_profit": "Profit for the Period",
        "equity": "Equity",
    },
}


def labels_for(framework: str | None) -> dict[str, str]:
    """Return the line labels for ``framework``; unknown/``None`` → uk-gaap.

    The result is a copy: the curated table cannot be mutated by a caller.
    """
    key = (framework or "").strip().lower() if isinstance(framework, str) else ""
    table = FRAMEWORK_LABELS.get(key)
    if table is None:
        table = FRAMEWORK_LABELS[DEFAULT_FRAMEWORK]
    return dict(table)


# ---------------------------------------------------------------------------
# Jurisdiction → seller identity labels (invoice)
# ---------------------------------------------------------------------------

# Keyed by jurisdiction REGION, not country: every EU member prints the same
# words, and adding a country needs no new label row.
# Two keys, because the template prints two lines: the company number and
# the tax registration. (A third "registration" key was drafted by the
# contract and never reached a line — removed rather than left as a decoy.)
IDENTITY_LABELS: dict[str, dict[str, str]] = {
    # The legacy book: what every invoice printed before jurisdictions existed.
    "UK": {"number": "Company No", "tax": "VAT"},
    "US": {"number": "EIN", "tax": "Sales tax permit"},
    "EU": {"number": "Registration No", "tax": "VAT ID"},
}

DEFAULT_IDENTITY_REGION = "UK"


def identity_labels_for(
    jurisdiction: str | None,
    tax_system: str | None = None,
) -> dict[str, str]:
    """Return the seller-identity labels for a jurisdiction.

    ``tax_system`` is accepted because the caller has it beside the
    jurisdiction, but the jurisdiction's region is authoritative: an unknown
    or missing jurisdiction prints the GB wording (the legacy book), never a
    guess derived from the tax system.
    """
    del tax_system  # the table is keyed by jurisdiction, not by tax system

    try:
        region = profile_for(jurisdiction or "").region
    except (JurisdictionProfileError, TypeError, AttributeError):
        region = DEFAULT_IDENTITY_REGION
    table = IDENTITY_LABELS.get(region, IDENTITY_LABELS[DEFAULT_IDENTITY_REGION])
    return dict(table)


# ---------------------------------------------------------------------------
# Tax system → the word for the tax itself (issue #17)
# ---------------------------------------------------------------------------

# Keyed by TAX SYSTEM, not jurisdiction: the words describe the tax, and every
# jurisdiction with the same system prints the same words (GB and all four EU
# members say VAT; the US says Sales tax). A jurisdiction that somehow carries
# a system the table does not know keeps the legacy UK wording — never a guess.
TAX_LABELS: dict[str, dict[str, str]] = {
    "vat": {
        "tax": "VAT",
        "rate": "VAT rate",
        "number": "VAT number",
        "scheme": "VAT scheme",
        "registered": "VAT registered",
        "registration": "VAT registration",
    },
    "sales_tax": {
        "tax": "Sales tax",
        "rate": "Sales tax rate",
        "number": "Sales tax permit",
        "scheme": "Sales tax scheme",
        "registered": "Sales tax registered",
        "registration": "Sales tax registration",
    },
    # A book with neither: the generic word is still better than a UK one.
    "none": {
        "tax": "Tax",
        "rate": "Tax rate",
        "number": "Tax number",
        "scheme": "Tax scheme",
        "registered": "Tax registered",
        "registration": "Tax registration",
    },
}

DEFAULT_TAX_SYSTEM = "vat"


def tax_labels_for(
    jurisdiction: str | None,
    tax_system: str | None = None,
) -> dict[str, str]:
    """Return the tax vocabulary a jurisdiction prints (issue #17).

    ``tax_system`` is authoritative when it names a system the table carries;
    otherwise the jurisdiction profile supplies it — that is what makes the
    Company Details form and the invoice composer say ``Sales tax`` for a US
    company and ``VAT`` for a GB/EU one. An unknown or missing jurisdiction
    keeps the legacy UK wording, exactly like :func:`identity_labels_for`.

    The result is a copy: the curated table cannot be mutated by a caller.
    """
    key = (tax_system or "").strip().lower() if isinstance(tax_system, str) else ""
    if key not in TAX_LABELS:
        try:
            key = profile_for(jurisdiction or "").tax_system
        except (JurisdictionProfileError, TypeError, AttributeError):
            key = DEFAULT_TAX_SYSTEM
    return dict(TAX_LABELS.get(key, TAX_LABELS[DEFAULT_TAX_SYSTEM]))


def postal_country_for(jurisdiction: str | None, stated: str | None) -> str:
    """The country an invoice prints for its seller.

    A stated postal country is a fact and is printed as given (F63-1: the
    field is free text — a US company with a UK establishment prints the UK).
    Only when it is missing does the jurisdiction name it: a US seller with no
    address prints ``United States``, never the UK literal that used to stand
    here and that marked a US company as British in the Company tab (issue
    #15). An unknown jurisdiction keeps the legacy UK wording, exactly like
    :func:`identity_labels_for`.
    """
    if stated and stated.strip():
        return stated
    try:
        return profile_for(jurisdiction or "").name
    except (JurisdictionProfileError, TypeError, AttributeError):
        return "United Kingdom"

