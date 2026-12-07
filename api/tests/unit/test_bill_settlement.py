"""Bill settlement: actor, entity scope and the approval gate (workstream
``financial-idor-approval``, baseline ef29aa0).

Red at ef29aa0:

- ``POST /api/v1/bills/{id}/settle`` carried no user and no entity scope: the
  settlement posted a payment journal with no approval check, and a bill from
  another company could be settled (one book paying another's payable).
  The route now passes the authenticated actor and the request's entity, the
  service refuses a foreign bill (404) and runs ``ensure_approved`` before the
  payment posts.
- ``GET /api/v1/bills/{id}/settlement`` read any allocation by bill id; it is
  entity-scoped now.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.models.bill_settlement import BillSettlement
from src.services.bill_settlement import BillSettlementError, BillSettlementService
from src.services.orchestrator import ApprovalRequiredError
from src.validators.transaction import BillSettle, BillSettlementResponse

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
USER_ID = uuid.uuid4()
BILL_ID = uuid.uuid4()
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


class _Result:
    def __init__(self, scalar=None, rows=()) -> None:
        self._scalar = scalar
        self._rows = list(rows)

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return self._rows


def _settle_body() -> BillSettle:
    return BillSettle(
        settled_on=date(2026, 12, 5),
        amount_base=85_000,
        bank_account_code="1010",
    )


def _bill(entity_id: uuid.UUID | None = ENTITY_A) -> SimpleNamespace:
    return SimpleNamespace(
        id=BILL_ID,
        entity_id=entity_id,
        currency="EUR",
        base_currency="GBP",
        exchange_rate_e8=850_000_000,
        reference="JE-2026-0009",
        contact_id=uuid.uuid4(),
        counterparty_required=False,
    )


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


# ---------------------------------------------------------------------------
# 6a. The bill must be in the request's book
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_bill_from_another_entity_answers_404() -> None:
    with patch.object(
        BillSettlementService,
        "_load_bill",
        new_callable=AsyncMock,
        return_value=_bill(ENTITY_A),
    ), patch.object(
        BillSettlementService, "_check_bill", new_callable=AsyncMock
    ) as check:
        with pytest.raises(BillSettlementError) as exc_info:
            await BillSettlementService.settle_bill(
                AsyncMock(), BILL_ID, _settle_body(), entity_id=ENTITY_B
            )

    assert exc_info.value.status_code == 404
    assert exc_info.value.error_type == "bill_not_found"
    check.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_settlement_hides_another_entitys_allocation() -> None:
    row = BillSettlement(
        id=uuid.uuid4(),
        bill_transaction_id=BILL_ID,
        payment_transaction_id=uuid.uuid4(),
        entity_id=ENTITY_A,
        amount_base=85_000,
        ap_base=85_000,
        fx_difference=0,
        settled_on=date(2026, 12, 5),
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Result(scalar=row))

    assert (
        await BillSettlementService.get_settlement(
            db, BILL_ID, entity_id=ENTITY_B
        )
        is None
    )
    assert (
        await BillSettlementService.get_settlement(
            db, BILL_ID, entity_id=ENTITY_A
        )
        is not None
    )


# ---------------------------------------------------------------------------
# 6b. The settlement payment goes through the approval gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_above_threshold_settlement_is_refused_without_approval() -> None:
    bill = _bill(ENTITY_A)
    approval_id = uuid.uuid4()
    payment = SimpleNamespace(id=uuid.uuid4(), status="draft")
    bank = SimpleNamespace(id=uuid.uuid4(), category="Asset", type="Bank")

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[
            _Result(scalar=None),  # no stored allocation
            _Result(rows=[]),      # no FX revaluation in the period
        ]
    )

    with patch.object(
        BillSettlementService,
        "_load_bill",
        new_callable=AsyncMock,
        return_value=bill,
    ), patch.object(
        BillSettlementService,
        "_check_bill",
        new_callable=AsyncMock,
        return_value=(ENTITY_A, SimpleNamespace(id=uuid.uuid4(), category="Liability", type="CurrentLiability"), 85_000),
    ), patch(
        "src.services.bill_settlement.CoaService.get_account_by_code",
        new_callable=AsyncMock,
        return_value=bank,
    ), patch(
        "src.services.bill_settlement.TransactionService.create_transaction",
        new_callable=AsyncMock,
        return_value=payment,
    ), patch(
        "src.services.orchestrator.ensure_approved",
        new_callable=AsyncMock,
        side_effect=ApprovalRequiredError(approval_id),
    ) as gate, patch(
        "src.services.bill_settlement.TransactionService.post_transaction",
        new_callable=AsyncMock,
    ) as posting:
        with pytest.raises(BillSettlementError) as exc_info:
            await BillSettlementService.settle_bill(
                db, BILL_ID, _settle_body(), user_id=USER_ID
            )

    assert exc_info.value.status_code == 409
    assert exc_info.value.error_type == "approval_required"
    # The gate was asked about THIS payment, on behalf of the caller.
    assert gate.await_args.args[1] == payment.id
    assert gate.await_args.args[2] == USER_ID
    posting.assert_not_awaited()


# ---------------------------------------------------------------------------
# 6c. The route passes the actor and the entity scope
# ---------------------------------------------------------------------------


def test_the_settle_route_passes_the_actor_and_entity() -> None:
    response_model = BillSettlementResponse(
        id=uuid.uuid4(),
        bill_transaction_id=BILL_ID,
        payment_transaction_id=uuid.uuid4(),
        amount_base=85_000,
        ap_base=85_000,
        fx_difference=0,
        settled_on=date(2026, 12, 5),
    )
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=USER_ID, role="accountant", is_active=True
    )
    app.dependency_overrides[get_db] = lambda: SimpleNamespace()

    with patch.object(
        BillSettlementService,
        "settle_bill",
        new_callable=AsyncMock,
        return_value=response_model,
    ) as settling:
        response = TestClient(app).post(
            f"/api/v1/bills/{BILL_ID}/settle",
            params={"entity_id": str(ENTITY_A)},
            json={
                "settled_on": "2026-12-05",
                "amount_base": 85_000,
                "bank_account_code": "1010",
            },
        )

    assert response.status_code == 201
    assert settling.await_args.kwargs["user_id"] == USER_ID
    assert settling.await_args.kwargs["entity_id"] == ENTITY_A
