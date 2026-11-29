"""Contract F64-3 — transaction-level FX: one rate, exact translation.

A document may be in a currency other than the entity's. The ledger is the
entity's **base** currency: every posting is base minor units. A foreign
document keeps its own amounts and carries ONE caller-supplied rate (the
tax-point rate — the caller's fact, never a feed, never a default); the
journal is that translation.

``rate_e8`` is *base minor units per document minor unit*, scaled by 1e8:
GBP base, EUR document at £0.85/€ means one cent → 0.85p, so
``rate_e8 = 85_000_000``. ``None`` means "same currency" (rate 1).

Translation is ``round_half_up(doc × rate_e8 / 1e8)``. A journal has several
legs per side, so ``translate_entry`` allocates the translated total across
them with the largest-remainder rule: Σ base debits == Σ base credits to the
penny, never a rounding plug.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Iterable, Optional, Sequence

RATE_SCALE = 100_000_000  # 1e8
_MAX_RATE_E8 = 9_223_372_036_854_775_807  # signed BIGINT


class FxRateError(ValueError):
    """A supplied rate is not usable. ``code`` is the API's refusal name."""

    code = "fx_rate_invalid"

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


def parse_rate_e8(raw: object) -> Optional[int]:
    """Parse a decimal rate string (``"0.85"``) into scaled minor units.

    ``None``/absent is ``None``. Zero, negative, non-numeric, more than 8
    significant decimal places and values that cannot fit a BIGINT are
    refused by name — the rate is a fact the caller supplies, so a rate we
    cannot represent exactly is a refusal, not a rounding.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        raise FxRateError(
            "the exchange rate is empty; give the rate as a decimal such as 0.85"
        )
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        raise FxRateError(
            f"exchange rate {raw!r} is not a decimal number"
        ) from None
    if not value.is_finite():
        raise FxRateError(f"exchange rate {text!r} is not a finite number")
    if value <= 0:
        raise FxRateError(
            f"exchange rate {text!r} must be greater than zero"
        )
    # normalize() drops trailing zeros so "0.850000000" is 0.85, not a
    # nine-decimal rate; a genuinely finer rate stays refused.
    normalised = value.normalize()
    exponent = normalised.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -8:
        raise FxRateError(
            f"exchange rate {text!r} has more than 8 decimal places"
        )
    scaled = normalised * RATE_SCALE
    rate_e8 = int(scaled)
    if scaled != rate_e8:  # pragma: no cover — normalize guarantees this
        raise FxRateError(
            f"exchange rate {text!r} cannot be represented to 8 decimals"
        )
    if rate_e8 > _MAX_RATE_E8:
        raise FxRateError(f"exchange rate {text!r} is out of range")
    return rate_e8


def format_rate_e8(rate_e8: Optional[int]) -> str:
    """The decimal string for a stored rate (``85_000_000`` -> ``"0.85"``)."""
    if rate_e8 is None:
        return "1"
    whole, fraction = divmod(int(rate_e8), RATE_SCALE)
    if fraction == 0:
        return str(whole)
    return f"{whole}.{fraction:08d}".rstrip("0")


def translate(amount: int, rate_e8: Optional[int]) -> int:
    """One document amount in base minor units, round-half-up."""
    rate = RATE_SCALE if rate_e8 is None else rate_e8
    if rate == RATE_SCALE:
        return amount
    scaled = Decimal(amount) * Decimal(rate) / Decimal(RATE_SCALE)
    return int(scaled.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def allocate(
    amounts: Sequence[int],
    rate_e8: Optional[int],
    target: int,
) -> list[int]:
    """Translate several amounts so they sum EXACTLY to ``target``.

    Each amount is floored, then the residue between the floor sum and the
    target is handed out one unit at a time to the largest remainders (ties
    leftmost first). The caller supplies ``target`` — normally
    ``translate(sum(amounts), rate_e8)`` — which is what makes a two-sided
    journal balance to the penny.
    """
    amounts = list(amounts)
    if not amounts:
        if target != 0:
            raise ValueError("allocate() was given no amounts and a non-zero target")
        return []
    rate = RATE_SCALE if rate_e8 is None else rate_e8
    numerators = [amount * rate for amount in amounts]
    floors = [numerator // RATE_SCALE for numerator in numerators]
    residue = target - sum(floors)
    if residue < 0 or residue > len(amounts):
        # Only reachable when the caller's target is inconsistent with the
        # amounts; refusing beats posting an unbalanced journal.
        raise ValueError(
            "allocate(): the target is inconsistent with the amounts "
            f"(residue {residue} over {len(amounts)} legs)"
        )
    if residue:
        remainders = [numerator % RATE_SCALE for numerator in numerators]
        order = sorted(
            range(len(amounts)), key=lambda i: (-remainders[i], i)
        )
        for position in range(residue):
            floors[order[position]] += 1
    return floors


def translate_entry(
    debits: Iterable[int],
    credits: Iterable[int],
    rate_e8: Optional[int],
) -> tuple[list[int], list[int]]:
    """Translate both sides of a balanced document entry into base.

    Both sides target the SAME translated total (the document balances), so
    the base entry balances exactly. Raises ``ValueError`` when the document
    itself does not balance — a caller bug, not a rate problem.
    """
    debits = list(debits)
    credits = list(credits)
    doc_debits = sum(debits)
    doc_credits = sum(credits)
    if doc_debits != doc_credits:
        raise ValueError(
            "the document entry does not balance: "
            f"debits {doc_debits} != credits {doc_credits}"
        )
    total = translate(doc_debits, rate_e8)
    return (
        allocate(debits, rate_e8, total),
        allocate(credits, rate_e8, total),
    )
