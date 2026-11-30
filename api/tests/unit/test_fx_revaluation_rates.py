"""F64-3c — closing-rate validation and the request schema (no database)."""

from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from src.services.fx_revaluation import FxRevaluationError, FxRevaluationService
from src.validators.fx_revaluation import FxRevaluationRequest

TODAY = date(2026, 11, 30)


@pytest.mark.asyncio
async def test_a_bad_closing_rate_is_refused_before_any_database_work() -> None:
    for bad in ("0", "-1", "junk", "1.123456789"):
        with pytest.raises(FxRevaluationError) as refused:
            await FxRevaluationService.run(
                None,  # never reached: the rate gate runs first
                period_end=TODAY,
                rates={"EUR": bad},
                entity_id=None,
            )
        assert refused.value.error_type == "fx_rate_invalid"


@pytest.mark.asyncio
async def test_no_rates_is_a_named_refusal() -> None:
    with pytest.raises(FxRevaluationError) as refused:
        await FxRevaluationService.run(
            None, period_end=TODAY, rates={}, entity_id=None
        )
    assert refused.value.error_type == "fx_rate_required"


def test_the_request_normalises_currency_keys() -> None:
    request = FxRevaluationRequest(
        period_end=TODAY, rates={"eur": "0.90", "USD": "0.79"}
    )
    assert request.rates == {"EUR": "0.90", "USD": "0.79"}


def test_a_non_iso_currency_key_is_refused() -> None:
    with pytest.raises(ValidationError):
        FxRevaluationRequest(period_end=TODAY, rates={"EURO": "0.90"})
    with pytest.raises(ValidationError):
        FxRevaluationRequest(period_end=TODAY, rates={"E1": "0.90"})
