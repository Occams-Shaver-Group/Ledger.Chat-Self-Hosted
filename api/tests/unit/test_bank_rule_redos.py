"""M14/M22 — bank-rule conditions are validated and regexes cannot stall.

M14: the schemas used to accept any operator and any string.  M22: the same
string was then run with ``re.search`` for every rule against every imported
transaction, synchronously.  These tests refuse the write and bound the read.
"""

from __future__ import annotations

import time
import uuid
from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from src.models.bank_account import BankAccount, BankTransaction
from src.models.bank_rule import BankRule
from src.services.bank_rule_service import (
    BankRuleService,
    BankRuleServiceError,
    _regex_matches,
)
from src.validators.bank_rule import (
    MAX_CONDITION_VALUE_LENGTH,
    MAX_REGEX_REPEAT,
    MAX_REGEX_REPEAT_PRODUCT,
    BankRuleCreate,
    BankRuleUpdate,
    is_regex_compile_bomb,
    is_unsafe_regex,
    validate_condition_definition,
)

CATASTROPHIC = "(a+)+$"
#: Passes the write-time nested-quantifier check — the alternation is not a
#: quantified group — but still backtracks exponentially. Only an engine-level
#: timeout can bound it (M22).
TIMEOUT_SHAPED = "(a|aa)+$"
#: COMPILE bombs (M22): ``regex`` expands a counted repeat while compiling,
#: before ``search(..., timeout=)`` applies. The first is a nesting product,
#: the second (and its inner count) is above MAX_REGEX_REPEAT. Both fit in the
#: 200-character pattern limit, so the length cap is no defence.
COMPILE_BOMB_PRODUCT = "(a{10000}){1000}"
COMPILE_BOMB_COUNT = "(a{9999999}){9999999}"


def _create(**overrides) -> dict:
    base = dict(
        name="Rule",
        condition_field="description",
        condition_operator="regex",
        condition_value="TESCO|SAINSBURY",
        action_type="set_category",
        action_value="Groceries",
    )
    base.update(overrides)
    return base


def _rule(**overrides) -> BankRule:
    now = datetime(2026, 6, 27, 12, 0, 0)
    base = dict(
        id=uuid.uuid4(),
        name="Rule",
        condition_field="description",
        condition_operator="regex",
        condition_value="TESCO|SAINSBURY",
        action_type="set_category",
        action_value="Groceries",
        priority=100,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    base.update(overrides)
    return BankRule(**base)


def _transaction(description: str = "TESCO STORE") -> BankTransaction:
    return BankTransaction(
        id=uuid.uuid4(),
        bank_account_id=uuid.uuid4(),
        date=date(2026, 6, 1),
        description=description,
        amount=-5000,
        status="imported",
    )


# ---------------------------------------------------------------------------
# Write-time validation (M14)
# ---------------------------------------------------------------------------


def test_an_unknown_operator_is_refused() -> None:
    with pytest.raises(ValidationError, match="condition_operator"):
        BankRuleCreate(**_create(condition_operator="matches_everything"))


def test_an_unknown_condition_field_is_refused() -> None:
    with pytest.raises(ValidationError, match="condition_field"):
        BankRuleCreate(**_create(condition_field="memo"))


def test_a_catastrophic_regex_is_refused_at_create() -> None:
    with pytest.raises(ValidationError, match="nested quantifier"):
        BankRuleCreate(**_create(condition_value=CATASTROPHIC))


def test_a_catastrophic_regex_is_refused_at_update() -> None:
    with pytest.raises(ValidationError, match="nested quantifier"):
        BankRuleUpdate(condition_value=CATASTROPHIC)


def test_an_invalid_regex_is_refused_at_create() -> None:
    with pytest.raises(ValidationError, match="invalid regex"):
        BankRuleCreate(**_create(condition_value="TESCO("))


def test_an_over_long_condition_value_is_refused() -> None:
    with pytest.raises(ValidationError):
        BankRuleCreate(**_create(condition_value="x" * (MAX_CONDITION_VALUE_LENGTH + 1)))


def test_a_plain_literal_is_still_accepted() -> None:
    rule = BankRuleCreate(**_create(condition_operator="contains", condition_value="TESCO"))
    assert rule.condition_value == "TESCO"


def test_the_nesting_check_names_the_shape() -> None:
    assert is_unsafe_regex(CATASTROPHIC)
    assert is_unsafe_regex("(a*)*b")
    assert not is_unsafe_regex("(TESCO|SAINSBURY)+")
    assert not is_unsafe_regex("INV-[0-9]+")


# ---------------------------------------------------------------------------
# Evaluation cannot be made to stall (M22)
# ---------------------------------------------------------------------------


def test_a_catastrophic_pattern_is_a_non_match_without_backtracking() -> None:
    """At HEAD this pattern is evaluated with ``re.search`` and backtracks
    exponentially; the guard must return immediately."""
    started = time.monotonic()

    assert _regex_matches(CATASTROPHIC, "a" * 26 + "!") is False

    assert time.monotonic() - started < 0.25


def test_a_catastrophic_rule_loaded_from_the_database_is_a_non_match() -> None:
    rule = _rule(condition_value=CATASTROPHIC)

    started = time.monotonic()
    matched = BankRuleService._evaluate_condition(rule, _transaction("a" * 26 + "!"))

    assert matched is False
    assert time.monotonic() - started < 0.25


def test_an_alternation_pattern_is_bounded_by_the_engine_timeout() -> None:
    """``(a|aa)+$`` passes the write-time shape check and must still not stall.

    At HEAD this is ``re.search`` on an exponential pattern: the call does not
    finish. The matcher must return a non-match inside the timeout budget.
    """
    # The write-time check accepts it — the bound has to be the timeout.
    BankRuleCreate(**_create(condition_value=TIMEOUT_SHAPED))

    started = time.monotonic()

    assert _regex_matches(TIMEOUT_SHAPED, "a" * 64 + "!") is False

    assert time.monotonic() - started < 0.5


def test_a_timed_out_pattern_is_a_warning_not_an_exception(caplog) -> None:
    import logging

    with caplog.at_level(logging.WARNING):
        assert _regex_matches(TIMEOUT_SHAPED, "a" * 64 + "!") is False

    assert any("timed out" in record.message for record in caplog.records)


def test_the_timeout_capable_engine_is_a_declared_dependency() -> None:
    """The bound must exist in every deployment, not only where it is installed."""
    import regex

    assert regex.search("TESCO", "TESCO STORE", regex.IGNORECASE, timeout=0.05)


def test_the_input_is_bounded_before_the_engine_sees_it() -> None:
    started = time.monotonic()

    assert _regex_matches("(TESCO|SAINSBURY)+", "TESCO " * 100_000) is True

    assert time.monotonic() - started < 0.5


def test_the_service_revalidates_a_rule_built_without_validation() -> None:
    data = BankRuleCreate.model_construct(
        name="Rule",
        condition_field="description",
        condition_operator="regex",
        condition_value=CATASTROPHIC,
        action_type="set_category",
        action_value="Groceries",
        priority=1000,
        is_active=True,
    )

    with pytest.raises(BankRuleServiceError) as raised:
        import asyncio

        asyncio.run(BankRuleService.create_rule(AsyncMock(), data))

    assert "nested quantifier" in raised.value.message


async def test_the_update_validates_the_merged_condition() -> None:
    """Changing only the value must be checked against the stored operator.

    ``"("`` is a harmless literal but an invalid regex; the schema cannot know
    the stored operator, so the service must validate the merged rule.
    """
    rule = _rule()
    db = AsyncMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=lambda: rule)

    with pytest.raises(BankRuleServiceError, match="invalid regex"):
        await BankRuleService.update_rule(db, rule.id, BankRuleUpdate(condition_value="("))


def test_validate_condition_definition_rejects_an_unknown_operator_directly() -> None:
    with pytest.raises(ValueError, match="condition_operator"):
        validate_condition_definition("description", "fuzzy", "x")


# ---------------------------------------------------------------------------
# Compile bombs are refused before anything compiles (M22)
#
# ``regex`` expands a counted repeat during COMPILATION.  The timeout passed
# to ``search`` therefore cannot bound ``(a{10000}){1000}`` (~3s) or
# ``(a{9999999}){9999999}`` (>30s): the stall happens before matching starts.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pattern", [COMPILE_BOMB_PRODUCT, COMPILE_BOMB_COUNT])
def test_a_compile_bomb_is_refused_quickly_at_create(pattern: str) -> None:
    started = time.monotonic()

    with pytest.raises(ValidationError, match="repeat"):
        BankRuleCreate(**_create(condition_value=pattern))

    assert time.monotonic() - started < 1.0


@pytest.mark.parametrize("pattern", [COMPILE_BOMB_PRODUCT, COMPILE_BOMB_COUNT])
def test_a_compile_bomb_is_refused_at_update(pattern: str) -> None:
    """An update can carry only the value; the stored operator may be regex."""
    with pytest.raises(ValidationError, match="repeat"):
        BankRuleUpdate(condition_value=pattern)


@pytest.mark.parametrize("pattern", [COMPILE_BOMB_PRODUCT, COMPILE_BOMB_COUNT])
def test_a_compile_bomb_is_never_compiled_at_match_time(
    pattern: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard runs BEFORE ``regex.search``, which compiles the pattern.

    ``regex.search`` is replaced with a tripwire: at HEAD it is called and
    the test fails at once (instead of hanging for seconds), and after the
    fix it is never reached.
    """
    import src.services.bank_rule_service as module

    def _tripwire(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("regex.search compiled a compile bomb")

    monkeypatch.setattr(module.regex, "search", _tripwire)

    started = time.monotonic()

    assert _regex_matches(pattern, "a" * 64) is False

    assert time.monotonic() - started < 0.5


def test_the_compile_bomb_limits_are_the_documented_ones() -> None:
    assert MAX_REGEX_REPEAT == 10_000
    assert MAX_REGEX_REPEAT_PRODUCT == 100_000


def test_a_bomb_rule_loaded_from_the_database_is_a_non_match() -> None:
    """A row written before the guard existed must not compile at match time."""
    rule = _rule(condition_value=COMPILE_BOMB_PRODUCT)

    started = time.monotonic()

    assert BankRuleService._evaluate_condition(rule, _transaction("a" * 64)) is False

    assert time.monotonic() - started < 0.5


def test_the_product_limit_is_a_product_not_a_single_count() -> None:
    """``(a{50}){2000}`` is exactly 100_000 and stays usable."""
    assert is_regex_compile_bomb("(a{50}){2000}") is False
    assert is_regex_compile_bomb("(a{50}){2001}") is True
    # ``a{10000}`` alone is allowed; ``a{10001}`` is refused.
    assert is_regex_compile_bomb("a{10000}") is False
    assert is_regex_compile_bomb("a{10001}") is True


def test_braces_that_are_literals_are_not_counts() -> None:
    assert is_regex_compile_bomb(r"INV\{9999999\}") is False
    assert is_regex_compile_bomb("[{9999999}]") is False


def test_the_alternation_pattern_is_still_only_bounded_by_the_timeout() -> None:
    """The compile guard must not claim to handle a match-time pattern."""
    assert is_regex_compile_bomb(TIMEOUT_SHAPED) is False

    started = time.monotonic()

    assert _regex_matches(TIMEOUT_SHAPED, "a" * 64 + "!") is False

    assert time.monotonic() - started < 0.5

