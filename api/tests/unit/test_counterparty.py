"""A purchase or a sale always names a counterparty.

The live gap this covers: a £1,500 photocopier was recorded through chat with
no counterparty at all, because `contact` was an optional tool parameter and
the handler wrote `contact_id = None` without a word. Half the live ledger had
no counterparty by the time anyone looked.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from src.services.contact_service import (
    CASH_CONTACT_NAME,
    ContactServiceError,
    is_cash_counterparty,
    resolve_counterparty,
)
from src.services.tool_executor import ToolExecutorError, _gl_record_expense


# ---------------------------------------------------------------------------
# The Cash counterparty
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spoken",
    ["cash", "Cash", "CASH", " cash ", "cash purchase", "petty cash",
     "private seller", "Private Individual"],
)
def test_cash_aliases_are_recognised(spoken: str) -> None:
    assert is_cash_counterparty(spoken) is True


@pytest.mark.parametrize("spoken", ["Acme Ltd", "Tesco", "Bristol Office Supplies Ltd", ""])
def test_real_names_are_not_cash(spoken: str) -> None:
    assert is_cash_counterparty(spoken) is False


@pytest.mark.asyncio
async def test_cash_resolves_to_one_contact_typed_other() -> None:
    """Every private purchase lands on the same record, not a new one per user."""
    with patch(
        "src.services.contact_service.ContactService.find_or_create",
        new_callable=AsyncMock,
        return_value=(MagicMock(id=uuid.uuid4(), name=CASH_CONTACT_NAME), True),
    ) as find_or_create:
        await resolve_counterparty(MagicMock(), "private seller")

    find_or_create.assert_awaited_once()
    kwargs = find_or_create.await_args.kwargs
    assert kwargs["name"] == CASH_CONTACT_NAME
    assert kwargs["type"] == "other"


@pytest.mark.asyncio
async def test_a_named_counterparty_is_typed_by_direction() -> None:
    """Money out is a supplier, money in is a customer."""
    with patch(
        "src.services.contact_service.ContactService.find_or_create",
        new_callable=AsyncMock,
        return_value=(MagicMock(id=uuid.uuid4()), False),
    ) as find_or_create:
        await resolve_counterparty(MagicMock(), "Acme Ltd", default_type="supplier")
        await resolve_counterparty(MagicMock(), "Acme Ltd", default_type="customer")

    assert [c.kwargs["type"] for c in find_or_create.await_args_list] == [
        "supplier", "customer",
    ]


@pytest.mark.asyncio
async def test_a_blank_counterparty_is_refused() -> None:
    with pytest.raises(ContactServiceError) as exc:
        await resolve_counterparty(MagicMock(), "   ")

    assert exc.value.status_code == 422
    assert "needs a counterparty" in exc.value.message


# ---------------------------------------------------------------------------
# The capture path: ask, do not post a blank
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_expense_without_a_counterparty_asks_instead_of_posting() -> None:
    db = AsyncMock()

    with pytest.raises(ToolExecutorError) as exc:
        await _gl_record_expense(db, {"description": "photocopier", "amount": 150000})

    message = str(exc.value)
    assert "Ask the user" in message
    assert "'cash'" in message
    # The refusal happens before any database work.
    db.add.assert_not_called()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_expense_with_cash_passes_the_cash_contact_to_the_transaction() -> None:
    """The whole point: the ledger row carries a counterparty, not NULL."""
    db = AsyncMock()
    cash_id = uuid.uuid4()
    captured = {}

    async def _create_transaction(_db, tx_data, **kwargs):
        captured["contact_id"] = tx_data.contact_id
        captured["entity_id"] = kwargs.get("entity_id")
        return MagicMock(id=uuid.uuid4(), total_amount=150000)

    with patch(
        "src.services.coa_service.CoaService.get_account_by_code",
        new_callable=AsyncMock,
        return_value=MagicMock(id=uuid.uuid4()),
    ), patch(
        "src.services.coa_service.CoaService.list_accounts",
        new_callable=AsyncMock,
        return_value=[MagicMock(id=uuid.uuid4(), category="Asset", type="Bank")],
    ), patch(
        "src.services.contact_service.ContactService.find_or_create",
        new_callable=AsyncMock,
        return_value=(MagicMock(id=cash_id, name=CASH_CONTACT_NAME), True),
    ), patch(
        "src.services.transaction_service.TransactionService.create_transaction",
        side_effect=_create_transaction,
    ), patch(
        "src.services.tool_executor._post_with_approval",
        new_callable=AsyncMock,
        return_value=MagicMock(id=uuid.uuid4()),
    ), patch(
        "src.services.transaction_service.TransactionService._transaction_to_response",
        return_value=MagicMock(model_dump=lambda: {"id": "tx"}),
    ):
        await _gl_record_expense(
            db,
            {"description": "photocopier", "amount": 150000, "contact": "cash"},
        )

    assert captured["contact_id"] == cash_id


# ---------------------------------------------------------------------------
# The contract the model reads
# ---------------------------------------------------------------------------


def test_both_capture_tools_require_a_counterparty() -> None:
    with open("src/skills/registry.yaml") as fh:
        registry = yaml.safe_load(fh)
    entries = registry["skills"] if isinstance(registry, dict) else registry
    skills = {s["id"]: s for s in entries}

    for skill_id in ("gl.record_expense", "gl.record_income"):
        schema = skills[skill_id]["inputSchema"]
        assert "contact" in schema["required"], skill_id
        description = schema["properties"]["contact"]["description"]
        assert "ASK" in description, skill_id
        assert "cash" in description.lower(), skill_id


def test_the_type_is_inferred_from_a_revenue_posting() -> None:
    """Stamping an invoice customer must not file them as a supplier."""
    from src.routes.transactions import infer_counterparty_type

    def tx(*categories):
        return MagicMock(postings=[
            MagicMock(account=MagicMock(category=c)) for c in categories
        ])

    assert infer_counterparty_type(tx("Expense", "Liability")) == "supplier"
    assert infer_counterparty_type(tx("Liability", "Asset", "Revenue")) == "customer"
    assert infer_counterparty_type(tx("Asset", "Asset")) == "supplier"
    assert infer_counterparty_type(MagicMock(postings=[])) == "supplier"


def test_an_existing_contact_keeps_its_own_name_and_type(monkeypatch) -> None:
    """Finding by name is why "Apple" stays one supplier, not two."""
    import asyncio

    calls = {}

    async def _find_or_create(
        db, name, email=None, vat_number=None, type="supplier", entity_id=None
    ):
        calls["name"] = name
        calls["type"] = type
        return MagicMock(id=uuid.uuid4(), name=name), False

    monkeypatch.setattr(
        "src.services.contact_service.ContactService.find_or_create", _find_or_create
    )
    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        resolve_counterparty(MagicMock(), "apple", default_type="supplier")
    )

    assert calls == {"name": "apple", "type": "supplier"}


# ---------------------------------------------------------------------------
# The posting gate: a flagged draft cannot post without its counterparty
# ---------------------------------------------------------------------------


def _account_id_result(account_id):
    result = MagicMock()
    result.all.return_value = [(account_id,)]
    return result


@pytest.mark.asyncio
async def test_the_gate_refuses_a_flagged_draft_with_nothing_named() -> None:
    """The live phone bill: an expense draft with no counterparty must ask."""
    from src.services.orchestrator import (
        CounterpartyRequiredError,
        _enforce_approval,
    )

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_account_id_result(uuid.uuid4()))
    tx = MagicMock(
        id=uuid.uuid4(),
        contact_id=None,
        counterparty_required=True,
        total_amount=20000,
        entity_id=None,
    )

    with patch(
        "src.services.orchestrator._suggest_counterparty",
        new_callable=AsyncMock,
        return_value={"name": "BT Business", "uses": 3},
    ):
        with pytest.raises(CounterpartyRequiredError) as exc:
            await _enforce_approval(db, tx, uuid.uuid4())

    assert exc.value.suggestion == {"name": "BT Business", "uses": 3}
    assert "BT Business" in str(exc.value)
    assert "'cash'" in str(exc.value)


@pytest.mark.asyncio
async def test_the_gate_lets_an_unflagged_journal_post() -> None:
    """Payroll and VAT journals carry expense legs but need no counterparty."""
    from src.services.orchestrator import _enforce_approval

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_account_id_result(uuid.uuid4()))
    tx = MagicMock(
        id=uuid.uuid4(),
        contact_id=None,
        counterparty_required=False,
        total_amount=100,  # below the approval threshold too
        entity_id=None,
    )

    await _enforce_approval(db, tx, uuid.uuid4())  # must not raise


@pytest.mark.asyncio
async def test_the_gate_lets_a_named_draft_post() -> None:
    from src.services.orchestrator import _enforce_approval

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_account_id_result(uuid.uuid4()))
    tx = MagicMock(
        id=uuid.uuid4(),
        contact_id=uuid.uuid4(),
        counterparty_required=True,
        total_amount=100,
        entity_id=None,
    )

    await _enforce_approval(db, tx, uuid.uuid4())


@pytest.mark.asyncio
async def test_the_suggestion_names_the_most_recent_counterparty() -> None:
    """'Who was the phone bill from?' should offer the usual answer."""
    from src.services.contact_service import suggest_counterparty

    db = AsyncMock()
    result = MagicMock()
    result.first.return_value = ("BT Business", 4, None)
    db.execute = AsyncMock(return_value=result)

    suggestion = await suggest_counterparty(db, [uuid.uuid4()])

    assert suggestion == {"name": "BT Business", "uses": 4}
