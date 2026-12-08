"""Business logic for Bank Rules Engine — BankRuleService."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import regex

from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.bank_rule import BankRule
from src.models.bank_account import BankAccount, BankTransaction
from src.validators.bank_rule import (
    MAX_REGEX_INPUT_LENGTH,
    MAX_REGEX_LENGTH,
    BankRuleCreate,
    BankRuleUpdate,
    BankRuleResponse,
    BankRuleApplyResponse,
    BankRuleLoadDefaultsResponse,
    is_unsafe_regex,
    regex_compile_bomb_reason,
    validate_condition_definition,
)
from src.validators.bank import BankTransactionResponse

logger = logging.getLogger(__name__)

#: ``regex`` exposes ``search(..., timeout=)``; the stdlib engine does not,
#: so a pathological pattern could run until the import was abandoned.  The
#: package is a declared dependency (M22), not an optional import: the bound
#: must exist in every deployment, not only where someone installed it.
REGEX_TIMEOUT_SECONDS = 0.05

#: ``apply_all_pending`` evaluates rules × transactions inside ONE request.
#: The per-match timeout bounds a single (rule, value) pair, so R×T pairs
#: still add up (R×T×50ms of synchronous CPU).  These caps bound the total
#: work: a bounded batch of rules and transactions, a total evaluation
#: budget, a cap on patterns that keep failing (timeouts, invalid, unsafe)
#: and a wall-clock deadline.  Reaching a cap stops the batch; the
#: transactions not reached keep status 'imported' and the next call
#: continues where this one stopped.
MAX_RULES_PER_APPLY = 500
MAX_TRANSACTIONS_PER_APPLY = 5_000
#: Generous enough for a normal book (the default set is ~50 rules against a
#: few thousand rows) while still a hard ceiling; the wall clock and the
#: failure cap are the tighter bounds when patterns misbehave.
MAX_RULE_EVALUATIONS = 1_000_000
MAX_MATCH_FAILURES = 100
MAX_APPLY_SECONDS = 10.0


class _MatchBudget:
    """The work budget for one ``apply_all_pending`` call (CWE-400, M22).

    ``spend`` is called once per (rule, transaction) evaluation.  It returns
    False when the evaluation budget, the failure cap or the wall-clock
    deadline is exhausted; the caller then stops and leaves the rest of the
    statement untouched.
    """

    __slots__ = (
        "evaluations",
        "failures",
        "deadline",
        "exhausted",
        "max_evaluations",
        "max_failures",
    )

    def __init__(self) -> None:
        self.max_evaluations = MAX_RULE_EVALUATIONS
        self.max_failures = MAX_MATCH_FAILURES
        self.evaluations = MAX_RULE_EVALUATIONS
        self.failures = 0
        self.deadline = time.monotonic() + MAX_APPLY_SECONDS
        self.exhausted = False

    def spend(self) -> bool:
        if self.exhausted:
            return False
        if (
            self.evaluations <= 0
            or self.failures >= self.max_failures
            or time.monotonic() >= self.deadline
        ):
            self.exhausted = True
            return False
        self.evaluations -= 1
        return True

    def refuse(self) -> None:
        """Record a pattern the matcher refused or that timed out."""
        self.failures += 1


#: Sentinel for "do not filter by company" on the write/list paths. NULL is a
#: real scope (the legacy/unattributed rule), so ``None`` cannot double as
#: "every company".
_ALL_ENTITIES = object()


def _entity_filter(entity_id: Any):
    """SQL predicate "rules of this company's book".

    ``None`` selects the legacy/unattributed rules only — never every
    company's.
    """
    if entity_id is None:
        return BankRule.entity_id.is_(None)
    return BankRule.entity_id == entity_id


def _regex_matches(
    pattern: str,
    text: Any,
    *,
    budget: Optional[_MatchBudget] = None,
) -> bool:
    """Evaluate one user-supplied regex without letting it stall the loop.

    M22 — the matcher runs inside ``apply_all_pending``'s nested loop.  A
    pattern is allowed ``REGEX_TIMEOUT_SECONDS`` against one value; a timeout
    is a NON-match, with a warning, never an exception that aborts the
    import.  The timeout bounds MATCHING only: a counted repeat is expanded
    while the pattern is COMPILED, inside the same call, so a compile bomb
    is refused here before the engine sees it (the write-time checks are the
    first line; this re-check covers rows written before them).  The timeout
    remains the bound for patterns no shape check can see, such as
    ``(a|aa)+$``.

    The row may predate the write-time length cap, so it is enforced here
    too: a pattern longer than :data:`MAX_REGEX_LENGTH` is refused before
    the engine touches it.  Every refusal and timeout is counted in
    ``budget`` (when supplied) so one apply call cannot pay the 50ms timeout
    for an unbounded number of broken patterns.
    """
    if len(pattern or "") > MAX_REGEX_LENGTH:
        logger.warning(
            "Bank rule regex refused at evaluation time (length %d > %d)",
            len(pattern),
            MAX_REGEX_LENGTH,
        )
        if budget is not None:
            budget.refuse()
        return False
    bomb_reason = regex_compile_bomb_reason(pattern)
    if bomb_reason is not None:
        logger.warning(
            "Bank rule regex refused at evaluation time (%s): %.80r",
            bomb_reason,
            pattern,
        )
        if budget is not None:
            budget.refuse()
        return False
    if is_unsafe_regex(pattern):
        logger.warning(
            "Bank rule regex refused at evaluation time (nested quantifier): %.80r",
            pattern,
        )
        if budget is not None:
            budget.refuse()
        return False
    haystack = str(text)[:MAX_REGEX_INPUT_LENGTH]
    try:
        return bool(
            regex.search(
                pattern,
                haystack,
                regex.IGNORECASE,
                timeout=REGEX_TIMEOUT_SECONDS,
            )
        )
    except TimeoutError:
        logger.warning(
            "Bank rule regex timed out after %ss; treated as a non-match: %.80r",
            REGEX_TIMEOUT_SECONDS,
            pattern,
        )
        if budget is not None:
            budget.refuse()
        return False
    except (regex.error, ValueError) as exc:
        logger.warning(
            "Bank rule regex is unusable (%s); treated as a non-match", exc
        )
        if budget is not None:
            budget.refuse()
        return False


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class BankRuleServiceError(Exception):
    """Base exception for bank rule service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class BankRuleNotFoundError(BankRuleServiceError):
    """Bank rule not found."""

    def __init__(self, identifier: str) -> None:
        super().__init__(f"Bank rule '{identifier}' not found", status_code=404)


# ---------------------------------------------------------------------------
# BankRuleService
# ---------------------------------------------------------------------------


class BankRuleService:
    """Stateless service for bank rule CRUD and auto-categorization."""

    # ------------------------------------------------------------------
    # Response mapping
    # ------------------------------------------------------------------

    @staticmethod
    def _rule_to_response(rule: BankRule) -> BankRuleResponse:
        """Map a BankRule ORM instance to a response schema."""
        return BankRuleResponse.model_validate(rule)

    @staticmethod
    def _transaction_to_response(tx: BankTransaction) -> BankTransactionResponse:
        """Map a BankTransaction ORM instance to a response schema."""
        data = {
            "id": tx.id,
            "bank_account_id": tx.bank_account_id,
            "bank_account_name": tx.bank_account.name if tx.bank_account else None,
            "date": tx.date,
            "description": tx.description,
            "amount": tx.amount,
            "reference": tx.reference,
            "type": tx.type,
            "fitid": tx.fitid,
            "import_hash": tx.import_hash,
            "status": tx.status,
            "matched_transaction_id": tx.matched_transaction_id,
            "contact_id": tx.contact_id,
            "category": tx.category,
            "created_at": tx.created_at,
        }
        return BankTransactionResponse(**data)

    # ------------------------------------------------------------------
    # Condition evaluation
    # ------------------------------------------------------------------

    @staticmethod
    def _evaluate_condition(
        rule: BankRule,
        transaction: BankTransaction,
        *,
        budget: Optional[_MatchBudget] = None,
    ) -> bool:
        """Check whether a transaction matches the rule's condition."""
        # Get the field value from the transaction
        if rule.condition_field == "description":
            field_value = transaction.description or ""
        elif rule.condition_field == "amount":
            field_value = transaction.amount
        elif rule.condition_field == "reference":
            field_value = transaction.reference or ""
        else:
            return False

        operator = rule.condition_operator
        cond_value = rule.condition_value

        if operator == "contains":
            return cond_value.lower() in str(field_value).lower()
        elif operator == "equals":
            if rule.condition_field == "amount":
                try:
                    return field_value == int(cond_value)
                except (ValueError, TypeError):
                    return False
            return str(field_value).strip().lower() == cond_value.strip().lower()
        elif operator == "starts_with":
            return str(field_value).lower().startswith(cond_value.lower())
        elif operator == "regex":
            return _regex_matches(cond_value, field_value, budget=budget)
        elif operator == "greater_than":
            try:
                if rule.condition_field == "amount":
                    return field_value > int(cond_value)
                return float(field_value) > float(cond_value)
            except (ValueError, TypeError):
                return False
        elif operator == "less_than":
            try:
                if rule.condition_field == "amount":
                    return field_value < int(cond_value)
                return float(field_value) < float(cond_value)
            except (ValueError, TypeError):
                return False

        return False

    # ------------------------------------------------------------------
    # Apply rules to a single transaction
    # ------------------------------------------------------------------

    @staticmethod
    async def _transaction_entity(
        db: AsyncSession,
        tx: BankTransaction,
    ) -> Optional[uuid.UUID]:
        """The company whose rules may categorize ``tx`` (Kolega BR-1).

        The account is loaded by id, never through the relationship: an
        async session cannot lazy-load ``tx.bank_account``.
        """
        account = await db.get(BankAccount, tx.bank_account_id)
        if account is None:
            return None
        return getattr(account, "entity_id", None)

    @staticmethod
    async def apply_rules(
        db: AsyncSession,
        bank_transaction_id: uuid.UUID,
    ) -> Optional[BankTransactionResponse]:
        """Apply matching rules to a single bank transaction.

        Loads all active rules ordered by priority, applies the first match
        (by priority), and updates the transaction status from 'imported' to
        'categorized'.

        Returns the updated transaction, or None if not found.
        """
        # Load the transaction
        stmt = select(BankTransaction).where(BankTransaction.id == bank_transaction_id)
        result = await db.execute(stmt)
        tx = result.scalar_one_or_none()

        if tx is None:
            raise BankRuleServiceError(
                f"Bank transaction '{bank_transaction_id}' not found", status_code=404
            )

        # Only apply rules to imported transactions
        if tx.status != "imported":
            return BankRuleService._transaction_to_response(tx)

        # Kolega BR-1: a rule belongs to one company's book. The transaction
        # is categorized by the rules of ITS bank account's company — a rule
        # written for company A must never categorize company B's statement.
        account_entity = await BankRuleService._transaction_entity(db, tx)

        # Load active rules ordered by priority (lowest first = highest
        # priority), bounded so a huge rule set cannot make one transaction
        # unbounded work.
        rules_stmt = (
            select(BankRule)
            .where(BankRule.is_active == True)  # noqa: E712
            .where(_entity_filter(account_entity))
            .order_by(BankRule.priority.asc())
            .limit(MAX_RULES_PER_APPLY)
        )
        rules_result = await db.execute(rules_stmt)
        rules = list(rules_result.scalars().all())

        # Find first matching rule, under the same work budget as a batch:
        # a broken pattern is paid for at most MAX_MATCH_FAILURES times.
        budget = _MatchBudget()
        matched = False
        for rule in rules:
            if not budget.spend():
                break
            if BankRuleService._evaluate_condition(rule, tx, budget=budget):
                # Apply the action
                if rule.action_type == "set_category":
                    tx.category = rule.action_value
                elif rule.action_type == "set_contact":
                    # We store the contact name in category for now;
                    # matching by contact UUID requires a lookup service
                    # which is outside the scope of this simple rules engine
                    tx.category = rule.action_value
                    # Note: contact_id would need a lookup by name
                elif rule.action_type == "set_account":
                    # Store account code suggestion in category
                    tx.category = rule.action_value

                matched = True
                break  # First match wins

        if matched:
            tx.status = "categorized"

        await db.commit()
        await db.refresh(tx)
        return BankRuleService._transaction_to_response(tx)

    # ------------------------------------------------------------------
    # Apply rules to all pending transactions for an account
    # ------------------------------------------------------------------

    @staticmethod
    async def apply_all_pending(
        db: AsyncSession,
        bank_account_id: uuid.UUID,
    ) -> BankRuleApplyResponse:
        """Apply rules to all uncategorized ('imported') transactions
        for a given bank account.

        Returns the count of transactions categorized.
        """
        # Kolega BR-1: the account names the company whose rules apply.
        account = await db.get(BankAccount, bank_account_id)
        account_entity = (
            getattr(account, "entity_id", None)
            if account is not None
            else None
        )

        # Load active rules ordered by priority.  The extra row is the
        # truncation probe: more than the cap is processed as one bounded
        # batch, never as the whole attacker-sized rule set.
        rules_stmt = (
            select(BankRule)
            .where(BankRule.is_active == True)  # noqa: E712
            .where(_entity_filter(account_entity))
            .order_by(BankRule.priority.asc())
            .limit(MAX_RULES_PER_APPLY + 1)
        )
        rules_result = await db.execute(rules_stmt)
        rules = list(rules_result.scalars().all())
        rules_truncated = len(rules) > MAX_RULES_PER_APPLY
        if rules_truncated:
            rules = rules[:MAX_RULES_PER_APPLY]

        if not rules:
            return BankRuleApplyResponse(categorized_count=0)

        # Load imported transactions for this account, bounded the same way.
        tx_stmt = (
            select(BankTransaction)
            .where(
                and_(
                    BankTransaction.bank_account_id == bank_account_id,
                    BankTransaction.status == "imported",
                )
            )
            .order_by(BankTransaction.date.asc())
            .limit(MAX_TRANSACTIONS_PER_APPLY + 1)
        )
        tx_result = await db.execute(tx_stmt)
        transactions = list(tx_result.scalars().all())
        transactions_truncated = len(transactions) > MAX_TRANSACTIONS_PER_APPLY
        if transactions_truncated:
            transactions = transactions[:MAX_TRANSACTIONS_PER_APPLY]

        # The nested loop runs in a worker thread: even bounded, it must not
        # block the event loop for up to MAX_APPLY_SECONDS.  The budget is
        # the hard bound (evaluations, failed patterns, wall clock).
        budget = _MatchBudget()
        categorized_count = await asyncio.to_thread(
            BankRuleService._apply_bounded,
            rules,
            transactions,
            budget,
        )

        if (
            rules_truncated
            or transactions_truncated
            or budget.exhausted
            or budget.failures
        ):
            logger.warning(
                "Bank rule apply bounded (bank_account=%s, rules=%d/%s, "
                "transactions=%d/%s, evaluations_left=%d, failures=%d, "
                "exhausted=%s); unprocessed transactions stay 'imported'",
                bank_account_id,
                len(rules),
                "capped" if rules_truncated else "all",
                len(transactions),
                "capped" if transactions_truncated else "all",
                budget.evaluations,
                budget.failures,
                budget.exhausted,
            )

        if categorized_count > 0:
            await db.commit()

        return BankRuleApplyResponse(categorized_count=categorized_count)

    @staticmethod
    def _apply_bounded(
        rules: list[BankRule],
        transactions: list[BankTransaction],
        budget: _MatchBudget,
    ) -> int:
        """Run the rule × transaction loop under ``budget`` (CWE-400).

        Synchronous on purpose: called through ``asyncio.to_thread``.  It
        mutates only the already-loaded ORM objects; the session's commit
        happens back on the event loop after this returns.
        """
        categorized_count = 0
        for tx in transactions:
            if budget.exhausted:
                break
            for rule in rules:
                if not budget.spend():
                    break
                if BankRuleService._evaluate_condition(
                    rule, tx, budget=budget
                ):
                    if rule.action_type in (
                        "set_category",
                        "set_contact",
                        "set_account",
                    ):
                        # set_contact stores the name in category until a
                        # UUID lookup exists (the simple engine's contract).
                        tx.category = rule.action_value

                    tx.status = "categorized"
                    categorized_count += 1
                    break  # First match wins
        return categorized_count

    # ------------------------------------------------------------------
    # Rule CRUD
    # ------------------------------------------------------------------

    @staticmethod
    async def create_rule(
        db: AsyncSession,
        data: BankRuleCreate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> BankRuleResponse:
        """Create a new bank rule for one company's book (Kolega BR-1).

        The schema already validates the condition; this re-check is the
        defence for callers that construct the model without validation
        (``model_construct``, internal scripts) — an unsafe regex must never
        reach the table where ``apply_all_pending`` will run it (M14).
        """
        try:
            validate_condition_definition(
                data.condition_field, data.condition_operator, data.condition_value
            )
        except ValueError as exc:
            raise BankRuleServiceError(str(exc), status_code=422) from exc
        rule = BankRule(
            entity_id=entity_id,
            name=data.name,
            condition_field=data.condition_field,
            condition_operator=data.condition_operator,
            condition_value=data.condition_value,
            action_type=data.action_type,
            action_value=data.action_value,
            priority=data.priority,
            is_active=data.is_active,
        )
        db.add(rule)
        await db.commit()
        await db.refresh(rule)
        return BankRuleService._rule_to_response(rule)

    @staticmethod
    async def list_rules(
        db: AsyncSession,
        include_inactive: bool = False,
        *,
        entity_id: Any = _ALL_ENTITIES,
    ) -> list[BankRuleResponse]:
        """List bank rules ordered by priority.

        ``entity_id`` scopes the listing to one company's rules (Kolega
        BR-1); the sentinel default keeps an unfiltered listing for callers
        that must see every rule (an operator view).
        """
        stmt = select(BankRule).order_by(BankRule.priority.asc(), BankRule.name.asc())
        if not include_inactive:
            stmt = stmt.where(BankRule.is_active == True)  # noqa: E712
        if entity_id is not _ALL_ENTITIES:
            stmt = stmt.where(_entity_filter(entity_id))
        result = await db.execute(stmt)
        rules = list(result.scalars().all())
        return [BankRuleService._rule_to_response(r) for r in rules]

    @staticmethod
    async def update_rule(
        db: AsyncSession,
        rule_id: uuid.UUID,
        data: BankRuleUpdate,
        *,
        entity_id: Any = _ALL_ENTITIES,
    ) -> BankRuleResponse:
        """Update an existing bank rule (partial update).

        ``entity_id`` scopes the write (Kolega BR-1): another company's rule
        answers 404 like a missing one.
        """
        stmt = select(BankRule).where(BankRule.id == rule_id)
        if entity_id is not _ALL_ENTITIES:
            stmt = stmt.where(_entity_filter(entity_id))
        result = await db.execute(stmt)
        rule = result.scalar_one_or_none()

        if rule is None:
            raise BankRuleNotFoundError(str(rule_id))

        # Apply partial updates
        update_data = data.model_dump(exclude_unset=True)

        # M14 — validate the CONDITION THE RULE WILL HAVE, not just the fields
        # in this payload.  Changing only the value can turn a literal into a
        # regex (or an invalid pattern) while the operator stays in the row.
        merged_field = update_data.get("condition_field", rule.condition_field)
        merged_operator = update_data.get("condition_operator", rule.condition_operator)
        merged_value = update_data.get("condition_value", rule.condition_value)
        if any(
            key in update_data
            for key in ("condition_field", "condition_operator", "condition_value")
        ):
            try:
                validate_condition_definition(
                    merged_field, merged_operator, merged_value
                )
            except ValueError as exc:
                raise BankRuleServiceError(str(exc), status_code=422) from exc

        for key, value in update_data.items():
            setattr(rule, key, value)

        await db.commit()
        await db.refresh(rule)
        return BankRuleService._rule_to_response(rule)

    @staticmethod
    async def delete_rule(
        db: AsyncSession,
        rule_id: uuid.UUID,
        *,
        entity_id: Any = _ALL_ENTITIES,
    ) -> None:
        """Delete a bank rule by ID (scoped to the caller's company)."""
        stmt = select(BankRule).where(BankRule.id == rule_id)
        if entity_id is not _ALL_ENTITIES:
            stmt = stmt.where(_entity_filter(entity_id))
        result = await db.execute(stmt)
        rule = result.scalar_one_or_none()

        if rule is None:
            raise BankRuleNotFoundError(str(rule_id))

        await db.delete(rule)
        await db.commit()

    # ------------------------------------------------------------------
    # Load default rules from JSON template
    # ------------------------------------------------------------------

    @staticmethod
    def _load_rules_json() -> list[dict]:
        """Load rules from the rules.json template file."""
        template_path = Path(__file__).parent.parent / "bank_templates" / "rules.json"
        if not template_path.exists():
            raise BankRuleServiceError(
                "Default rules template not found at bank_templates/rules.json",
                status_code=500,
            )
        with open(template_path, "r") as f:
            data = json.load(f)
        return data.get("rules", [])

    @staticmethod
    async def load_default_rules(
        db: AsyncSession,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> BankRuleLoadDefaultsResponse:
        """Load pre-built rules from rules.json into ONE company's book.

        Skips rules that already exist for that company (matched by name).
        """
        rules_data = BankRuleService._load_rules_json()

        # Get existing rule names for dedup, within the same company only:
        # two companies may both want a "TESCO" rule.
        existing_stmt = select(BankRule.name).where(_entity_filter(entity_id))
        existing_result = await db.execute(existing_stmt)
        existing_names: set[str] = set(existing_result.scalars().all())

        created_count = 0
        skipped_count = 0

        for rule_data in rules_data:
            if rule_data["name"] in existing_names:
                skipped_count += 1
                continue

            rule = BankRule(
                entity_id=entity_id,
                name=rule_data["name"],
                condition_field=rule_data["condition_field"],
                condition_operator=rule_data["condition_operator"],
                condition_value=rule_data["condition_value"],
                action_type=rule_data["action_type"],
                action_value=rule_data["action_value"],
                priority=rule_data.get("priority", 1000),
                is_active=rule_data.get("is_active", True),
            )
            db.add(rule)
            existing_names.add(rule_data["name"])
            created_count += 1

        if created_count > 0:
            await db.commit()

        return BankRuleLoadDefaultsResponse(
            created_count=created_count,
            skipped_count=skipped_count,
        )
