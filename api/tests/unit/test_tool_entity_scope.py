"""G2: chat/MCP money tools write into the active entity's book.

``gl.record_expense/income/transfer/journal`` created unscoped GBP transactions
inside a USD deployment, so the rows belonged to no book and read in pounds.
They now resolve the single active entity once and carry its id and currency;
``bank.add_account`` no longer defaults to GBP (and its import named a module
that does not exist). No entity keeps the legacy unscoped GBP behaviour.
"""

from __future__ import annotations

import base64
import builtins
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.tool_executor import (
    ToolExecutor,
    ToolExecutorError,
    _bank_add_account,
    _bank_import_csv,
    _bank_import_ofx,
    _gl_journal_entry,
    _gl_record_expense,
    _gl_undo_transaction,
    _migration_stage_bundle,
    _report_run,
)


def _entity(currency: str = "USD") -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), currency=currency)


# ---------------------------------------------------------------------------
# bank.add_account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bank_add_account_on_a_usd_deployment_is_usd_and_stamped() -> None:
    entity = _entity("USD")
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.bank_service.BankService.create_account",
        AsyncMock(return_value=MagicMock()),
    ) as create:
        await _bank_add_account(AsyncMock(), {"name": "Chase Business Checking"})

    data = create.await_args.args[1]
    assert data.currency == "USD"
    assert create.await_args.kwargs["entity_id"] == entity.id


@pytest.mark.asyncio
async def test_bank_add_account_keeps_an_explicit_currency() -> None:
    entity = _entity("USD")
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.bank_service.BankService.create_account",
        AsyncMock(return_value=MagicMock()),
    ) as create:
        await _bank_add_account(
            AsyncMock(), {"name": "Euro account", "currency": "eur"}
        )

    assert create.await_args.args[1].currency == "EUR"


@pytest.mark.asyncio
async def test_bank_add_account_without_an_entity_keeps_gbp_and_legacy_scope() -> None:
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=None),
    ), patch(
        "src.services.bank_service.BankService.create_account",
        AsyncMock(return_value=MagicMock()),
    ) as create:
        await _bank_add_account(AsyncMock(), {"name": "Legacy"})

    assert create.await_args.args[1].currency == "GBP"
    assert create.await_args.kwargs["entity_id"] is None


# ---------------------------------------------------------------------------
# gl.record_expense / gl.journal_entry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_expense_is_stamped_with_the_entity_and_its_currency() -> None:
    entity = _entity("USD")
    created = MagicMock(id=uuid.uuid4())

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.coa_service.CoaService.get_account_by_code",
        AsyncMock(return_value=MagicMock(id=uuid.uuid4())),
    ), patch(
        "src.services.coa_service.CoaService.list_accounts",
        AsyncMock(return_value=[MagicMock(id=uuid.uuid4(), category="Asset", type="Bank")]),
    ), patch(
        "src.services.contact_service.resolve_counterparty",
        AsyncMock(return_value=(MagicMock(id=uuid.uuid4()), False)),
    ), patch(
        "src.services.transaction_service.TransactionService.create_transaction",
        AsyncMock(return_value=created),
    ) as create, patch(
        "src.services.tool_executor._post_with_approval",
        AsyncMock(return_value=MagicMock(id=created.id)),
    ), patch(
        "src.services.transaction_service.TransactionService._transaction_to_response",
        MagicMock(return_value=MagicMock(model_dump=lambda: {"id": str(created.id)})),
    ):
        await _gl_record_expense(
            AsyncMock(),
            {"description": "Laptop", "amount": 150_000, "contact": "cash"},
            user_id=uuid.uuid4(),
        )

    data = create.await_args.args[1]
    assert data.currency == "USD"
    assert create.await_args.kwargs["entity_id"] == entity.id


@pytest.mark.asyncio
async def test_journal_entry_is_stamped_with_the_entity_and_its_currency() -> None:
    entity = _entity("EUR")
    created = MagicMock(id=uuid.uuid4())

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.transaction_service.TransactionService.create_transaction",
        AsyncMock(return_value=created),
    ) as create, patch(
        "src.services.tool_executor._post_with_approval",
        AsyncMock(return_value=MagicMock(id=created.id)),
    ), patch(
        "src.services.transaction_service.TransactionService._transaction_to_response",
        MagicMock(return_value=MagicMock(model_dump=lambda: {"id": str(created.id)})),
    ):
        await _gl_journal_entry(
            AsyncMock(),
            {
                "description": "Accrual",
                "postings": [
                    {"account_id": str(uuid.uuid4()), "debit_amount": 1_000},
                    {"account_id": str(uuid.uuid4()), "credit_amount": 1_000},
                ],
            },
            user_id=uuid.uuid4(),
        )

    data = create.await_args.args[1]
    assert data.currency == "EUR"
    assert create.await_args.kwargs["entity_id"] == entity.id


@pytest.mark.asyncio
async def test_a_journal_entry_without_an_entity_stays_legacy_gbp() -> None:
    created = MagicMock(id=uuid.uuid4())

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=None),
    ), patch(
        "src.services.transaction_service.TransactionService.create_transaction",
        AsyncMock(return_value=created),
    ) as create, patch(
        "src.services.tool_executor._post_with_approval",
        AsyncMock(return_value=MagicMock(id=created.id)),
    ), patch(
        "src.services.transaction_service.TransactionService._transaction_to_response",
        MagicMock(return_value=MagicMock(model_dump=lambda: {"id": str(created.id)})),
    ):
        await _gl_journal_entry(
            AsyncMock(),
            {
                "description": "Legacy accrual",
                "postings": [
                    {"account_id": str(uuid.uuid4()), "debit_amount": 1_000},
                    {"account_id": str(uuid.uuid4()), "credit_amount": 1_000},
                ],
            },
            user_id=uuid.uuid4(),
        )

    data = create.await_args.args[1]
    assert data.currency == "GBP"
    assert create.await_args.kwargs["entity_id"] is None


# ---------------------------------------------------------------------------
# bank.import_csv / bank.import_ofx take uploaded BYTES, never a local path
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["../../../../etc/passwd", "/etc/passwd", "C:\\secrets.csv"])
async def test_bank_import_csv_refuses_a_local_path_and_opens_no_file(
    path: str,
) -> None:
    opened: list[str] = []

    def _record_open(file, *args, **kwargs):
        opened.append(str(file))
        raise AssertionError("no local file may be opened")

    with patch("src.services.bank_service.BankService.import_csv", AsyncMock()) as import_csv:
        with patch.object(builtins, "open", _record_open):
            with pytest.raises(ToolExecutorError) as excinfo:
                await _bank_import_csv(
                    AsyncMock(),
                    {"bank_account_id": str(uuid.uuid4()), "file_path": path},
                )

    assert "file_path" in str(excinfo.value) or "local file" in str(excinfo.value)
    assert opened == []
    import_csv.assert_not_called()


async def test_bank_import_ofx_refuses_a_local_path_and_opens_no_file() -> None:
    opened: list[str] = []

    def _record_open(file, *args, **kwargs):
        opened.append(str(file))
        raise AssertionError("no local file may be opened")

    with patch("src.services.bank_service.BankService.import_ofx", AsyncMock()) as import_ofx:
        with patch.object(builtins, "open", _record_open):
            with pytest.raises(ToolExecutorError):
                await _bank_import_ofx(
                    AsyncMock(),
                    {
                        "bank_account_id": str(uuid.uuid4()),
                        "file_path": "../../../../etc/passwd",
                    },
                )

    assert opened == []
    import_ofx.assert_not_called()


async def test_bank_import_csv_takes_base64_uploaded_content() -> None:
    payload = b"date,description,amount\n2026-01-01,Coffee,-3.50\n"
    with patch(
        "src.services.bank_service.BankService.import_csv",
        AsyncMock(return_value={"imported": 1, "skipped": 0}),
    ) as import_csv:
        result = await _bank_import_csv(
            AsyncMock(),
            {
                "bank_account_id": str(uuid.uuid4()),
                "file_content_base64": base64.b64encode(payload).decode(),
            },
        )

    assert result == {"imported": 1, "skipped": 0}
    assert import_csv.await_args.args[2] == payload


async def test_bank_import_csv_refuses_invalid_base64() -> None:
    with patch("src.services.bank_service.BankService.import_csv", AsyncMock()) as import_csv:
        with pytest.raises(ToolExecutorError):
            await _bank_import_csv(
                AsyncMock(),
                {
                    "bank_account_id": str(uuid.uuid4()),
                    "file_content_base64": "not base64 at all!!",
                },
            )

    import_csv.assert_not_called()


async def test_bank_import_csv_requires_uploaded_bytes_or_a_document() -> None:
    with patch("src.services.bank_service.BankService.import_csv", AsyncMock()) as import_csv:
        with pytest.raises(ToolExecutorError):
            await _bank_import_csv(
                AsyncMock(), {"bank_account_id": str(uuid.uuid4())}
            )

    import_csv.assert_not_called()


async def test_bank_import_csv_can_use_an_uploaded_document() -> None:
    content = b"date,amount\n2026-01-01,5\n"
    document = SimpleNamespace(content=content)
    with patch(
        "src.services.document_service.DocumentService.get_document_raw",
        AsyncMock(return_value=document),
    ), patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=None),
    ), patch(
        "src.services.bank_service.BankService.import_csv",
        AsyncMock(return_value={"imported": 2, "skipped": 0}),
    ) as import_csv:
        result = await _bank_import_csv(
            AsyncMock(),
            {
                "bank_account_id": str(uuid.uuid4()),
                "document_id": str(uuid.uuid4()),
            },
        )

    assert result == {"imported": 2, "skipped": 0}
    assert import_csv.await_args.args[2] == content


# ---------------------------------------------------------------------------
# Scoped reads: gl.list_transactions / gl.transaction_detail / invoice.list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gl_list_transactions_reads_only_the_resolved_entitys_book() -> None:
    """A multi-company deployment must not sum every company's ledger."""
    entity = _entity("USD")
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.transaction_service.TransactionService.list_transactions",
        AsyncMock(return_value=([], 0)),
    ) as listing:
        result = await ToolExecutor.execute(
            AsyncMock(), "gl.list_transactions", {}
        )

    assert result["success"] is True
    assert listing.await_args.kwargs["entity_id"] == entity.id


@pytest.mark.asyncio
async def test_gl_list_transactions_refuses_an_ambiguous_deployment() -> None:
    """Several active entities are a refusal, not a silent global listing."""
    from src.services.entity_service import AmbiguousEntityError

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(side_effect=AmbiguousEntityError([uuid.uuid4(), uuid.uuid4()])),
    ), patch(
        "src.services.transaction_service.TransactionService.list_transactions",
        AsyncMock(),
    ) as listing:
        result = await ToolExecutor.execute(
            AsyncMock(), "gl.list_transactions", {}
        )

    assert result["success"] is False
    assert "Multiple active entities" in result["error"]
    listing.assert_not_awaited()


@pytest.mark.asyncio
async def test_gl_transaction_detail_passes_the_entity_scope_to_the_lookup() -> None:
    entity = _entity("USD")
    tx_id = uuid.uuid4()
    response = {"reference": "JE-2026-0001", "description": "Sale", "postings": []}

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.transaction_service.TransactionService.get_transaction",
        AsyncMock(return_value=MagicMock()),
    ) as lookup, patch(
        "src.services.transaction_service.TransactionService._transaction_to_response",
        MagicMock(return_value=MagicMock(model_dump=lambda: response)),
    ):
        result = await ToolExecutor.execute(
            AsyncMock(), "gl.transaction_detail", {"transaction_id": str(tx_id)}
        )

    assert result["success"] is True
    assert lookup.await_args.kwargs["entity_id"] == entity.id


@pytest.mark.asyncio
async def test_invoice_list_passes_the_entity_scope() -> None:
    entity = _entity("USD")
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.invoice_service.InvoiceService.list_invoices",
        AsyncMock(return_value=([], 0)),
    ) as listing:
        result = await ToolExecutor.execute(AsyncMock(), "invoice.list", {})

    assert result["success"] is True
    assert listing.await_args.kwargs["entity_id"] == entity.id


# ---------------------------------------------------------------------------
# gl.undo_transaction — entity scope, invoice ownership and the posting gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_accountant_may_reverse_an_ordinary_posted_transaction() -> None:
    """A reversal posts a new entry, so it passes the same gate the REST
    route passes, with the request's entity scope."""
    entity = _entity("USD")
    posted = MagicMock(id=uuid.uuid4())
    posted_id = posted.id

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.transaction_service.TransactionService.get_transaction",
        AsyncMock(return_value=posted),
    ), patch(
        "src.services.transaction_service.TransactionService._invoice_owner_id",
        AsyncMock(return_value=None),
    ), patch(
        "src.services.orchestrator.ensure_approved",
        AsyncMock(),
    ) as gate, patch(
        "src.services.transaction_service.TransactionService.reverse_transaction",
        AsyncMock(return_value=posted),
    ) as reverse, patch(
        "src.services.transaction_service.TransactionService._transaction_to_response",
        MagicMock(return_value=MagicMock(model_dump=lambda: {"id": str(posted_id)})),
    ):
        result = await ToolExecutor.execute(
            AsyncMock(),
            "gl.undo_transaction",
            {"transaction_id": str(posted_id)},
            user_id=uuid.uuid4(),
            user_role="accountant",
        )

    assert result["success"] is True
    gate.assert_awaited_once()
    assert reverse.await_args.kwargs["entity_id"] == entity.id


@pytest.mark.asyncio
async def test_a_cross_entity_reversal_is_refused_as_not_found() -> None:
    from src.services.transaction_service import TransactionNotFoundError

    tx_id = uuid.uuid4()
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=_entity("USD")),
    ), patch(
        "src.services.transaction_service.TransactionService.get_transaction",
        AsyncMock(return_value=None),
    ), patch(
        "src.services.transaction_service.TransactionService.reverse_transaction",
        AsyncMock(),
    ) as reverse:
        with pytest.raises(TransactionNotFoundError):
            await _gl_undo_transaction(
                AsyncMock(), {"transaction_id": str(tx_id)}, user_id=uuid.uuid4()
            )

    reverse.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_invoice_owned_journal_cannot_be_reversed_from_chat() -> None:
    from src.services.transaction_service import TransactionOwnedByInvoiceError

    tx_id = uuid.uuid4()
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=_entity("USD")),
    ), patch(
        "src.services.transaction_service.TransactionService.get_transaction",
        AsyncMock(return_value=MagicMock(id=tx_id)),
    ), patch(
        "src.services.transaction_service.TransactionService._invoice_owner_id",
        AsyncMock(return_value=uuid.uuid4()),
    ), patch(
        "src.services.orchestrator.ensure_approved",
        AsyncMock(),
    ) as gate, patch(
        "src.services.transaction_service.TransactionService.reverse_transaction",
        AsyncMock(),
    ) as reverse:
        with pytest.raises(TransactionOwnedByInvoiceError):
            await _gl_undo_transaction(
                AsyncMock(), {"transaction_id": str(tx_id)}, user_id=uuid.uuid4()
            )

    gate.assert_not_awaited()
    reverse.assert_not_awaited()


# ---------------------------------------------------------------------------
# recon.create_and_match — the service's request object, actor and scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recon_create_and_match_passes_the_request_actor_and_entity() -> None:
    """The handler used to send four kwargs the service no longer accepts
    (``TypeError`` on every call) and no actor, so the created entry posted
    around the approval gate."""
    entity = _entity("USD")
    reconciliation_id = uuid.uuid4()
    bank_tx_id = uuid.uuid4()
    named_account_id = uuid.uuid4()
    bank_gl_account = SimpleNamespace(
        id=uuid.uuid4(), category="Asset", type="Bank"
    )
    match = MagicMock()
    match.model_dump.return_value = {"id": str(uuid.uuid4())}
    user_id = uuid.uuid4()

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.reconciliation_service.ReconciliationService._get_bank_transaction",
        AsyncMock(return_value=SimpleNamespace(amount=-5_000)),
    ), patch(
        "src.services.coa_service.CoaService.list_accounts",
        AsyncMock(return_value=[bank_gl_account]),
    ), patch(
        "src.services.reconciliation_service.ReconciliationService.create_and_match",
        AsyncMock(return_value=match),
    ) as create:
        result = await ToolExecutor.execute(
            AsyncMock(),
            "recon.create_and_match",
            {
                "reconciliation_id": str(reconciliation_id),
                "bank_transaction_id": str(bank_tx_id),
                "description": "Card fee",
                "amount": 500,
                "account_id": str(named_account_id),
            },
            user_id=user_id,
            user_role="accountant",
        )

    assert result["success"] is True
    data = create.await_args.args[2]
    assert data.debit_account_id == named_account_id
    assert data.credit_account_id == bank_gl_account.id
    assert data.amount == 500
    assert create.await_args.kwargs["user_id"] == user_id
    assert create.await_args.kwargs["entity_id"] == entity.id


@pytest.mark.asyncio
async def test_recon_create_and_match_accepts_both_named_legs() -> None:
    entity = _entity()
    debit_id, credit_id = uuid.uuid4(), uuid.uuid4()
    match = MagicMock()
    match.model_dump.return_value = {"id": str(uuid.uuid4())}
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.reconciliation_service.ReconciliationService.create_and_match",
        AsyncMock(return_value=match),
    ) as create:
        await ToolExecutor.execute(
            AsyncMock(),
            "recon.create_and_match",
            {
                "reconciliation_id": str(uuid.uuid4()),
                "bank_transaction_id": str(uuid.uuid4()),
                "debit_account_id": str(debit_id),
                "credit_account_id": str(credit_id),
                "amount": 900,
            },
            user_id=uuid.uuid4(),
            user_role="accountant",
        )

    data = create.await_args.args[2]
    assert data.debit_account_id == debit_id
    assert data.credit_account_id == credit_id


# ---------------------------------------------------------------------------
# What a failed tool may tell the client
# ---------------------------------------------------------------------------


def test_an_internal_failure_is_one_generic_sentence() -> None:
    """A driver/library error's text is an implementation detail."""
    from src.services.tool_executor import client_error_message

    message = client_error_message(
        RuntimeError("connection to server at 'db.internal' failed")
    )
    assert message == (
        "The tool could not complete because of an internal error. "
        "The details were written to the server log."
    )


def test_a_credential_inside_a_product_refusal_is_redacted() -> None:
    """A user-facing refusal may wrap a lower-level message; a DSN inside it
    must still never reach the client."""
    from src.services.tool_executor import (
        ToolExecutorError,
        client_error_message,
    )

    message = client_error_message(
        ToolExecutorError(
            "could not connect: postgresql://ledger:sup3rsecret@db/x"
        )
    )
    assert "sup3rsecret" not in message
    assert "postgresql://ledger:<redacted>@db/x" in message
    assert "could not connect" in message


# ---------------------------------------------------------------------------
# report.run — a resolved entity, never a silent unscoped report
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_report_run_refuses_to_sum_every_entitys_postings() -> None:
    from src.services.entity_service import AmbiguousEntityError

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(side_effect=AmbiguousEntityError([uuid.uuid4(), uuid.uuid4()])),
    ), patch(
        "src.services.report_service.ReportService.run_pl",
        AsyncMock(),
    ) as run:
        with pytest.raises(ToolExecutorError) as excinfo:
            await _report_run(
                AsyncMock(),
                {"report_type": "profit_and_loss"},
            )

    assert "Multiple active entities" in str(excinfo.value)
    run.assert_not_awaited()


# ---------------------------------------------------------------------------
# migration.stage_bundle — the entity must be an ACTIVE company
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_staging_a_cutover_into_an_inactive_entity_is_refused() -> None:
    from src.services.entity_service import EntityNotFoundError

    entity_id = uuid.uuid4()
    with patch(
        "src.services.entity_service.require_active_entity",
        AsyncMock(side_effect=EntityNotFoundError(entity_id)),
    ), patch(
        "src.services.opening_item_service.OpeningItemService.create_batch",
        AsyncMock(),
    ) as create_batch:
        with pytest.raises(ToolExecutorError) as excinfo:
            await _migration_stage_bundle(
                AsyncMock(),
                {
                    "entity_id": str(entity_id),
                    "source_platform": "xero",
                    "cutover_date": "2026-01-01",
                    "currency": "GBP",
                    "idempotency_key": str(uuid.uuid4()),
                },
            )

    assert "not found" in str(excinfo.value)
    create_batch.assert_not_awaited()
