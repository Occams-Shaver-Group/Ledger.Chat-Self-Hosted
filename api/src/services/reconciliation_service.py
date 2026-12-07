"""Business logic for Manual Bank Reconciliation — ReconciliationService."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.bank_account import BankAccount, BankTransaction
from src.models.reconciliation import (
    ReconciliationMatch,
    ReconciliationSession,
)
from src.models.transaction import Transaction, Posting
from src.services.transaction_service import (
    AccountNotFoundError,
    IdempotencyConflictError,
    TransactionNotDraftError,
    TransactionService,
    TransactionServiceError,
)
from src.validators.reconciliation import (
    CreateAndMatchRequest,
    MatchRequest,
    ReconciliationMatchResponse,
    ReconciliationSessionResponse,
    ReconciliationReport,
    StartReconciliation,
)
from src.validators.transaction import PostingCreate, TransactionCreate


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class ReconciliationServiceError(Exception):
    """Base exception for reconciliation service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class SessionNotFoundError(ReconciliationServiceError):
    """Reconciliation session not found."""

    def __init__(self, session_id: uuid.UUID) -> None:
        super().__init__(
            f"Reconciliation session '{session_id}' not found",
            status_code=404,
        )


class SessionClosedError(ReconciliationServiceError):
    """Session is already closed."""

    def __init__(self, session_id: uuid.UUID) -> None:
        super().__init__(
            f"Reconciliation session '{session_id}' is already closed",
            status_code=422,
        )


class BankAccountNotFoundError(ReconciliationServiceError):
    """Bank account not found."""

    def __init__(self, account_id: uuid.UUID) -> None:
        super().__init__(
            f"Bank account '{account_id}' not found",
            status_code=404,
        )


class BankTransactionNotFoundError(ReconciliationServiceError):
    """Bank transaction not found."""

    def __init__(self, transaction_id: uuid.UUID) -> None:
        super().__init__(
            f"Bank transaction '{transaction_id}' not found",
            status_code=404,
        )


class TransactionNotFoundError(ReconciliationServiceError):
    """Ledger transaction not found."""

    def __init__(self, transaction_id: uuid.UUID) -> None:
        super().__init__(
            f"Transaction '{transaction_id}' not found",
            status_code=404,
        )


class BankTransactionAlreadyMatchedError(ReconciliationServiceError):
    """Bank transaction is already reconciled."""

    def __init__(self, transaction_id: uuid.UUID) -> None:
        super().__init__(
            f"Bank transaction '{transaction_id}' is already reconciled",
            status_code=422,
        )


# ---------------------------------------------------------------------------
# ReconciliationService
# ---------------------------------------------------------------------------


class ReconciliationService:
    """Stateless service for reconciliation session and match operations."""

    # ------------------------------------------------------------------
    # Response mapping
    # ------------------------------------------------------------------

    @staticmethod
    def _session_to_response(session: ReconciliationSession) -> ReconciliationSessionResponse:
        """Map a ReconciliationSession ORM instance to a response schema."""
        return ReconciliationSessionResponse.model_validate(session)

    @staticmethod
    def _match_to_response(match: ReconciliationMatch) -> ReconciliationMatchResponse:
        """Map a ReconciliationMatch ORM instance to a response schema."""
        return ReconciliationMatchResponse.model_validate(match)

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    @staticmethod
    async def start_session(
        db: AsyncSession,
        data: StartReconciliation,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> ReconciliationSessionResponse:
        """Create a new reconciliation session.

        Verifies the bank account exists, belongs to the caller's book (when
        a scope is supplied), and counts unmatched bank lines within the
        date range.

        ``entity_id`` is the request's resolved company (review finding 8).
        A session on another company's bank account answers 404, exactly like
        a missing id, so the other book is not disclosed. ``None`` is the
        legacy NULL-scoped book, never "any company".
        """
        # Verify bank account exists (and is in the caller's book)
        stmt = select(BankAccount).where(BankAccount.id == data.bank_account_id)
        result = await db.execute(stmt)
        account = result.scalar_one_or_none()
        if account is None:
            raise BankAccountNotFoundError(data.bank_account_id)
        # The account's owner must be exactly the caller's book.  None is
        # the legacy NULL book, not "any company" (review finding 8).
        account_entity = getattr(account, "entity_id", None)
        if account_entity != entity_id:
            raise BankAccountNotFoundError(data.bank_account_id)

        # Count total bank lines in date range
        count_stmt = select(func.count()).where(
            BankTransaction.bank_account_id == data.bank_account_id,
            BankTransaction.date >= data.start_date,
            BankTransaction.date <= data.end_date,
        )
        count_result = await db.execute(count_stmt)
        total_bank_lines = count_result.scalar_one()

        # Count unmatched bank lines
        unmatched_stmt = select(func.count()).where(
            BankTransaction.bank_account_id == data.bank_account_id,
            BankTransaction.date >= data.start_date,
            BankTransaction.date <= data.end_date,
            BankTransaction.status != "reconciled",
        )
        unmatched_result = await db.execute(unmatched_stmt)
        unmatched_count = unmatched_result.scalar_one()

        session = ReconciliationSession(
            bank_account_id=data.bank_account_id,
            start_date=data.start_date,
            end_date=data.end_date,
            opening_balance=data.opening_balance,
            closing_balance=data.closing_balance,
            total_bank_lines=total_bank_lines,
            unmatched_count=unmatched_count,
            matched_count=0,
            status="open",
        )
        db.add(session)
        await db.commit()
        await db.refresh(session)
        return ReconciliationService._session_to_response(session)

    # ------------------------------------------------------------------
    # Matching operations
    # ------------------------------------------------------------------

    @staticmethod
    async def _get_open_session(
        db: AsyncSession,
        session_id: uuid.UUID,
    ) -> ReconciliationSession:
        """Load a session, raising if not found or closed."""
        stmt = select(ReconciliationSession).where(
            ReconciliationSession.id == session_id
        )
        result = await db.execute(stmt)
        session = result.scalar_one_or_none()
        if session is None:
            raise SessionNotFoundError(session_id)
        if session.status == "closed":
            raise SessionClosedError(session_id)
        return session

    @staticmethod
    async def _get_bank_transaction(
        db: AsyncSession,
        bank_transaction_id: uuid.UUID,
        *,
        for_update: bool = False,
    ) -> BankTransaction:
        """Load a bank transaction, raising if not found or already reconciled.

        ``for_update`` serialises the match path: two concurrent matches both
        read ``status != reconciled`` without it. The conditional update in
        :meth:`_mark_reconciled` is the second, commit-safe backstop (the
        approval gate inside ``create_and_match`` can commit and release the
        row lock before the match is inserted).
        """
        stmt = select(BankTransaction).where(
            BankTransaction.id == bank_transaction_id
        )
        if for_update:
            stmt = stmt.with_for_update()
        result = await db.execute(stmt)
        bt = result.scalar_one_or_none()
        if bt is None:
            raise BankTransactionNotFoundError(bank_transaction_id)
        if bt.status == "reconciled":
            raise BankTransactionAlreadyMatchedError(bank_transaction_id)
        return bt

    @staticmethod
    async def _mark_reconciled(
        db: AsyncSession,
        bt: BankTransaction,
        transaction_id: Optional[uuid.UUID],
    ) -> None:
        """Atomically claim the bank line, refusing a concurrent second match.

        ``UPDATE ... WHERE status <> 'reconciled'`` is the compare-and-swap:
        the database, not a read-then-write in Python, decides which caller
        wins. ``rowcount == 0`` means another request already reconciled the
        line, so this caller must roll back rather than insert a second match.
        """
        result = await db.execute(
            update(BankTransaction)
            .where(
                BankTransaction.id == bt.id,
                BankTransaction.status != "reconciled",
            )
            .values(
                status="reconciled",
                matched_transaction_id=transaction_id,
            )
        )
        rowcount = getattr(result, "rowcount", None)
        if isinstance(rowcount, int) and rowcount != 1:
            raise BankTransactionAlreadyMatchedError(bt.id)
        bt.status = "reconciled"
        bt.matched_transaction_id = transaction_id

    @staticmethod
    def _assert_line_in_session(
        session: ReconciliationSession,
        bt: BankTransaction,
    ) -> None:
        """Refuse a bank line that this session does not own (Kolega H13).

        A reconciliation session belongs to ONE bank account and ONE date
        window.  Without this check, a session opened on company A's account
        could reconcile — and mark as reconciled — a line from company B's
        account, and the counts in A's report would silently describe B's
        money.

        A line from another account answers like a missing id (404): the
        caller has no business learning which other book holds it.  A line
        outside the period is a 422: it exists in this book, but the session
        did not open over it.
        """
        if bt.bank_account_id != session.bank_account_id:
            raise BankTransactionNotFoundError(bt.id)
        if not (session.start_date <= bt.date <= session.end_date):
            raise ReconciliationServiceError(
                f"Bank transaction '{bt.id}' is outside the session's "
                f"date range ({session.start_date} to {session.end_date})",
                status_code=422,
            )

    @staticmethod
    async def _session_entity_id(
        db: AsyncSession,
        session: ReconciliationSession,
    ) -> Optional[uuid.UUID]:
        """The company that owns the session's bank account (Kolega H13).

        The FK guarantees the account exists in a real database; a session
        double may not, and a non-UUID scope is the legacy (NULL) book, so
        both degrade to ``None`` exactly like ``create_and_match`` does.
        """
        bank_account = await db.get(BankAccount, session.bank_account_id)
        raw = getattr(bank_account, "entity_id", None)
        return raw if isinstance(raw, uuid.UUID) else None

    @staticmethod
    def _assert_ledger_entity(
        entity_id: Optional[uuid.UUID],
        transaction: Transaction,
    ) -> None:
        """Refuse a ledger transaction from another company's book (H13).

        Matching A's bank line to B's journal entry would reconcile two
        different companies' money.  The refusal is a 404, like an id that
        does not exist, so the other book is not disclosed.
        """
        raw = getattr(transaction, "entity_id", None)
        transaction_entity = raw if isinstance(raw, uuid.UUID) else None
        if transaction_entity != entity_id:
            raise TransactionNotFoundError(transaction.id)

    @staticmethod
    async def _update_session_counts(
        db: AsyncSession,
        session: ReconciliationSession,
    ) -> None:
        """Recalculate matched/unmatched counts for the session."""
        # Count matches in this session
        matched_stmt = select(func.count()).where(
            ReconciliationMatch.session_id == session.id
        )
        matched_result = await db.execute(matched_stmt)
        matched_count = matched_result.scalar_one()

        # Count unmatched bank lines remaining
        unmatched_stmt = select(func.count()).where(
            BankTransaction.bank_account_id == session.bank_account_id,
            BankTransaction.date >= session.start_date,
            BankTransaction.date <= session.end_date,
            BankTransaction.status != "reconciled",
        )
        unmatched_result = await db.execute(unmatched_stmt)
        unmatched_count = unmatched_result.scalar_one()

        session.matched_count = matched_count
        session.unmatched_count = unmatched_count
        await db.commit()

    @staticmethod
    async def match_one_to_one(
        db: AsyncSession,
        session_id: uuid.UUID,
        bank_transaction_id: uuid.UUID,
        transaction_id: uuid.UUID,
    ) -> ReconciliationMatchResponse:
        """Match one bank transaction to exactly one ledger transaction.

        Verifies both exist, creates the match record, and marks the
        bank transaction as reconciled.
        """
        session = await ReconciliationService._get_open_session(db, session_id)
        bt = await ReconciliationService._get_bank_transaction(
            db, bank_transaction_id, for_update=True
        )
        ReconciliationService._assert_line_in_session(session, bt)
        session_entity = await ReconciliationService._session_entity_id(db, session)

        # Verify ledger transaction exists
        stmt = select(Transaction).where(Transaction.id == transaction_id)
        result = await db.execute(stmt)
        tx = result.scalar_one_or_none()
        if tx is None:
            raise TransactionNotFoundError(transaction_id)
        ReconciliationService._assert_ledger_entity(session_entity, tx)

        # Calculate amount difference
        # Bank amount: negative = debit/out, positive = credit/in
        # For match comparison, use absolute values
        bank_abs = abs(bt.amount)
        ledger_abs = abs(tx.total_amount or 0)
        amount_difference = abs(bank_abs - ledger_abs)

        match_type = "one_to_one" if amount_difference == 0 else "partial"

        match = ReconciliationMatch(
            session_id=session.id,
            bank_transaction_id=bank_transaction_id,
            transaction_id=transaction_id,
            match_type=match_type,
            amount_difference=amount_difference,
        )
        db.add(match)

        # The row is held FOR UPDATE from the read above; the lock, not a
        # second statement, is what makes a concurrent second match wait.
        bt.status = "reconciled"
        bt.matched_transaction_id = transaction_id

        await db.commit()
        await db.refresh(match)

        # Update session counts
        await ReconciliationService._update_session_counts(db, session)

        return ReconciliationService._match_to_response(match)

    @staticmethod
    async def match_one_to_many(
        db: AsyncSession,
        session_id: uuid.UUID,
        bank_transaction_id: uuid.UUID,
        transaction_ids: list[uuid.UUID],
    ) -> list[ReconciliationMatchResponse]:
        """Match one bank transaction to multiple ledger transactions.

        Creates a match record for each ledger transaction and tracks the
        total amount difference.
        """
        session = await ReconciliationService._get_open_session(db, session_id)
        bt = await ReconciliationService._get_bank_transaction(
            db, bank_transaction_id, for_update=True
        )
        ReconciliationService._assert_line_in_session(session, bt)
        session_entity = await ReconciliationService._session_entity_id(db, session)

        # Verify all ledger transactions exist
        stmt = select(Transaction).where(Transaction.id.in_(transaction_ids))
        result = await db.execute(stmt)
        transactions = {t.id: t for t in result.scalars().all()}
        for tid in transaction_ids:
            if tid not in transactions:
                raise TransactionNotFoundError(tid)
            ReconciliationService._assert_ledger_entity(
                session_entity, transactions[tid]
            )

        # Calculate total matched amount
        total_ledger_amount = sum(
            abs(t.total_amount or 0) for t in transactions.values()
        )
        bank_abs = abs(bt.amount)
        amount_difference = abs(bank_abs - total_ledger_amount)

        matches = []
        for i, tid in enumerate(transaction_ids):
            tx = transactions[tid]
            # First match gets the overall type, subsequent get one_to_many
            if i == 0:
                match_type = "one_to_many" if amount_difference == 0 else "partial"
            else:
                match_type = "one_to_many"

            match = ReconciliationMatch(
                session_id=session.id,
                bank_transaction_id=bank_transaction_id,
                transaction_id=tid,
                match_type=match_type,
                amount_difference=amount_difference if i == 0 else 0,
            )
            db.add(match)
            matches.append(match)

        # Row lock held from the read; see match_one_to_one.
        bt.status = "reconciled"
        bt.matched_transaction_id = transaction_ids[0] if transaction_ids else None

        await db.commit()
        for m in matches:
            await db.refresh(m)

        # Update session counts
        await ReconciliationService._update_session_counts(db, session)

        return [ReconciliationService._match_to_response(m) for m in matches]

    @staticmethod
    async def create_and_match(
        db: AsyncSession,
        session_id: uuid.UUID,
        data: CreateAndMatchRequest,
        *,
        user_id: Optional[uuid.UUID] = None,
        entity_id: Optional[uuid.UUID] = None,
    ) -> ReconciliationMatchResponse:
        """Create a new GL transaction via TransactionService and match it to a bank line.

        The bank_transaction_id must be a bank line that is not yet reconciled.
        The system creates a new double-entry transaction, posts it, and creates
        a match record.

        ``user_id`` is the authenticated actor: the created entry is a ledger
        posting like any other, so it passes the same approval gate
        (``ensure_approved``) before it may post. Without this, reconciling a
        line was a second door around the threshold gate. ``entity_id`` is the
        request's book scope; a session on another company's bank account is
        a 404, never a cross-book reconciliation.
        """
        session = await ReconciliationService._get_open_session(db, session_id)
        bt = await ReconciliationService._get_bank_transaction(
            db, data.bank_transaction_id, for_update=True
        )
        ReconciliationService._assert_line_in_session(session, bt)

        session_entity = await ReconciliationService._session_entity_id(db, session)
        if entity_id is not None and session_entity != entity_id:
            raise SessionNotFoundError(session_id)

        # Build TransactionCreate with debit/credit postings
        # The bank amount indicates direction: negative = money out (debit), positive = money in (credit)
        # Debit posting → debit_account_id, Credit posting → credit_account_id
        posting1 = PostingCreate(
            account_id=data.debit_account_id,
            debit_amount=data.amount,
            credit_amount=0,
            description=data.description,
        )
        posting2 = PostingCreate(
            account_id=data.credit_account_id,
            debit_amount=0,
            credit_amount=data.amount,
            description=data.description,
        )

        # The entry belongs to the bank line's own book: the bank account's
        # ENTITY, and money in that entity's currency — one company keeps one
        # book. The account's own currency is only a fallback for the legacy
        # (no-entity) scope, and GBP when neither names one. Setup used to
        # create bank accounts as GBP and stamp the entity afterwards, so
        # trusting the account's currency refused every setup-created account
        # on a USD entity (422 on every reconcile).
        from src.models.bank_account import BankAccount
        from src.models.entity import Entity

        bank_account = await db.get(BankAccount, bt.bank_account_id)
        raw_entity_id = getattr(bank_account, "entity_id", None)
        entry_entity_id = (
            raw_entity_id if isinstance(raw_entity_id, uuid.UUID) else None
        )
        raw_currency = getattr(bank_account, "currency", None)
        entry_currency: str | None = None
        if entry_entity_id is not None:
            entity = await db.get(Entity, entry_entity_id)
            stored = getattr(entity, "currency", None)
            if isinstance(stored, str) and stored.strip():
                entry_currency = stored
        elif isinstance(raw_currency, str) and raw_currency.strip():
            entry_currency = raw_currency
        entry_currency = entry_currency or "GBP"

        # A retry must not mint a second draft for the same bank line. The
        # key is derived from (session, bank line), so an attempt after a
        # refused approval finds the first draft instead of duplicating it —
        # the old ``uuid4()`` made every retry a fresh orphan.
        idempotency_key = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"reconciliation:{session_id}:{data.bank_transaction_id}",
        )

        txn_data = TransactionCreate(
            description=data.description,
            currency=entry_currency,
            effective_date=bt.date,
            postings=[posting1, posting2],
            idempotency_key=idempotency_key,
        )

        # Import before the try: the except arms reference these names, and a
        # failure inside create_transaction must not become an
        # UnboundLocalError instead of the intended 404/422.
        from src.services.orchestrator import (
            ApprovalRequiredError,
            SystemActorRequiredError,
            ensure_approved,
        )

        adopted = False
        try:
            # ``commit=False`` keeps the draft uncommitted until the gate has
            # decided. It is NOT a single atomic unit, though: the threshold
            # gate's ``ApprovalService.create_request`` commits the session,
            # because a pending request must survive this call for the user
            # to approve it. So on a refusal the draft AND its pending
            # request are committed together — the draft is not an orphan,
            # it is the thing the request points at. The deterministic
            # idempotency key makes the retry adopt that same draft.
            try:
                transaction = await TransactionService.create_transaction(
                    db, txn_data, entity_id=entry_entity_id, commit=False
                )
            except IdempotencyConflictError as exc:
                # This bank line was already drafted by an earlier attempt
                # (typically one that returned "needs approval"). Reuse it —
                # but only if it belongs to this book; anything else is a
                # genuine conflict and is re-raised.
                existing = await db.get(Transaction, exc.existing_transaction_id)
                if existing is None or getattr(
                    existing, "entity_id", None
                ) != entry_entity_id:
                    raise
                transaction = existing
                adopted = True
            # The same gate every posting path uses: a reconciliation
            # entry above the auto-approval threshold needs an approved
            # request before it may post. There is no "but it came from
            # the bank screen" exemption.
            await ensure_approved(db, transaction.id, user_id)
            try:
                # Post the transaction — scoped to the entry's own book.
                transaction = await TransactionService.post_transaction(
                    db, transaction.id, entity_id=entry_entity_id
                )
            except TransactionNotDraftError:
                # The adopted row was already posted by the attempt that got
                # this far (the match, not the posting, is what failed), so
                # this retry only has to complete the match. Any other
                # non-draft state is a genuine refusal.
                if not adopted or getattr(transaction, "status", None) != "posted":
                    raise
        except ApprovalRequiredError as exc:
            await db.rollback()
            raise ReconciliationServiceError(
                f"the reconciliation entry needs approval request "
                f"{exc.approval_id} to be approved before it can post",
                status_code=409,
            ) from exc
        except SystemActorRequiredError as exc:
            await db.rollback()
            raise ReconciliationServiceError(str(exc), status_code=409) from exc
        except AccountNotFoundError as exc:
            await db.rollback()
            raise ReconciliationServiceError(exc.message, status_code=exc.status_code)
        except TransactionServiceError as exc:
            await db.rollback()
            raise ReconciliationServiceError(exc.message, status_code=exc.status_code)

        # Calculate amount difference
        bank_abs = abs(bt.amount)
        ledger_abs = abs(transaction.total_amount or 0)
        amount_difference = abs(bank_abs - ledger_abs)

        match_type = "new_entry" if amount_difference == 0 else "partial"

        match = ReconciliationMatch(
            session_id=session.id,
            bank_transaction_id=data.bank_transaction_id,
            transaction_id=transaction.id,
            match_type=match_type,
            amount_difference=amount_difference,
            description=data.description,
        )
        db.add(match)

        # Mark bank transaction as reconciled. The approval gate above may
        # have committed and released the row lock, so this conditional UPDATE
        # is the authoritative claim, not the earlier status read.
        await ReconciliationService._mark_reconciled(db, bt, transaction.id)

        await db.commit()
        await db.refresh(match)

        # Update session counts
        await ReconciliationService._update_session_counts(db, session)

        return ReconciliationService._match_to_response(match)

    # ------------------------------------------------------------------
    # Status & reporting
    # ------------------------------------------------------------------

    @staticmethod
    async def get_session_status(
        db: AsyncSession,
        session_id: uuid.UUID,
    ) -> ReconciliationSessionResponse:
        """Return the current status of a reconciliation session.

        Refreshes counts before returning.
        """
        stmt = select(ReconciliationSession).where(
            ReconciliationSession.id == session_id
        )
        result = await db.execute(stmt)
        session = result.scalar_one_or_none()
        if session is None:
            raise SessionNotFoundError(session_id)

        # Refresh counts
        await ReconciliationService._update_session_counts(db, session)
        await db.refresh(session)

        return ReconciliationService._session_to_response(session)

    @staticmethod
    async def generate_report(
        db: AsyncSession,
        session_id: uuid.UUID,
    ) -> ReconciliationReport:
        """Generate a reconciliation report for the session.

        Includes opening/closing balances, matched net amount, difference,
        and all match details.
        """
        stmt = select(ReconciliationSession).where(
            ReconciliationSession.id == session_id
        )
        result = await db.execute(stmt)
        session = result.scalar_one_or_none()
        if session is None:
            raise SessionNotFoundError(session_id)

        # Refresh counts
        await ReconciliationService._update_session_counts(db, session)

        # Get all matches
        matches_stmt = select(ReconciliationMatch).where(
            ReconciliationMatch.session_id == session.id
        ).order_by(ReconciliationMatch.created_at)
        matches_result = await db.execute(matches_stmt)
        matches = list(matches_result.scalars().all())

        # Calculate net matched amount from bank transactions
        matched_amount_stmt = select(func.coalesce(func.sum(BankTransaction.amount), 0)).where(
            BankTransaction.bank_account_id == session.bank_account_id,
            BankTransaction.date >= session.start_date,
            BankTransaction.date <= session.end_date,
            BankTransaction.status == "reconciled",
        )
        matched_result = await db.execute(matched_amount_stmt)
        matched_net_amount = matched_result.scalar_one()

        # Difference = opening_balance + matched_net_amount - closing_balance
        difference = session.opening_balance + matched_net_amount - session.closing_balance

        return ReconciliationReport(
            session_id=session.id,
            bank_account_id=session.bank_account_id,
            start_date=session.start_date,
            end_date=session.end_date,
            opening_balance=session.opening_balance,
            closing_balance=session.closing_balance,
            total_bank_lines=session.total_bank_lines,
            matched_count=session.matched_count,
            unmatched_count=session.unmatched_count,
            matched_net_amount=matched_net_amount,
            difference=difference,
            matches=[ReconciliationService._match_to_response(m) for m in matches],
        )

    @staticmethod
    async def close_session(
        db: AsyncSession,
        session_id: uuid.UUID,
    ) -> ReconciliationSessionResponse:
        """Close a reconciliation session.

        Sets status to 'closed' and records closed_at timestamp.
        """
        stmt = select(ReconciliationSession).where(
            ReconciliationSession.id == session_id
        )
        result = await db.execute(stmt)
        session = result.scalar_one_or_none()
        if session is None:
            raise SessionNotFoundError(session_id)

        if session.status == "closed":
            raise SessionClosedError(session_id)

        # Final count refresh
        await ReconciliationService._update_session_counts(db, session)

        session.status = "closed"
        session.closed_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(session)

        return ReconciliationService._session_to_response(session)
