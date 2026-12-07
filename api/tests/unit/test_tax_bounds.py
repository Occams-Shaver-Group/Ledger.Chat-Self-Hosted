"""Kolega M25/M33 — bounded tax-return periods and bounded rate labels.

M25: ``validate_period`` checked only that both dates existed and were
ordered, so ``0001-01-01..9999-12-31`` was accepted and the queries behind
``/tax/*`` scanned every invoice and posting in that span. A shared policy
cap now bounds the span, and the entity's own ``created_at`` bounds how far
back a return may reach.

M33: ``parse_rate_label`` accepted an unbounded digit run and returned
``int(whole)*100+fraction`` unchecked; ``9999999999%`` therefore became a
basis-point rate that fed Integer columns. The cap is 100% = 10,000 bp, and
it is checked before ``int()`` so a 5,000-digit label answers 422 rather
than raising Python's integer-conversion ValueError (a 500).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.services.tax_rate_service import (
    MAX_RATE_BP,
    UnknownTaxRateError,
    parse_rate_label,
)
from src.services.tax_return_service import (
    MAX_RETURN_PERIOD_DAYS,
    TaxReturnService,
    TaxReturnServiceError,
    validate_period,
)
from src.validators.invoice import InvoiceLineCreate

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)


def _entity(**overrides) -> SimpleNamespace:
    defaults = {
        "id": uuid.uuid4(),
        "name": "Widgets Inc",
        "tax_system": "sales_tax",
        "currency": "USD",
        "created_at": NOW,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class _NoQueryDb:
    """A session that fails loudly if the service queries before refusing."""

    async def execute(self, stmt):
        raise AssertionError(f"queried before validating: {stmt}")

    async def get(self, model, pk, **kwargs):
        raise AssertionError("queried before validating")

    def add(self, obj) -> None:
        raise AssertionError("wrote before validating")


# ---------------------------------------------------------------------------
# M25 — the span cap
# ---------------------------------------------------------------------------


def test_the_policy_cap_is_one_year_and_a_day() -> None:
    assert MAX_RETURN_PERIOD_DAYS == 366


def test_a_leap_year_span_is_allowed() -> None:
    """366 inclusive days (2024 is a leap year) is the widest legal period."""
    validate_period(date(2024, 1, 1), date(2024, 12, 31))


def test_a_span_beyond_the_cap_is_refused() -> None:
    with pytest.raises(TaxReturnServiceError) as exc_info:
        validate_period(date(2024, 1, 1), date(2025, 1, 1))  # 367 days

    assert exc_info.value.status_code == 422
    assert "366" in exc_info.value.message


def test_the_year_one_to_year_9999_request_is_refused() -> None:
    with pytest.raises(TaxReturnServiceError) as exc_info:
        validate_period(date(1, 1, 1), date(9999, 12, 31))

    assert exc_info.value.status_code == 422


def test_the_legacy_presence_and_order_rules_still_apply() -> None:
    with pytest.raises(TaxReturnServiceError, match="required"):
        validate_period(None, date(2026, 1, 31))
    with pytest.raises(TaxReturnServiceError, match="on or before"):
        validate_period(date(2026, 2, 1), date(2026, 1, 31))


# ---------------------------------------------------------------------------
# M25 — the entity's life
# ---------------------------------------------------------------------------


def test_a_period_that_ends_before_the_entity_existed_is_refused() -> None:
    entity = _entity(created_at=NOW)  # 2026-12-06

    with pytest.raises(TaxReturnServiceError, match="existed") as exc_info:
        validate_period(date(2025, 1, 1), date(2025, 12, 31), entity=entity)

    assert exc_info.value.status_code == 422


def test_a_period_that_straddles_creation_is_allowed() -> None:
    """A company formed mid-quarter files that quarter."""
    entity = _entity(created_at=NOW)  # 2026-12-06

    validate_period(date(2026, 10, 1), date(2026, 12, 31), entity=entity)


def test_an_entity_without_a_readable_created_at_skips_the_life_check() -> None:
    """Legacy rows and test doubles carry no timestamp; do not guess one."""
    validate_period(date(2025, 1, 1), date(2025, 12, 31), entity=SimpleNamespace(
        id=uuid.uuid4(), name="Old Co", tax_system="vat"
    ))


@pytest.mark.asyncio
async def test_the_return_refuses_a_huge_span_before_querying() -> None:
    """The refusal is the gate: no invoice/posting scan happens first."""
    entity = _entity()

    with pytest.raises(TaxReturnServiceError) as exc_info:
        await TaxReturnService.sales_tax_return(
            _NoQueryDb(),
            entity=entity,
            period_start=date(1, 1, 1),
            period_end=date(9999, 12, 31),
        )

    assert exc_info.value.status_code == 422


# ---------------------------------------------------------------------------
# M33 — the rate cap
# ---------------------------------------------------------------------------


def test_the_rate_cap_is_one_hundred_percent() -> None:
    assert MAX_RATE_BP == 10_000


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("20%", 2000),
        ("8.25%", 825),
        ("0%", 0),
        ("exempt", 0),
        ("100%", 10_000),
        ("100.00%", 10_000),
    ],
)
def test_labels_at_or_below_the_cap_still_parse(label: str, expected: int) -> None:
    assert parse_rate_label(label) == expected


@pytest.mark.parametrize(
    "label",
    [
        "101%",
        "100.01%",
        "9999999999%",
        "9" * 5000 + "%",
    ],
)
def test_labels_above_the_cap_are_refused(label: str) -> None:
    """A label above 100% is not a rate; a 5,000-digit one must not 500."""
    with pytest.raises(UnknownTaxRateError):
        parse_rate_label(label)


def test_a_label_above_the_cap_cannot_reach_an_integer_column() -> None:
    """The old arithmetic would have returned 999_999_999_900 basis points."""
    with pytest.raises(UnknownTaxRateError):
        parse_rate_label("9999999999%")


# ---------------------------------------------------------------------------
# M33 — the same cap at the request edge (InvoiceLineCreate)
# ---------------------------------------------------------------------------


def _line(vat_rate: str) -> InvoiceLineCreate:
    return InvoiceLineCreate(
        description="Consulting", unit_price=10_000, vat_rate=vat_rate
    )


@pytest.mark.parametrize(
    "label", ["20%", "8.25%", "0%", "exempt", "100%", "100.00%"]
)
def test_the_edge_accepts_every_label_the_cap_allows(label: str) -> None:
    """Tightening the bound must not drop a label the books already accept."""
    assert _line(label).vat_rate == label


@pytest.mark.parametrize(
    "label",
    [
        "101%",
        "100.01%",
        "1000%",
        "9999999999%",
        "9" * 5000 + "%",
    ],
)
def test_the_edge_refuses_a_label_above_the_cap(label: str) -> None:
    """A bad rate is a 422 at the edge, never a rate that reaches arithmetic.

    The pattern bounds the digit run, so the 5,000-digit label is refused
    without ``int()`` ever seeing it; the 101% label is refused by the one
    parser the posting path uses.
    """
    with pytest.raises(ValidationError):
        _line(label)

