"""Cutover verification — Contract F-MA-02.

Proves a Mode A cutover from the batch's **own** postings rather than from a
second import of the source data. For one ``MigrationBatch`` it answers:

* the target trial balance as at the cutover date;
* AR parity — the 1100 control balance the batch posted against the open AR
  items that claim it;
* AP parity — the 2000 control balance against the open AP items;
* the clearing account, which must end at zero;
* the bank identity — book balance against statement plus uncleared
  deposits and withdrawals — when the caller supplies statement balances.

Every amount is integer pence and batch-scoped unless stated. A non-zero
residual is reported, never rounded away: ``variance`` is the sum of the
absolute residuals and ``ok`` is true only when it is zero.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account
from src.models.migration import (
    AP_CONTROL_CODE,
    AR_CONTROL_CODE,
    MigrationBatch,
    OpeningItem,
)
from src.models.transaction import Posting, Transaction
from src.services.report_service import ReportService
from src.validators.migration import MigrationVerifyReport
from src.validators.report import ReportRunRequest

#: The first day a target trial balance could need. The opening TB is dated
#: at the cutover, but a book may carry earlier history; 1900 is before any
#: realistic posting and keeps ``start_date <= end_date`` for every cutover.
_TB_START = date(1900, 1, 1)

#: The control accounts the cutover is proved against.
_CONTROL_CODES = (AR_CONTROL_CODE, AP_CONTROL_CODE)


class MigrationVerifyService:
    """Stateless verifier for one Mode A cutover batch."""

    @staticmethod
    async def verify(
        db: AsyncSession,
        batch: MigrationBatch,
        *,
        statement_balances: Optional[dict[str, int]] = None,
    ) -> MigrationVerifyReport:
        """Verify ``batch`` from the postings already stamped with it.

        ``statement_balances`` is keyed by COA code (e.g. ``{"1200":
        1_120_000}``). When it is ``None`` the bank identity cannot be proved:
        the three bank fields are ``None`` and the bank is not part of ``ok``.
        """
        entity_id = batch.entity_id
        as_of_date = batch.cutover_date

        # The full target book, as at the cutover date.
        target_tb = await ReportService.run_tb(
            db,
            ReportRunRequest(
                template_name="trial_balance",
                start_date=_TB_START,
                end_date=as_of_date,
                entity_id=entity_id,
            ),
            entity_id=entity_id,
        )

        bank_codes = list(statement_balances) if statement_balances else []
        wanted_codes = [*_CONTROL_CODES, *bank_codes]

        accounts = list(
            (
                await db.execute(
                    select(Account).where(
                        Account.entity_id == entity_id,
                        Account.code.in_(wanted_codes),
                    )
                )
            ).scalars().all()
        )
        by_code = {account.code: account for account in accounts}

        # One aggregate for every account the proof reads. Only the batch's
        # committed journals count: a draft is not part of the cutover. A
        # reversal (F-MA-03) is committed too and must be summed, otherwise
        # rolling a batch back would drop its originals' legs and the proof
        # would not net to zero.
        wanted_account_ids = {account.id for account in accounts}
        wanted_account_ids.add(batch.clearing_account_id)
        posting_rows = (
            await db.execute(
                select(
                    Posting.account_id,
                    func.coalesce(func.sum(Posting.debit_amount), 0),
                    func.coalesce(func.sum(Posting.credit_amount), 0),
                )
                .join(Transaction, Transaction.id == Posting.transaction_id)
                .where(
                    Transaction.migration_batch_id == batch.id,
                    Transaction.status.in_(("posted", "reversed")),
                    Posting.account_id.in_(wanted_account_ids),
                )
                .group_by(Posting.account_id)
            )
        ).all()
        balances: dict[uuid.UUID, int] = {
            account_id: int(debit) - int(credit)
            for account_id, debit, credit in posting_rows
        }

        items = list(
            (
                await db.execute(
                    select(OpeningItem).where(
                        OpeningItem.batch_id == batch.id,
                        OpeningItem.status == "open",
                    )
                )
            ).scalars().all()
        )

        ar_account = by_code.get(AR_CONTROL_CODE)
        ap_account = by_code.get(AP_CONTROL_CODE)

        # AR control is a debit balance; AP control is a credit balance.
        ar_control_balance = (
            balances.get(ar_account.id, 0) if ar_account is not None else 0
        )
        ap_control_balance = (
            -balances.get(ap_account.id, 0) if ap_account is not None else 0
        )

        ar_opening_net = sum(
            item.outstanding_minor for item in items if item.kind == "ar_invoice"
        ) - sum(
            item.outstanding_minor for item in items if item.kind == "ar_credit"
        )
        ap_opening_net = sum(
            item.outstanding_minor for item in items if item.kind == "ap_bill"
        ) - sum(
            item.outstanding_minor for item in items if item.kind == "ap_credit"
        )

        ar_parity = ar_control_balance - ar_opening_net
        ap_parity = ap_control_balance - ap_opening_net
        clearing_balance = balances.get(batch.clearing_account_id, 0)

        if statement_balances is None:
            bank_book_balance: Optional[int] = None
            bank_uncleared_net: Optional[int] = None
            bank_identity: Optional[int] = None
        else:
            book_total = 0
            uncleared_total = 0
            identity_total = 0
            for code, statement in statement_balances.items():
                account = by_code.get(code)
                if account is None:
                    book = 0
                    deposits = 0
                    withdrawals = 0
                else:
                    book = balances.get(account.id, 0)
                    deposits = sum(
                        item.outstanding_minor
                        for item in items
                        if item.kind == "bank_deposit"
                        and item.bank_account_id == account.id
                    )
                    withdrawals = sum(
                        item.outstanding_minor
                        for item in items
                        if item.kind == "bank_withdrawal"
                        and item.bank_account_id == account.id
                    )
                uncleared = deposits - withdrawals
                book_total += book
                uncleared_total += uncleared
                identity_total += book - (int(statement) + uncleared)

            bank_book_balance = book_total
            bank_uncleared_net = uncleared_total
            bank_identity = identity_total

        variance = (
            abs(ar_parity)
            + abs(ap_parity)
            + abs(clearing_balance)
            + (abs(bank_identity) if bank_identity is not None else 0)
        )

        return MigrationVerifyReport(
            batch_id=batch.id,
            entity_id=entity_id,
            as_of_date=as_of_date,
            target_tb=target_tb,
            ar_control_balance=ar_control_balance,
            ar_opening_net=ar_opening_net,
            ar_parity=ar_parity,
            ap_control_balance=ap_control_balance,
            ap_opening_net=ap_opening_net,
            ap_parity=ap_parity,
            clearing_balance=clearing_balance,
            bank_book_balance=bank_book_balance,
            bank_uncleared_net=bank_uncleared_net,
            bank_identity=bank_identity,
            variance=variance,
            ok=variance == 0,
        )


__all__ = ["MigrationVerifyService"]
