"""F63-5 D — report emails print money in the report's currency.

``_build_report`` puts the entity currency in the payload; ``render_text``
and ``render_html`` read it. No currency = GBP, exactly as before, and the
GBP bracket convention is untouched. A non-GBP currency prints its own sign
and symbol (``-$5.00``), never ``$-5.00`` and never a stray pound.
"""

from __future__ import annotations

from src.scheduler.render import render_html, render_text

PL_USD = {
    "report_type": "profit_and_loss",
    "currency": "USD",
    "report": {
        "start_date": "2026-10-01",
        "end_date": "2026-10-31",
        "revenue": {
            "accounts": [
                {"account_code": "4000", "account_name": "Sales", "amount": 790_000}
            ],
            "subtotal": 790_000,
        },
        "net_profit": 790_000,
    },
}

PL_NO_CURRENCY = {
    "report_type": "profit_and_loss",
    "report": {
        "start_date": "2026-10-01",
        "end_date": "2026-10-31",
        "revenue": {
            "accounts": [
                {"account_code": "4000", "account_name": "Sales", "amount": 790_000}
            ],
            "subtotal": 790_000,
        },
        "net_profit": 790_000,
    },
}


def _pl(currency: str, amount: int) -> dict:
    return {
        "report_type": "profit_and_loss",
        "currency": currency,
        "report": {
            "start_date": "2026-10-01",
            "end_date": "2026-10-31",
            "revenue": {
                "accounts": [
                    {"account_code": "4000", "account_name": "Sales", "amount": amount}
                ],
                "subtotal": amount,
            },
            "net_profit": amount,
        },
    }


def test_a_usd_payload_prints_dollars() -> None:
    text = render_text(PL_USD)
    html = render_html(PL_USD)

    assert "$7,900.00" in text
    assert "\u00a3" not in text
    assert "$7,900.00" in html
    assert "\u00a3" not in html  # including the column header


def test_a_payload_without_currency_is_still_pounds() -> None:
    text = render_text(PL_NO_CURRENCY)
    html = render_html(PL_NO_CURRENCY)

    # The legacy statement is unchanged: the headline carries the symbol,
    # the cells stay bare numbers.
    assert "\u00a3" in html
    assert "7,900.00" in html
    assert "$" not in html
    assert "7,900.00" in text
    assert "\u00a3" not in text


def test_a_negative_usd_amount_prints_sign_then_symbol() -> None:
    text = render_text(_pl("USD", -500))
    html = render_html(_pl("USD", -500))

    assert "-$5.00" in text
    assert "$-5.00" not in text
    assert "\u00a3" not in text
    assert "-$5.00" in html
    assert "$-5.00" not in html


def test_gbp_negatives_keep_the_bracket_convention() -> None:
    text = render_text(_pl("GBP", -12_345))

    assert "(123.45)" in text
    assert "-123.45" not in text


def test_an_eur_payload_uses_the_euro() -> None:
    text = render_text(_pl("EUR", -500))

    assert "-\u20ac5.00" in text
    assert "\u00a3" not in text


# ---------------------------------------------------------------------------
# D — the scheduler payload carries the entity currency
# ---------------------------------------------------------------------------


async def test_build_report_puts_the_entity_currency_in_the_payload(
    monkeypatch,
) -> None:
    import uuid
    from datetime import date
    from types import SimpleNamespace

    from src.scheduler.service import SchedulerService
    from src.services.report_service import ReportService
    from src.validators.report import ReportRunRequest

    async def _fake_run(db, request):
        return SimpleNamespace(model_dump=lambda: {"report_type": "profit_and_loss", "report": {}})

    monkeypatch.setattr(ReportService, "run", _fake_run)

    class _Db:
        def __init__(self, entity, active=()):
            self._entity = entity
            self._active = list(active)

        async def get(self, model, key):
            return self._entity

        async def execute(self, stmt):
            rows = self._active

            class _R:
                def scalars(self):
                    return self

                def all(self):
                    return rows

            return _R()

    request = ReportRunRequest(
        template_name="profit_and_loss",
        start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 31),
        entity_id=uuid.uuid4(),
    )
    payload, _ = await SchedulerService._build_report(
        _Db(SimpleNamespace(currency="USD")), request
    )
    assert payload["currency"] == "USD"

    payload, _ = await SchedulerService._build_report(_Db(None), request)
    assert payload["currency"] == "GBP"

    unscoped = request.model_copy(update={"entity_id": None})
    payload, _ = await SchedulerService._build_report(_Db(None), unscoped)
    assert payload["currency"] == "GBP"
