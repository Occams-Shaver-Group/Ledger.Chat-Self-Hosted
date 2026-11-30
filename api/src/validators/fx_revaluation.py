"""F64-3c — period-end revaluation request/response schemas."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class FxRevaluationRequest(BaseModel):
    """One revaluation run: a period end and the caller's closing rates."""

    period_end: date = Field(..., description="The reporting date to revalue at")
    rates: dict[str, str] = Field(
        ...,
        min_length=1,
        description=(
            "Currency -> closing rate as a decimal (base minor per document "
            "minor, e.g. {'EUR': '0.90'}). Never defaulted or fetched"
        ),
    )
    entity_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Entity whose foreign invoices are revalued; omitted uses the "
            "single active entity (409 when several are active)"
        ),
    )

    @field_validator("rates")
    @classmethod
    def _normalise_rates(cls, value: dict[str, str]) -> dict[str, str]:
        normalised: dict[str, str] = {}
        for currency, rate in value.items():
            code = (currency or "").strip().upper()
            if len(code) != 3 or not code.isalpha():
                raise ValueError(
                    f"{currency!r} is not a three-letter ISO 4217 currency"
                )
            normalised[code] = rate
        return normalised


class FxRevaluationLine(BaseModel):
    """One revalued invoice, as the run reports it."""

    invoice_id: uuid.UUID
    reference: Optional[str] = None
    currency: str
    carrying_base: int
    revalued_base: int
    fx_difference: int
    revaluation_transaction_id: uuid.UUID
    reversal_transaction_id: uuid.UUID


class FxRevaluationResult(BaseModel):
    period_end: date
    created: list[FxRevaluationLine] = Field(default_factory=list)
    skipped: list[uuid.UUID] = Field(default_factory=list)
    totals: dict[str, int] = Field(default_factory=dict)


class FxRevaluationRow(BaseModel):
    """A stored revaluation row (the GET view)."""

    id: uuid.UUID
    invoice_id: uuid.UUID
    entity_id: Optional[uuid.UUID] = None
    period_end: date
    currency: str
    closing_rate_e8: int
    carrying_base: int
    revalued_base: int
    fx_difference: int
    revaluation_transaction_id: uuid.UUID
    reversal_transaction_id: uuid.UUID
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# F64-3c-2 — supplier-bill (AP) revaluation
# ---------------------------------------------------------------------------

class BillFxRevaluationRequest(FxRevaluationRequest):
    """One AP revaluation run: a period end and the caller's closing rates."""


class BillFxRevaluationLine(BaseModel):
    """One revalued bill, as the run reports it."""

    bill_transaction_id: uuid.UUID
    reference: Optional[str] = None
    currency: str
    carrying_base: int
    revalued_base: int
    fx_difference: int
    revaluation_transaction_id: uuid.UUID
    reversal_transaction_id: uuid.UUID


class BillFxRevaluationResult(BaseModel):
    period_end: date
    created: list[BillFxRevaluationLine] = Field(default_factory=list)
    skipped: list[uuid.UUID] = Field(default_factory=list)
    totals: dict[str, int] = Field(default_factory=dict)


class BillFxRevaluationRow(BaseModel):
    """A stored bill revaluation row (the GET view)."""

    id: uuid.UUID
    bill_transaction_id: uuid.UUID
    entity_id: Optional[uuid.UUID] = None
    period_end: date
    currency: str
    closing_rate_e8: int
    carrying_base: int
    revalued_base: int
    fx_difference: int
    revaluation_transaction_id: uuid.UUID
    reversal_transaction_id: uuid.UUID
    created_at: datetime

    model_config = {"from_attributes": True}
