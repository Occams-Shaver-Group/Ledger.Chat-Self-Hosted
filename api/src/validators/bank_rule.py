"""Pydantic schemas for Bank Rules Engine request/response validation."""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

VALID_CONDITION_FIELDS = ("description", "amount", "reference")
VALID_CONDITION_OPERATORS = ("contains", "equals", "starts_with", "regex", "greater_than", "less_than")
VALID_ACTION_TYPES = ("set_category", "set_contact", "set_account")

#: A condition value is a literal or a regex, never a document (M14).
MAX_CONDITION_VALUE_LENGTH = 512
#: Regexes are compiled against every imported transaction; a long pattern is
#: not more useful, it is more expensive.  Short is the whole point.
MAX_REGEX_LENGTH = 200
#: The input a regex is allowed to scan.  Transaction descriptions are short;
#: the cap bounds the worst case even when a pattern slips past the nesting
#: check below (M22).
MAX_REGEX_INPUT_LENGTH = 4096

#: A quantified group whose body is itself quantified — ``(a+)+``, ``(a*)*``,
#: ``(a+){2,}`` — is the textbook catastrophic-backtracking shape.  It has no
#: legitimate use in a bank-transaction matcher, so it is refused at write
#: time and re-checked at evaluation time for rows written before this check.
_NESTED_QUANTIFIER_RE = re.compile(
    r"\((?:[^()\\]|\\.)*[*+](?:[^()\\]|\\.)*\)\s*(?:[*+]|\{\d+,\d*\})"
)

#: ``regex`` expands a counted repeat when it COMPILES the pattern, before any
#: match — and therefore before ``search(..., timeout=)`` can apply.  A single
#: count above this is a compile bomb: ``(a{9999999}){9999999}`` stalls for
#: tens of seconds inside ``regex._compile`` (M22).
MAX_REGEX_REPEAT = 10_000
#: Nesting multiplies the expansion: ``(a{10000}){1000}`` asks the compiler
#: for ten million copies (~3s at HEAD).  The PRODUCT is the bound that
#: matters, not the outer count alone.
MAX_REGEX_REPEAT_PRODUCT = 100_000

_REPEAT_QUANTIFIER_RE = re.compile(r"\{(\d+)(?:,(\d*))?\}")


def _repeat_at(
    pattern: str, index: int
) -> Optional[tuple[int, bool, int]]:
    """Parse a ``{m}``/``{m,}``/``{m,n}`` quantifier at ``index``.

    Returns ``(count, unbounded, end)`` where ``count`` is the largest bounded
    repetition (the lower bound for ``{m,}``) and ``end`` is the index just
    after ``}``.  Anything that is not a well-formed quantifier — an escaped
    or literal brace — is not treated as one.
    """
    match = _REPEAT_QUANTIFIER_RE.match(pattern, index)
    if match is None:
        return None
    lower = int(match.group(1))
    upper_text = match.group(2)
    if upper_text is None:
        return lower, False, match.end()
    if upper_text == "":
        return lower, True, match.end()
    return max(lower, int(upper_text)), False, match.end()


def regex_compile_bomb_reason(pattern: str) -> Optional[str]:
    """Why ``pattern`` would make COMPILATION expensive, or None.

    The engine does not keep a counted repeat symbolic: ``a{9999999}`` and
    the nested ``(a{10000}){1000}`` are expanded while the pattern is
    compiled.  A match timeout cannot bound that phase, so this check runs
    before any engine touches the pattern — at write time and again before
    ``_regex_matches`` compiles a row written before this guard (M22).

    Two refusals:

    * a single repeat count above :data:`MAX_REGEX_REPEAT`;
    * a counted group whose inner and outer counts multiply above
      :data:`MAX_REGEX_REPEAT_PRODUCT`.

    The scan is a small left-to-right parser: it tracks brace quantifiers and
    one frame per nesting level, skips escapes and character classes, and
    never compiles anything.
    """
    if not pattern:
        return None

    # Each frame holds the largest effective repeat seen inside that group.
    stack: list[int] = [1]
    last_atom = 1
    just_opened = False  # ``?`` right after ``(`` is a group modifier
    index = 0
    length = len(pattern)

    while index < length:
        char = pattern[index]

        if char == "\\":
            # An escape is one atom: ``\{`` is a literal brace, not a repeat.
            index += 2
            last_atom = 1
            just_opened = False
            continue

        if char == "[":
            # A character class is one atom; braces inside it are literals.
            index += 1
            while index < length:
                if pattern[index] == "\\":
                    index += 2
                    continue
                if pattern[index] == "]":
                    index += 1
                    break
                index += 1
            last_atom = 1
            just_opened = False
            continue

        if char == "(":
            stack.append(1)
            last_atom = 1
            just_opened = True
            index += 1
            continue

        if char == ")":
            inner = stack.pop() if len(stack) > 1 else 1
            last_atom = inner
            if stack:
                stack[-1] = max(stack[-1], inner)
            just_opened = False
            index += 1
            continue

        if char == "?" and just_opened:
            just_opened = False
            index += 1
            continue

        if char == "{":
            parsed = _repeat_at(pattern, index)
            if parsed is not None:
                count, _unbounded, index = parsed
                if count > MAX_REGEX_REPEAT:
                    return (
                        f"regex repeat count {count} exceeds "
                        f"{MAX_REGEX_REPEAT}; the engine expands it at "
                        "compile time"
                    )
                effective = last_atom * count
                if effective > MAX_REGEX_REPEAT_PRODUCT:
                    return (
                        f"regex nests counted repeats whose product "
                        f"{effective} exceeds {MAX_REGEX_REPEAT_PRODUCT}"
                    )
                stack[-1] = max(stack[-1], effective)
                last_atom = effective
                just_opened = False
                continue
            # A literal brace is an ordinary atom.
            index += 1
            last_atom = 1
            just_opened = False
            continue

        if char in "*+":
            # Unbounded reps are compiled symbolically; the match timeout
            # bounds them and is_unsafe_regex names the ``(a+)+`` shape.
            last_atom = max(last_atom, 1)
            just_opened = False
            index += 1
            continue

        if char == "?":
            # Optional: the atom is not repeated more than once.
            just_opened = False
            index += 1
            continue

        if char == "|":
            last_atom = 1
            just_opened = False
            index += 1
            continue

        index += 1
        last_atom = 1
        just_opened = False

    return None


def is_regex_compile_bomb(pattern: str) -> bool:
    """True when compiling ``pattern`` would itself be expensive (M22)."""
    return regex_compile_bomb_reason(pattern) is not None


def is_unsafe_regex(pattern: str) -> bool:
    """True when ``pattern`` is the nested-quantifier ReDoS shape."""
    return bool(_NESTED_QUANTIFIER_RE.search(pattern or ""))


def validate_condition_definition(
    condition_field: str, condition_operator: str, condition_value: str
) -> None:
    """Refuse an unusable condition before it is persisted (M14).

    Raises :class:`ValueError` with a caller-readable reason.  Pydantic calls
    this for both schemas; the service calls it again so a rule constructed
    without validation cannot reach the database.
    """
    if condition_field not in VALID_CONDITION_FIELDS:
        raise ValueError(
            f"condition_field {condition_field!r} is not one of "
            f"{', '.join(VALID_CONDITION_FIELDS)}"
        )
    if condition_operator not in VALID_CONDITION_OPERATORS:
        raise ValueError(
            f"condition_operator {condition_operator!r} is not one of "
            f"{', '.join(VALID_CONDITION_OPERATORS)}"
        )
    if not isinstance(condition_value, str) or not condition_value:
        raise ValueError("condition_value must be a non-empty string")
    if len(condition_value) > MAX_CONDITION_VALUE_LENGTH:
        raise ValueError(
            f"condition_value is {len(condition_value)} characters; the "
            f"limit is {MAX_CONDITION_VALUE_LENGTH}"
        )
    if condition_operator != "regex":
        return
    if len(condition_value) > MAX_REGEX_LENGTH:
        raise ValueError(
            f"regex is {len(condition_value)} characters; the limit is "
            f"{MAX_REGEX_LENGTH}"
        )
    # M22 — before re.compile/any engine: a counted repeat is expanded when
    # the pattern is compiled, so the match timeout cannot bound this phase.
    bomb_reason = regex_compile_bomb_reason(condition_value)
    if bomb_reason is not None:
        raise ValueError(bomb_reason)
    try:
        re.compile(condition_value)
    except re.error as exc:
        raise ValueError(f"invalid regex: {exc}") from exc
    if is_unsafe_regex(condition_value):
        raise ValueError(
            "regex contains a nested quantifier (for example '(a+)+'), which "
            "can backtrack exponentially and stall the importer"
        )


def _check_regex_value(value: str) -> str:
    try:
        validate_condition_definition("description", "regex", value)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    return value


class BankRuleCreate(BaseModel):
    """Schema for creating a new bank rule."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Human-readable rule name",
        examples=["TESCO → Groceries"],
    )
    condition_field: str = Field(
        ...,
        description="Field to test: description, amount, reference",
    )
    condition_operator: str = Field(
        ...,
        description="Operator: contains, equals, starts_with, regex, greater_than, less_than",
    )
    condition_value: str = Field(
        ...,
        min_length=1,
        max_length=MAX_CONDITION_VALUE_LENGTH,
        description="Value to compare against",
    )
    action_type: str = Field(
        ...,
        description="Action: set_category, set_contact, set_account",
    )
    action_value: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Target value (category name, contact name, or account code)",
    )
    priority: int = Field(
        default=1000,
        ge=0,
        description="Lower = higher priority",
    )
    is_active: bool = Field(
        default=True,
        description="Whether this rule is currently active",
    )

    @field_validator("condition_field")
    @classmethod
    def _known_field(cls, value: str) -> str:
        if value not in VALID_CONDITION_FIELDS:
            raise ValueError(
                f"condition_field must be one of {', '.join(VALID_CONDITION_FIELDS)}"
            )
        return value

    @field_validator("condition_operator")
    @classmethod
    def _known_operator(cls, value: str) -> str:
        if value not in VALID_CONDITION_OPERATORS:
            raise ValueError(
                f"condition_operator must be one of "
                f"{', '.join(VALID_CONDITION_OPERATORS)}"
            )
        return value

    @field_validator("action_type")
    @classmethod
    def _known_action(cls, value: str) -> str:
        if value not in VALID_ACTION_TYPES:
            raise ValueError(
                f"action_type must be one of {', '.join(VALID_ACTION_TYPES)}"
            )
        return value

    @model_validator(mode="after")
    def _condition_is_usable(self) -> "BankRuleCreate":
        validate_condition_definition(
            self.condition_field, self.condition_operator, self.condition_value
        )
        return self


class BankRuleUpdate(BaseModel):
    """Schema for updating an existing bank rule (all fields optional)."""

    name: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Human-readable rule name",
    )
    condition_field: Optional[str] = Field(
        default=None,
        description="Field to test: description, amount, reference",
    )
    condition_operator: Optional[str] = Field(
        default=None,
        description="Operator: contains, equals, starts_with, regex, greater_than, less_than",
    )
    condition_value: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=MAX_CONDITION_VALUE_LENGTH,
        description="Value to compare against",
    )
    action_type: Optional[str] = Field(
        default=None,
        description="Action: set_category, set_contact, set_account",
    )
    action_value: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Target value (category name, contact name, or account code)",
    )
    priority: Optional[int] = Field(
        default=None,
        ge=0,
        description="Lower = higher priority",
    )
    is_active: Optional[bool] = Field(
        default=None,
        description="Whether this rule is currently active",
    )

    @field_validator("condition_field")
    @classmethod
    def _known_field(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in VALID_CONDITION_FIELDS:
            raise ValueError(
                f"condition_field must be one of {', '.join(VALID_CONDITION_FIELDS)}"
            )
        return value

    @field_validator("condition_operator")
    @classmethod
    def _known_operator(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in VALID_CONDITION_OPERATORS:
            raise ValueError(
                f"condition_operator must be one of "
                f"{', '.join(VALID_CONDITION_OPERATORS)}"
            )
        return value

    @field_validator("action_type")
    @classmethod
    def _known_action(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in VALID_ACTION_TYPES:
            raise ValueError(
                f"action_type must be one of {', '.join(VALID_ACTION_TYPES)}"
            )
        return value

    @model_validator(mode="after")
    def _regex_is_safe(self) -> "BankRuleUpdate":
        # The stored operator may be regex while this update carries only a
        # value (or vice versa); the service re-validates the merged rule.
        # What this can check is a value that is itself regex-shaped.
        if self.condition_value is not None and (
            self.condition_operator == "regex"
            or is_unsafe_regex(self.condition_value)
            or is_regex_compile_bomb(self.condition_value)
        ):
            _check_regex_value(self.condition_value)
        return self


class BankRuleResponse(BaseModel):
    """Schema for bank rule responses."""

    id: uuid.UUID
    name: str
    condition_field: str
    condition_operator: str
    condition_value: str
    action_type: str
    action_value: str
    priority: int
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class BankRuleApplyResponse(BaseModel):
    """Result of applying rules to pending transactions."""

    categorized_count: int = Field(
        default=0,
        description="Number of transactions categorized",
    )


class BankRuleLoadDefaultsResponse(BaseModel):
    """Result of loading default rules from JSON template."""

    created_count: int = Field(
        default=0,
        description="Number of rules created from defaults",
    )
    skipped_count: int = Field(
        default=0,
        description="Number of rules skipped (already exist)",
    )
