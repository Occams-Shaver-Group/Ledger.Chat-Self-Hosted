"""F3 — a declared hub makes the Formance mirror narrate the entry truthfully.

The defect this locks: ``build_formance_postings`` paired debit and credit
legs greedily in posting order, so the five-leg marketplace payout mirrored as
``4000 -> 1000 833.33``, ``2210 -> 1000 87.67``, ``2210 -> 5000 29.00``,
``2210 -> 4900 50.00``. Every balance was right and the story was false: the
VAT account "paid" the fees and the refunds, because revenue + VAT against
settlement + fees + refunds always exhausts one credit across two debits.

An entry may now declare the account the money actually moved through. The
mirror emits one posting per non-hub leg against it, so a payout says what
happened: the gross arrives in the settlement account, the fees and refunds
leave it, and its net is the bank line.

What is pinned here:

* the hub encoder emits ONE posting per non-hub leg (money into the hub
  first, then out of it), in each leg's own asset and precision;
* a hub that is not one of the entry's accounts is refused by name;
* a no-hub call is BYTE-IDENTICAL to a frozen copy of the old greedy
  algorithm, over every existing constructor (payout excluded) plus a
  multi-asset conversion;
* the payout's four sends are exactly the settlement story, no posting has
  2210 as the source of 5000/4900, and every account's net across the
  postings is its posted balance to the penny;
* ``create_transaction`` stores the hub on the row and the mirror sends it;
  a row without one sends the greedy postings;
* parity expects the hub-shaped postings and passes;
* reversing a hub entry CARRIES the hub onto the reversing row, so the
  swapped legs mirror as the exact inverse flows instead of falling back
  to greedy pairing and letting VAT "pay" the fees again.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import String

from src.constructors import CONSTRUCTORS, construct
from src.constructors.facts import parse_facts
from src.models.account import Account
from src.models.transaction import Posting, Transaction
from src.services.transaction_service import (
    TransactionService,
    build_formance_postings,
)
from src.validators.transaction import PostingCreate, TransactionCreate
from tests.unit.test_constructors import (
    WORKED_CASES,
    WORKED_EXTRA_CODES,
    _template_codes,
)
from tests.unit.test_ledger_parity import (
    FakeSession,
    balances_response,
    client_mock,
    f_tx,
    list_response,
    run_verify,
)

PAYOUT_CODES = {
    "1000": "Asset (Bank)",
    "1210": "Asset (CurrentAsset)",
    "4000": "Revenue (Revenue)",
    "4900": "Revenue (Revenue)",
    "5000": "Expense (Expense)",
    "2210": "Liability (CurrentLiability)",
}


# ---------------------------------------------------------------------------
# A frozen copy of the PRE-F3 greedy algorithm
# ---------------------------------------------------------------------------
#
# Copied here verbatim from transaction_service.build_formance_postings as it
# stood before the hub (HEAD 5cf4d5a), helpers included, so the no-hub
# regression compares the shipping function against an INDEPENDENT
# implementation rather than against itself. This copy must never change: it
# is the old behaviour that every existing caller and every already-mirrored
# row depends on.

_FROZEN_ASSET_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}/[0-9]$")


def _frozen_minor_to_major(amount: int, precision: int) -> str:
    return format(Decimal(amount).scaleb(-precision), "f")


def _frozen_asset_precision(asset: str) -> int:
    if not _FROZEN_ASSET_RE.fullmatch(asset):
        raise ValueError(f"asset {asset!r} is not '<CODE>/<precision>'")
    return int(asset.rsplit("/", 1)[1])


def _frozen_posting_asset(posting, currency: str) -> str:
    asset = getattr(posting, "asset", None)
    return asset or f"{currency}/2"


def _frozen_greedy_postings(
    postings: list,
    currency: str = "GBP",
    codes: dict | None = None,
) -> list[dict[str, str]]:
    """The old greedy pairing, frozen: pair chunks within each asset."""
    code_map = codes or {}

    def code_of(posting) -> str:
        return code_map.get(posting.account_id) or str(posting.account_id)

    debits: dict[str, int] = {}
    credits: dict[str, int] = {}
    for posting in postings:
        asset = _frozen_posting_asset(posting, currency)
        debits.setdefault(asset, 0)
        credits.setdefault(asset, 0)
        debits[asset] += posting.debit_amount
        credits[asset] += posting.credit_amount

    for asset, debit in debits.items():
        credit = credits.get(asset, 0)
        if debit != credit:
            raise ValueError(f"Unbalanced postings for asset {asset}")

    legs: dict[str, tuple[list[tuple[str, int]], list[tuple[str, int]]]] = {
        asset: ([], []) for asset in debits
    }
    for posting in postings:
        debit_legs, credit_legs = legs[_frozen_posting_asset(posting, currency)]
        if posting.debit_amount:
            debit_legs.append((code_of(posting), posting.debit_amount))
        if posting.credit_amount:
            credit_legs.append((code_of(posting), posting.credit_amount))

    formance_postings: list[dict[str, str]] = []
    for asset, (debit_legs, credit_legs) in legs.items():
        precision = _frozen_asset_precision(asset)
        i, j = 0, 0
        remaining_dr = remaining_cr = 0
        while i < len(debit_legs) and j < len(credit_legs):
            if remaining_dr == 0:
                remaining_dr = debit_legs[i][1]
            if remaining_cr == 0:
                remaining_cr = credit_legs[j][1]
            chunk = min(remaining_dr, remaining_cr)
            if chunk > 0:
                formance_postings.append({
                    "source": credit_legs[j][0],
                    "destination": debit_legs[i][0],
                    "amount": _frozen_minor_to_major(chunk, precision),
                    "asset": asset,
                })
            remaining_dr -= chunk
            remaining_cr -= chunk
            if remaining_dr == 0:
                i += 1
            if remaining_cr == 0:
                j += 1

    return formance_postings


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _payout_facts(**overrides: object):
    base: dict[str, object] = {
        "platform": "shopify",
        "payout_date": date(2026, 12, 1),
        "gross_pence": 100_000,
        "fees_pence": 2_900,
        "refunds_pence": 5_000,
        "vat_pence": 16_667,
        "bank_account_code": "1000",
        "revenue_account_code": "4000",
        "fees_account_code": "5000",
        "refunds_account_code": "4900",
    }
    base.update(overrides)
    return parse_facts("payout", base)


def _payout_entry():
    return construct("payout", _payout_facts(), PAYOUT_CODES)


def _payout_postings(entry):
    """PostingCreate rows for the payout's legs, plus their id -> code map."""
    ids = {
        leg.account: uuid.uuid5(uuid.NAMESPACE_URL, f"payout:{leg.account}")
        for leg in entry.legs
    }
    postings = [
        PostingCreate(
            account_id=ids[leg.account],
            asset=leg.asset,
            debit_amount=leg.debit_amount,
            credit_amount=leg.credit_amount,
            description=leg.description,
        )
        for leg in entry.legs
    ]
    codes = {account_id: code for code, account_id in ids.items()}
    return postings, codes


def _accounts_for(codes: dict) -> list[Account]:
    return [
        Account(
            id=account_id,
            code=code,
            name=f"Account {code}",
            category="Asset",
            type="Bank",
            is_active=True,
        )
        for account_id, code in codes.items()
    ]


def _posted_balance(legs) -> dict[str, int]:
    """Each account's posted (debit - credit) in minor units."""
    balances: dict[str, int] = {}
    for leg in legs:
        balances[leg.account] = (
            balances.get(leg.account, 0) + leg.debit_amount - leg.credit_amount
        )
    return balances


def _mirror_balance(postings, precision: int = 2) -> dict[str, int]:
    """Each account's net across the Formance postings, in minor units."""
    balances: dict[str, int] = {}
    for posting in postings:
        amount = int(Decimal(posting["amount"]).scaleb(precision))
        balances[posting["destination"]] = (
            balances.get(posting["destination"], 0) + amount
        )
        balances[posting["source"]] = (
            balances.get(posting["source"], 0) - amount
        )
    return balances


def _simple_postings(entry) -> tuple[list, dict]:
    """Duck-typed legs (the catalogue harness's shape) with their codes."""
    ids = {
        leg.account: uuid.uuid5(uuid.NAMESPACE_URL, f"entry:{leg.account}")
        for leg in entry.legs
    }
    postings = [
        SimpleNamespace(
            account_id=ids[leg.account],
            debit_amount=leg.debit_amount,
            credit_amount=leg.credit_amount,
            asset=leg.asset,
        )
        for leg in entry.legs
    ]
    return postings, {account_id: code for code, account_id in ids.items()}


# ---------------------------------------------------------------------------
# 1. The encoder: one posting per non-hub leg, against the hub
# ---------------------------------------------------------------------------


def test_hub_emits_one_posting_per_non_hub_leg_in_settlement_order() -> None:
    """The five-leg payout becomes exactly four sends, money in then out."""
    entry = _payout_entry()
    postings, codes = _payout_postings(entry)

    result = build_formance_postings(
        postings, codes=codes, hub_code="1000"
    )

    assert result == [
        {"source": "4000", "destination": "1000", "amount": "833.33", "asset": "GBP/2"},
        {"source": "2210", "destination": "1000", "amount": "166.67", "asset": "GBP/2"},
        {"source": "1000", "destination": "5000", "amount": "29.00", "asset": "GBP/2"},
        {"source": "1000", "destination": "4900", "amount": "50.00", "asset": "GBP/2"},
    ]


def test_the_hub_leg_itself_emits_nothing() -> None:
    """The hub is the counterparty of every other leg, never a flow of its own."""
    entry = _payout_entry()
    postings, codes = _payout_postings(entry)

    result = build_formance_postings(postings, codes=codes, hub_code="1000")

    assert all(
        p["source"] != p["destination"] for p in result
    ), "a posting from an account to itself would be a no-op"
    assert len(result) == len(entry.legs) - 1


def test_a_hub_that_is_not_one_of_the_accounts_is_refused_by_name() -> None:
    """A typo must not silently fall back to greedy pairing."""
    entry = _payout_entry()
    postings, codes = _payout_postings(entry)

    with pytest.raises(ValueError, match="9999"):
        build_formance_postings(postings, codes=codes, hub_code="9999")


def test_each_hub_posting_keeps_its_legs_own_asset_and_precision() -> None:
    """A JPY/0 leg is 100 yen, not 100.00 of anything (P5)."""
    debit_id = uuid.uuid4()
    credit_id = uuid.uuid4()
    postings = [
        SimpleNamespace(
            account_id=debit_id,
            debit_amount=1_000,
            credit_amount=0,
            asset="JPY/0",
        ),
        SimpleNamespace(
            account_id=credit_id,
            debit_amount=0,
            credit_amount=1_000,
            asset="JPY/0",
        ),
    ]
    codes = {debit_id: "1000", credit_id: "4000"}

    result = build_formance_postings(postings, codes=codes, hub_code="1000")

    assert result == [
        {"source": "4000", "destination": "1000", "amount": "1000", "asset": "JPY/0"}
    ]


def test_a_hub_that_both_receives_and_pays_nets_to_its_own_balance() -> None:
    """A hub with a leg on each side still nets to debit - credit."""
    hub_id, other_id = uuid.uuid4(), uuid.uuid4()
    postings = [
        SimpleNamespace(account_id=hub_id, debit_amount=10_000, credit_amount=0, asset=None),
        SimpleNamespace(account_id=hub_id, debit_amount=0, credit_amount=3_000, asset=None),
        SimpleNamespace(account_id=other_id, debit_amount=0, credit_amount=7_000, asset=None),
    ]
    codes = {hub_id: "1000", other_id: "4000"}

    result = build_formance_postings(postings, codes=codes, hub_code="1000")

    assert result == [
        {"source": "4000", "destination": "1000", "amount": "70.00", "asset": "GBP/2"}
    ]


def test_the_hub_path_still_refuses_an_unbalanced_entry() -> None:
    """The per-asset balance check is shared, not bypassed by a hub."""
    a, b = uuid.uuid4(), uuid.uuid4()
    postings = [
        SimpleNamespace(account_id=a, debit_amount=100, credit_amount=0, asset=None),
        SimpleNamespace(account_id=b, debit_amount=0, credit_amount=99, asset=None),
    ]
    with pytest.raises(ValueError, match="Unbalanced"):
        build_formance_postings(
            postings, codes={a: "1000", b: "4000"}, hub_code="1000"
        )


# ---------------------------------------------------------------------------
# 5. The payout's story becomes true, and no balance moved
# ---------------------------------------------------------------------------


def test_no_posting_makes_vat_pay_the_fees_or_the_refunds() -> None:
    """The measured live defect: 2210 was the source of 5000 and 4900."""
    entry = _payout_entry()
    postings, codes = _payout_postings(entry)

    result = build_formance_postings(postings, codes=codes, hub_code="1000")

    assert not any(
        p["source"] == "2210" and p["destination"] in ("5000", "4900")
        for p in result
    )
    sends = {(p["source"], p["destination"], p["amount"]) for p in result}
    assert sends == {
        ("4000", "1000", "833.33"),
        ("2210", "1000", "166.67"),
        ("1000", "5000", "29.00"),
        ("1000", "4900", "50.00"),
    }


def test_every_accounts_net_across_the_hub_postings_is_its_posted_balance() -> None:
    """One flow per leg changes no balance, to the penny."""
    entry = _payout_entry()
    postings, codes = _payout_postings(entry)

    result = build_formance_postings(postings, codes=codes, hub_code="1000")

    assert _mirror_balance(result) == _posted_balance(entry.legs)
    assert _mirror_balance(result) == {
        "1000": 92_100,
        "2210": -16_667,
        "4000": -83_333,
        "5000": 2_900,
        "4900": 5_000,
    }
    # The settlement received the gross and paid the deductions, netting 921.
    received = sum(
        int(Decimal(p["amount"]).scaleb(2)) for p in result if p["destination"] == "1000"
    )
    paid = sum(
        int(Decimal(p["amount"]).scaleb(2)) for p in result if p["source"] == "1000"
    )
    assert received == 100_000
    assert paid == 2_900 + 5_000
    assert received - paid == 92_100


# ---------------------------------------------------------------------------
# 6. No-hub regression: byte-identical to the frozen greedy algorithm
# ---------------------------------------------------------------------------


def _worked_entry(skill_id: str, case_index: int):
    case = WORKED_CASES[skill_id][case_index]
    codes = _template_codes(**WORKED_EXTRA_CODES.get(skill_id, {}))
    facts = parse_facts(skill_id, case["facts"])
    # CONSTRUCTORS, not construct(): the worked cases drive the journal/
    # stage/reversal variants the dispatcher does not forward.
    return CONSTRUCTORS[skill_id](facts, codes, **case["kwargs"])


_WORKED_PARAMS = [
    (skill_id, index)
    for skill_id, cases in WORKED_CASES.items()
    for index in range(len(cases))
]


@pytest.mark.parametrize("skill_id,case_index", _WORKED_PARAMS)
def test_no_hub_is_byte_identical_to_the_frozen_greedy_algorithm(
    skill_id: str, case_index: int
) -> None:
    """Every existing constructor keeps its exact old mirror (payout excluded).

    Payout is absent from ``WORKED_CASES`` on purpose: it now declares a hub,
    so its constructor output is the hub shape. This test is about the
    entries that DID NOT change.
    """
    assert skill_id != "payout"
    entry = _worked_entry(skill_id, case_index)
    assert entry.hub_account_code is None
    postings, codes = _simple_postings(entry)

    for currency in ("GBP", "USD"):
        assert build_formance_postings(
            postings, currency=currency, codes=codes
        ) == _frozen_greedy_postings(postings, currency, codes)
        assert build_formance_postings(
            postings, currency=currency, codes=codes, hub_code=None
        ) == _frozen_greedy_postings(postings, currency, codes)


def test_no_hub_is_identical_for_a_multi_asset_conversion() -> None:
    """Greedy pairing per asset — the conversion's two sends stay unchanged."""
    facts = parse_facts("fx-conversion", {
        "from_account_code": "1000",
        "from_clearing_code": "1210",
        "to_account_code": "1010",
        "to_clearing_code": "1211",
        "from_asset": "GBP/2",
        "to_asset": "USD/2",
        "from_amount": 80_000,
        "to_amount": 100_000,
        "reference": "FX-2026-001",
    })
    codes = _template_codes(**{"1211": "Asset (CurrentAsset)"})
    entry = construct("fx-conversion", facts, codes)
    assert entry.hub_account_code is None
    postings, codes_by_id = _simple_postings(entry)

    assert build_formance_postings(
        postings, codes=codes_by_id
    ) == _frozen_greedy_postings(postings, "GBP", codes_by_id)
    assert len(build_formance_postings(postings, codes=codes_by_id)) == 2


def test_no_hub_is_identical_for_the_payouts_own_legs() -> None:
    """Hub or no hub is the CALLER's choice — the old pairing is still there."""
    entry = _payout_entry()
    postings, codes = _payout_postings(entry)

    assert build_formance_postings(
        postings, codes=codes
    ) == _frozen_greedy_postings(postings, "GBP", codes)


# ---------------------------------------------------------------------------
# 2 + 7. Persistence and the row/mirror marriage
# ---------------------------------------------------------------------------


def test_the_transaction_column_is_a_nullable_ten_char_code() -> None:
    column = Transaction.__table__.c.mirror_hub_account_code
    assert column.nullable is True
    assert isinstance(column.type, String)
    assert column.type.length == 10


def test_transaction_create_accepts_the_hub() -> None:
    """The API's schema carries the declaration; omitting it means greedy."""
    bank_id, revenue_id = uuid.uuid4(), uuid.uuid4()
    balanced = [
        PostingCreate(account_id=bank_id, debit_amount=100_000, credit_amount=0),
        PostingCreate(account_id=revenue_id, debit_amount=0, credit_amount=100_000),
    ]
    created = TransactionCreate(
        description="Shopify payout",
        currency="GBP",
        effective_date=date(2026, 12, 1),
        idempotency_key=uuid.uuid4(),
        postings=balanced,
        mirror_hub_account_code="1000",
    )
    assert created.mirror_hub_account_code == "1000"
    assert TransactionCreate(
        description="Shopify payout",
        currency="GBP",
        effective_date=date(2026, 12, 1),
        idempotency_key=uuid.uuid4(),
        postings=balanced,
    ).mirror_hub_account_code is None


async def _create_via_service(*, hub: str | None):
    """Run ``create_transaction`` over a mocked session; return (tx, added)."""
    entry = _payout_entry()
    postings, codes = _payout_postings(entry)
    accounts = _accounts_for(codes)

    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()

    idempotency = MagicMock()
    idempotency.scalar_one_or_none.return_value = None
    accounts_result = MagicMock()
    accounts_result.scalars.return_value.all.return_value = accounts
    db.execute = AsyncMock(side_effect=[idempotency, accounts_result])

    added: list = []
    db.add.side_effect = added.append

    async def refresh(obj, attribute_names=None) -> None:
        obj.postings = [o for o in added if isinstance(o, Posting)]

    db.refresh = AsyncMock(side_effect=refresh)

    tx = await TransactionService.create_transaction(
        db,
        TransactionCreate(
            description="Shopify payout",
            currency="GBP",
            effective_date=date(2026, 12, 1),
            idempotency_key=uuid.uuid4(),
            postings=postings,
            mirror_hub_account_code=hub,
        ),
        entity_id=None,
    )
    return entry, tx, codes, accounts, added


async def test_create_transaction_stores_the_hub_and_the_mirror_sends_it(
    monkeypatch,
) -> None:
    """Criterion 7: what the client is asked to send is the row's hub shape."""
    entry, tx, _codes, accounts, added = await _create_via_service(hub="1000")

    row = next(o for o in added if isinstance(o, Transaction))
    assert row.mirror_hub_account_code == "1000"
    assert tx.mirror_hub_account_code == "1000"

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_accounts_result(accounts))
    mock_create = AsyncMock(return_value={"txid": 7})
    monkeypatch.setenv("FORNANCE_LEDGER_URL", "http://formance:3068")
    with patch(
        "src.services.transaction_service.formance_client.create_transaction",
        mock_create,
    ):
        result = await TransactionService._post_to_formance(db, tx)

    assert result == {"txid": 7}
    sent = mock_create.call_args.kwargs["postings"]
    assert sent == entry.formance_postings
    assert sent == [
        {"source": "4000", "destination": "1000", "amount": "833.33", "asset": "GBP/2"},
        {"source": "2210", "destination": "1000", "amount": "166.67", "asset": "GBP/2"},
        {"source": "1000", "destination": "5000", "amount": "29.00", "asset": "GBP/2"},
        {"source": "1000", "destination": "4900", "amount": "50.00", "asset": "GBP/2"},
    ]


async def test_a_transaction_with_no_hub_sends_the_greedy_postings(
    monkeypatch,
) -> None:
    _entry, tx, codes, accounts, added = await _create_via_service(hub=None)

    row = next(o for o in added if isinstance(o, Transaction))
    assert row.mirror_hub_account_code is None

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_accounts_result(accounts))
    mock_create = AsyncMock(return_value={"txid": 8})
    monkeypatch.setenv("FORNANCE_LEDGER_URL", "http://formance:3068")
    with patch(
        "src.services.transaction_service.formance_client.create_transaction",
        mock_create,
    ):
        await TransactionService._post_to_formance(db, tx)

    sent = mock_create.call_args.kwargs["postings"]
    assert sent == _frozen_greedy_postings(tx.postings, "GBP", codes)
    # And it is the OLD measured story, kept honest for a row with no hub.
    assert {"source": "2210", "destination": "5000", "amount": "29.00", "asset": "GBP/2"} in sent


def _accounts_result(accounts: list[Account]) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = accounts
    return result


# ---------------------------------------------------------------------------
# 8. Parity still passes for a payout carrying a hub
# ---------------------------------------------------------------------------


async def test_parity_passes_for_a_payout_carrying_a_hub() -> None:
    """Expected == actual postings, and the per-(account, asset) balances agree."""
    entry = _payout_entry()
    _postings, codes = _payout_postings(entry)
    accounts = _accounts_for(codes)
    by_code = {a.code: a for a in accounts}

    tx = Transaction(
        id=uuid.uuid4(),
        reference="JE-2026-0100",
        status="posted",
        currency="GBP",
        total_amount=92_100,
        mirror_hub_account_code="1000",
    )
    tx.postings = [
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx.id,
            account_id=by_code[leg.account].id,
            asset=leg.asset,
            debit_amount=leg.debit_amount,
            credit_amount=leg.credit_amount,
        )
        for leg in entry.legs
    ]

    db = FakeSession(transactions=[tx], accounts=accounts)
    mirrors = list_response(
        f_tx(1, "JE-2026-0100", str(tx.id), entry.formance_postings)
    )
    balances = balances_response(
        ("1000", 92_100),
        ("2210", -16_667),
        ("4000", -83_333),
        ("5000", 2_900),
        ("4900", 5_000),
    )

    report = await run_verify(db, client_mock(mirrors, balances))

    assert report.ok is True, report.summary
    assert report.leg_mismatches == []
    assert report.balance_mismatches == []
    assert report.missing_in_formance == []
    assert report.orphans_in_formance == []


# ---------------------------------------------------------------------------
# 9. A reversal of a hub entry carries the hub (F3 follow-up)
# ---------------------------------------------------------------------------


async def _reverse_payout(*, hub: str | None = "1000"):
    """Reverse a posted payout through the service.

    Returns ``(original, reversing, row, accounts, sent)`` where ``row`` is
    the Transaction handed to ``db.add`` and ``sent`` the Formance postings
    the mirror actually sent.
    """
    entry = _payout_entry()
    _postings, codes = _payout_postings(entry)
    accounts = _accounts_for(codes)
    by_code = {a.code: a for a in accounts}

    original = Transaction(
        id=uuid.uuid4(),
        reference="JE-2026-0100",
        description="Shopify payout",
        currency="GBP",
        status="posted",
        effective_date=date(2026, 12, 1),
        total_amount=92_100,
        mirror_hub_account_code=hub,
    )
    original.postings = [
        Posting(
            id=uuid.uuid4(),
            transaction_id=original.id,
            account_id=by_code[leg.account].id,
            asset=leg.asset,
            debit_amount=leg.debit_amount,
            credit_amount=leg.credit_amount,
            description=leg.description,
        )
        for leg in entry.legs
    ]

    db = AsyncMock()
    db.add = MagicMock()
    added: list = []
    db.add.side_effect = added.append
    db.flush = AsyncMock()
    db.commit = AsyncMock()

    loaded = MagicMock()
    loaded.scalar_one_or_none.return_value = original
    je = MagicMock()
    je.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(
        side_effect=[loaded, je, _accounts_result(accounts)]
    )

    async def refresh(obj, attribute_names=None):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if attribute_names and "postings" in attribute_names:
            obj.postings = [p for p in added if isinstance(p, Posting)]
            for p in obj.postings:
                p.transaction_id = obj.id

    db.refresh = AsyncMock(side_effect=refresh)

    mock_create = AsyncMock(return_value={"txid": 9})
    with patch(
        "src.services.transaction_service.formance_client.create_transaction",
        mock_create,
    ):
        reversing = await TransactionService.reverse_transaction(
            db, original.id
        )

    row = next(o for o in added if isinstance(o, Transaction))
    sent = mock_create.call_args.kwargs["postings"]
    return original, reversing, row, accounts, sent


def _posted_by_code(postings, accounts) -> dict[str, int]:
    """Each account's posted (debit - credit) in minor units, by COA code."""
    code_by_id = {a.id: a.code for a in accounts}
    balances: dict[str, int] = {}
    for posting in postings:
        code = code_by_id[posting.account_id]
        balances[code] = (
            balances.get(code, 0)
            + posting.debit_amount
            - posting.credit_amount
        )
    return balances


async def test_a_reversed_payout_keeps_the_hub_and_mirrors_the_inverse(
    monkeypatch,
) -> None:
    """The reversal is the same story backwards, not a greedy rewrite.

    Measured defect: ``reverse_transaction`` built the reversing row without
    the original's hub, so reversing a payout re-mirrored it greedily and
    had the VAT account "pay" the fees and refunds again, silently — parity
    passed because it expected greedy for a hub-less row.
    """
    monkeypatch.setenv("FORNANCE_LEDGER_URL", "http://formance:3068")
    original, reversing, row, accounts, sent = await _reverse_payout()

    # The hub travels with the reversing row (the original had "1000").
    assert original.mirror_hub_account_code == "1000"
    assert row.mirror_hub_account_code == "1000"
    assert reversing.mirror_hub_account_code == "1000"

    # Exactly the inverse hub-shaped sends: every non-hub leg against the
    # settlement, in the hub encoder's order (credits in, then debits out).
    assert sent == [
        {"source": "5000", "destination": "1000", "amount": "29.00", "asset": "GBP/2"},
        {"source": "4900", "destination": "1000", "amount": "50.00", "asset": "GBP/2"},
        {"source": "1000", "destination": "4000", "amount": "833.33", "asset": "GBP/2"},
        {"source": "1000", "destination": "2210", "amount": "166.67", "asset": "GBP/2"},
    ]
    # Fees and refunds flow TO the settlement; VAT is nobody's payer here.
    assert not any(
        p["source"] in ("5000", "4900") and p["destination"] == "2210"
        for p in sent
    )

    # No balance moved: each account's mirror net is its posted reversed
    # balance — the original's balances, negated to the penny.
    assert _mirror_balance(sent) == _posted_by_code(reversing.postings, accounts)
    assert _posted_by_code(reversing.postings, accounts) == {
        "1000": -92_100,
        "5000": -2_900,
        "4900": -5_000,
        "4000": 83_333,
        "2210": 16_667,
    }

    # Parity, run against the reversal's own mirror and balances, passes.
    db = FakeSession(transactions=[reversing], accounts=accounts)
    mirrors = list_response(
        f_tx(2, reversing.reference, str(reversing.id), sent)
    )
    balances = balances_response(
        ("1000", -92_100),
        ("2210", 16_667),
        ("4000", 83_333),
        ("5000", -2_900),
        ("4900", -5_000),
    )
    report = await run_verify(db, client_mock(mirrors, balances))

    assert report.ok is True, report.summary
    assert report.leg_mismatches == []
    assert report.balance_mismatches == []
    assert report.missing_in_formance == []


async def test_a_reversal_of_a_hub_less_entry_stays_null_and_greedy(
    monkeypatch,
) -> None:
    """NULL stays NULL: no hub is invented on a pre-F3 row's reversal."""
    monkeypatch.setenv("FORNANCE_LEDGER_URL", "http://formance:3068")
    _original, reversing, row, accounts, sent = await _reverse_payout(hub=None)

    assert row.mirror_hub_account_code is None
    assert reversing.mirror_hub_account_code is None
    codes = {a.id: a.code for a in accounts}
    assert sent == _frozen_greedy_postings(reversing.postings, "GBP", codes)
