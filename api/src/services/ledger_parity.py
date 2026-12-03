"""Ledger parity verifier — proves Formance mirrors Postgres faithfully (Contract F2).

Compares the set of posted/reversed Postgres transactions (and the paired
Formance postings ``build_formance_postings`` produces for them) against the
Formance ledger, plus per-account balances against ``get_balances``.  Every
discrepancy is reported precisely with expected vs actual values.  Formance
being unreachable yields a report with ``ok=False`` and a non-empty ``error``
field — it never raises.

Contract F13 hardening (the 7 F2 verifier gaps):

1. Malformed balance values are ``parse_errors`` (never silent zeros) and a
   mirror address absent from ``get_balances`` is a
   ``missing_balance_addresses`` finding, not an assumed 0.
2. The balance universe is every COA account with any in-scope posting
   (posted+reversed), regardless of ``is_active``, plus every COA account
   Formance holds a nonzero balance for.
3./4. Formance rows are grouped by ``metadata.transaction_id``; more than one
   row claiming an id yields a ``duplicate_rows`` entry (both txids listed)
   and EVERY candidate row is diffed — each mismatch gets its own entry.
5. A Formance balance address not resolvable to a COA code is a
   ``foreign_addresses`` entry carrying its per-asset balances in
   ``assets``: ``{"kind": "foreign_address", "address", "assets":
   {asset: minor}}``.  ``value`` is present ONLY when the address holds a
   single asset (an address holding GBP and USD has no single figure, so a
   cross-asset sum is never reported).
6. Strict parsing rejects balance strings with more than 2 decimal places as
   ``parse_errors`` instead of truncating (1.005 no longer reads as 100).
7. Balances are parsed per asset AT THAT ASSET'S OWN PRECISION and expected
   balances are keyed by ``(account_id, asset)``: a JPY/0 balance of
   ``"100"`` is 100 yen, not 10000, and a BTC/8 ``"0.00000001"`` is one
   satoshi, not a parse error. The assets the transaction's postings
   actually use (each leg's own asset, else ``<base or currency>/2``,
   default ``GBP/2``) are compared, and any OTHER asset holding a nonzero
   value is a ``foreign_assets`` entry.

Strict mode is opt-in inside :func:`verify_parity`: the default behavior of
:func:`_parse_balances` / :func:`_decimal_to_pence` is unchanged (F9's report
engine and every other tolerant caller keep working).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, Overflow
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.account import Account
from src.models.transaction import Transaction
from src.services.formance_client import formance_client
from src.services.transaction_service import (
    _asset_precision,
    build_formance_postings,
    posting_asset,
)

IN_SCOPE_STATUSES = ("posted", "reversed")
PAGE_SIZE = 500
MAX_PAGES = 1000

# F1's mirror asset for a transaction is "<currency>/2" (see
# build_formance_postings in transaction_service).  Parity expects, per
# address, the balance held in exactly those assets; any other nonzero
# asset is a foreign_assets finding.  GBP/2 is the default when a
# transaction carries no currency.
DEFAULT_EXPECTED_ASSET = "GBP/2"


@dataclass
class ParityReport:
    """Outcome of a single parity verification pass.

    Entry shapes:
      missing_in_formance:  {"kind": "missing_mirror", "transaction_id", "reference",
                             "expected": <pg transaction id str>, "actual": None}
      orphans_in_formance:  {"kind": "orphan", "transaction_id": <claimed metadata id or None>,
                             "reference", "formance_txid", "expected": None,
                             "actual": {"txid", "reference"}}
      leg_mismatches:       {"kind": "postings" | "reference", "transaction_id", "reference",
                             "expected": <postings list or reference str>,
                             "actual": <postings list or reference str>,
                             "formance_txid": <row txid, duplicate groups only>}
      balance_mismatches:   {"kind": "balance", "account_id", "account_code",
                             "expected": <minor units>, "actual": <minor units>,
                             "asset": <asset, multi-asset accounts only>}
      parse_errors:         {"kind": "parse_error", "address", "asset", "raw", "error"}
      duplicate_rows:       {"kind": "duplicate", "transaction_id", "reference",
                             "txids": [<every claiming Formance txid>],
                             "indices": [<position of each row in the group>]}
      foreign_addresses:    {"kind": "foreign_address", "address",
                             "assets": {asset: minor},  # nonzero assets only
                             "value": <present ONLY for a single-asset address>}
      foreign_assets:       {"kind": "foreign_asset", "address", "asset", "value"}
      missing_balance_addresses: {"kind": "missing_balance", "address"}
    """

    ok: bool
    missing_in_formance: list[dict[str, Any]] = field(default_factory=list)
    orphans_in_formance: list[dict[str, Any]] = field(default_factory=list)
    leg_mismatches: list[dict[str, Any]] = field(default_factory=list)
    balance_mismatches: list[dict[str, Any]] = field(default_factory=list)
    parse_errors: list[dict[str, Any]] = field(default_factory=list)
    duplicate_rows: list[dict[str, Any]] = field(default_factory=list)
    foreign_addresses: list[dict[str, Any]] = field(default_factory=list)
    foreign_assets: list[dict[str, Any]] = field(default_factory=list)
    missing_balance_addresses: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# Amount / posting normalisation (exact Decimal arithmetic, never float)
# ---------------------------------------------------------------------------


def _decimal_to_minor(raw: Any, precision: int) -> int:
    """Exact major-unit string -> integer MINOR units of ``precision``.

    ``("100", 0)`` -> 100 yen, ``("0.00000001", 8)`` -> 1 satoshi,
    ``("1.00", 2)`` -> 100 pence.  A value with more decimals than the asset
    can express (or a non-finite one) is refused with ``InvalidOperation``:
    it is not representable, so it is never silently rounded or truncated.
    """
    value = Decimal(str(raw))
    if not value.is_finite() or value.as_tuple().exponent < -precision:
        raise InvalidOperation(
            f"amount {str(raw)!r} has more than {precision} decimal places; "
            f"it is not representable in {precision} minor units"
        )
    return int(value.scaleb(precision))


def _decimal_to_pence(raw: Any, strict: bool = False) -> int:
    """Exact Decimal round-trip: Formance amount string -> integer pence.

    Default (tolerant, F9's behavior) truncates toward zero for values with
    more than 2 decimal places.  ``strict=True`` rejects any value with more
    than 2 decimal places (or a non-finite value) with ``InvalidOperation``
    instead of silently truncating — 1.005 is a parse error, never 100.
    """
    if strict:
        return _decimal_to_minor(raw, 2)
    value = Decimal(str(raw))
    return int(value * 100)


def _safe_pence(raw: Any) -> int:
    """Decimal round-trip that degrades to 0 for unparseable amounts."""
    try:
        return _decimal_to_pence(raw)
    except (InvalidOperation, Overflow, TypeError, ValueError):
        return 0


def _normalise_posting(posting: dict[str, Any]) -> tuple[str, str, Optional[Decimal], str]:
    source = str(posting.get("source") or "")
    destination = str(posting.get("destination") or "")
    asset = str(posting.get("asset") or "")
    raw = posting.get("amount")
    try:
        amount: Optional[Decimal] = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        amount = None
    return (source, destination, amount, asset)


def _postings_multiset(
    postings: list[dict[str, Any]],
) -> list[tuple[str, str, Optional[Decimal], str]]:
    """Order-insensitive normalisation of a posting list for equality checks."""
    normalised = [_normalise_posting(p) for p in postings]
    return sorted(normalised, key=lambda t: (t[0], t[1], str(t[2]), t[3]))


def _balance_precision(asset: str) -> int:
    """The minor-unit precision of ONE balance row's asset.

    An empty asset is the legacy plain-amount shape, which the mirror always
    wrote at two decimals (``GBP/2``).  Any other asset reuses the posting
    path's own grammar helper: ``JPY/0`` -> 0, ``BTC/8`` -> 8.  A malformed
    asset is refused (``ValueError``) rather than guessed at — the same rule
    ``build_formance_postings`` applies to a leg.
    """
    if not asset:
        return 2
    return _asset_precision(asset)


def _parse_balances_per_asset(
    raw: Any, expected_assets: set[str]
) -> tuple[
    dict[tuple[str, str], int], list[dict[str, Any]], list[dict[str, Any]]
]:
    """Strict per-(address, asset) parse of ``get_balances``.

    Returns ``((address, asset) -> minor units, parse_errors,
    foreign_assets)``.  Every value is converted using ITS OWN asset's
    precision — a JPY/0 ``"100"`` is 100 yen (not 10000) and a BTC/8
    ``"0.00000001"`` is one satoshi (not a parse error).  Only expected
    assets are returned in the balance map; a nonzero balance in any other
    asset is a ``foreign_assets`` finding.
    """
    if not isinstance(raw, dict):
        return {}, [
            {
                "kind": "parse_error",
                "address": None,
                "asset": None,
                "raw": repr(raw)[:200],
                "error": "malformed balances payload (expected a dict envelope)",
            }
        ], []
    data = raw.get("data", raw)
    if isinstance(data, dict):
        data = data.get("balances", data)

    balances: dict[tuple[str, str], int] = {}
    parse_errors: list[dict[str, Any]] = []
    foreign_assets: list[dict[str, Any]] = []

    def record(address: str, asset: str, value: Any) -> None:
        # A plain amount (no asset key) is the legacy 2-decimal shape.
        key_asset = asset or DEFAULT_EXPECTED_ASSET
        try:
            minor = _decimal_to_minor(value, _balance_precision(asset))
        except (InvalidOperation, Overflow, TypeError, ValueError) as exc:
            parse_errors.append(
                {
                    "kind": "parse_error",
                    "address": address,
                    "asset": asset,
                    "raw": str(value),
                    "error": str(exc),
                }
            )
            return
        if key_asset not in expected_assets:
            if minor != 0:
                foreign_assets.append(
                    {
                        "kind": "foreign_asset",
                        "address": address,
                        "asset": key_asset,
                        "value": minor,
                    }
                )
            return
        key = (address, key_asset)
        balances[key] = balances.get(key, 0) + minor

    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            address = item.get("address")
            if address is None:
                continue
            key = str(address)
            if isinstance(item.get("balances"), dict):
                for asset, value in item["balances"].items():
                    record(key, str(asset), value)
            elif "amount" in item:
                record(key, "", item["amount"])
    elif isinstance(data, dict):
        for address, value in data.items():
            key = str(address)
            if isinstance(value, dict):
                for asset, sub in value.items():
                    record(key, str(asset), sub)
            else:
                record(key, "", value)
    return balances, parse_errors, foreign_assets


def _parse_balances_strict(
    raw: Any, expected_assets: set[str]
) -> tuple[dict[str, int], list[dict[str, Any]], list[dict[str, Any]]]:
    """Strict parse of ``get_balances``, flattened to ``address -> minor units``.

    A thin fold of :func:`_parse_balances_per_asset`: the per-asset values
    are summed per address, each ALREADY converted at its own asset's
    precision.  For the single-asset addresses every real book produces
    (criterion 4: an account holds one asset), this is exactly that asset's
    minor units — pence for a GBP/2 row, unchanged from before.

    Returns ``(balances, parse_errors, foreign_assets)``; see
    :func:`_parse_balances_per_asset` for the findings' shapes.
    """
    per_asset, parse_errors, foreign_assets = _parse_balances_per_asset(
        raw, expected_assets
    )
    balances: dict[str, int] = {}
    for (address, _asset), minor in per_asset.items():
        balances[address] = balances.get(address, 0) + minor
    return balances, parse_errors, foreign_assets


def _parse_balances_by_asset(raw: Any) -> dict[tuple[str, str], int]:
    """Tolerant per-``(address, asset)`` parse of ``get_balances``.

    Each value converts through :func:`_safe_pence` — F9's tolerant rule:
    garbage degrades to 0 and a sub-penny value truncates — and is keyed by
    its OWN asset.  A legacy plain amount (no asset key) is the two-decimal
    shape the mirror always wrote, so it keys ``GBP/2`` — the same default
    the posting path and ``_post_cutoff_flows`` use.  Nothing is summed
    across assets here: the flat ``address -> pence`` view
    (:func:`_parse_balances`) is a FOLD of this map, and a caller that must
    not net unlike units (the report engine) reads the map instead of the
    fold.

    Returns ``{(address, asset): minor units}``.
    """
    if not isinstance(raw, dict):
        return {}
    data = raw.get("data", raw)
    if isinstance(data, dict):
        data = data.get("balances", data)

    out: dict[tuple[str, str], int] = {}
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            address = item.get("address")
            if address is None:
                continue
            key = str(address)
            if isinstance(item.get("balances"), dict):
                for asset, raw_value in item["balances"].items():
                    out_key = (key, str(asset))
                    out[out_key] = out.get(out_key, 0) + _safe_pence(raw_value)
            elif "amount" in item:
                out_key = (key, DEFAULT_EXPECTED_ASSET)
                out[out_key] = out.get(out_key, 0) + _safe_pence(item["amount"])
    elif isinstance(data, dict):
        for address, value in data.items():
            key = str(address)
            if isinstance(value, dict):
                for asset, raw_value in value.items():
                    out_key = (key, str(asset))
                    out[out_key] = out.get(out_key, 0) + _safe_pence(raw_value)
            else:
                out_key = (key, DEFAULT_EXPECTED_ASSET)
                out[out_key] = out.get(out_key, 0) + _safe_pence(value)
    return out


def _parse_balances(
    raw: Any,
    strict: bool = False,
    expected_assets: Optional[set[str]] = None,
) -> dict[str, int] | tuple[dict[str, int], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract ``address -> total pence`` from ``get_balances``.

    Default (tolerant — F9's report engine and every existing caller): every
    asset per address is converted with :func:`_safe_pence` and folded into
    one value — garbage degrades to 0, sub-penny values truncate, and a
    single-asset address (every real book) is exactly that asset's pence.
    The fold is literally :func:`_parse_balances_by_asset` summed per
    address, so the tolerant values are unchanged from before.

    ``strict=True`` switches to the strict parse: only the expected
    assets contribute to the returned balances (each value converted at its
    own asset's precision) and the caller additionally receives the
    ``parse_errors`` and ``foreign_assets`` findings as
    ``(balances, parse_errors, foreign_assets)``.
    """
    if strict:
        return _parse_balances_strict(raw, expected_assets or {DEFAULT_EXPECTED_ASSET})
    out: dict[str, int] = {}
    for (address, _asset), minor in _parse_balances_by_asset(raw).items():
        out[address] = out.get(address, 0) + minor
    return out


# ---------------------------------------------------------------------------
# Formance reads
# ---------------------------------------------------------------------------


async def _list_all_formance_transactions(ledger: str) -> list[dict[str, Any]]:
    """Fetch every Formance transaction for a ledger, following the cursor."""
    collected: list[dict[str, Any]] = []
    after: Optional[str] = None
    for _ in range(MAX_PAGES):
        response = await formance_client.list_transactions(
            ledger, page_size=PAGE_SIZE, after=after
        )
        if not isinstance(response, dict):
            break
        cursor = response.get("cursor") or {}
        batch = response.get("data") or []
        if isinstance(batch, list):
            collected.extend(batch)
        if not cursor.get("hasMore"):
            break
        nxt: Optional[str] = None
        if cursor.get("next"):
            nxt = str(cursor["next"])
        elif batch and isinstance(batch[-1], dict):
            nxt = str(batch[-1].get("txid"))
        if not nxt or nxt == after:
            break
        after = nxt
    return collected


# ---------------------------------------------------------------------------
# The verifier
# ---------------------------------------------------------------------------


async def verify_parity(
    db: AsyncSession,
    ledger: str = "main",
    entity_id: Optional[uuid.UUID] = None,
) -> ParityReport:
    """Verify Formance ledger ``ledger`` is a faithful image of Postgres.

    Reads in-scope transactions (posted/reversed) and accounts from ``db``;
    reads the Formance transaction list and balances through the
    ``formance_client`` singleton.  Formance being unreachable produces a
    report with ``ok=False`` and a non-empty ``error`` (never raises).

    ``entity_id`` (Contract F19) scopes the Postgres universe: the
    transaction query AND the account/code map are filtered to that entity
    when provided.  ``None`` keeps the legacy unfiltered behavior
    byte-identical.
    """
    missing: list[dict[str, Any]] = []
    orphans: list[dict[str, Any]] = []
    leg_mismatches: list[dict[str, Any]] = []
    balance_mismatches: list[dict[str, Any]] = []
    parse_errors: list[dict[str, Any]] = []
    duplicate_rows: list[dict[str, Any]] = []
    foreign_addresses: list[dict[str, Any]] = []
    foreign_assets: list[dict[str, Any]] = []
    missing_balance_addresses: list[dict[str, Any]] = []

    # ---- Postgres reads -------------------------------------------------
    tx_stmt = (
        select(Transaction)
        .where(Transaction.status.in_(IN_SCOPE_STATUSES))
        .options(selectinload(Transaction.postings))
    )
    if entity_id is not None:
        tx_stmt = tx_stmt.where(Transaction.entity_id == entity_id)
    tx_result = await db.execute(tx_stmt)
    pg_transactions: list[Transaction] = list(tx_result.scalars().all())

    account_stmt = select(Account)
    if entity_id is not None:
        account_stmt = account_stmt.where(Account.entity_id == entity_id)
    account_result = await db.execute(account_stmt)
    accounts: list[Account] = list(account_result.scalars().all())
    codes = {a.id: a.code for a in accounts}
    code_to_account = {str(a.code): a for a in accounts}

    # ---- Formance reads (never raise) -----------------------------------
    try:
        formance_transactions = await _list_all_formance_transactions(ledger)
        balances_response = await formance_client.get_balances(ledger)
    except Exception as exc:  # noqa: BLE001 — parity must degrade, not crash
        message = f"{exc.__class__.__name__}: {exc}"
        return ParityReport(
            ok=False,
            missing_in_formance=missing,
            orphans_in_formance=orphans,
            leg_mismatches=leg_mismatches,
            balance_mismatches=balance_mismatches,
            summary=f"Ledger parity FAILED: Formance ledger '{ledger}' unreachable: {message}",
            error=message,
        )

    # ---- Transaction-level parity (Postgres -> Formance) ----------------
    in_scope_ids = {str(t.id) for t in pg_transactions}
    formance_by_txid: dict[str, list[dict[str, Any]]] = {}
    for ftx in formance_transactions:
        if not isinstance(ftx, dict):
            orphans.append(
                {
                    "kind": "orphan",
                    "transaction_id": None,
                    "reference": None,
                    "formance_txid": None,
                    "expected": None,
                    "actual": ftx,
                }
            )
            continue
        meta = ftx.get("metadata")
        txid_meta = meta.get("transaction_id") if isinstance(meta, dict) else None
        if not txid_meta or str(txid_meta) not in in_scope_ids:
            orphans.append(
                {
                    "kind": "orphan",
                    "transaction_id": str(txid_meta) if txid_meta else None,
                    "reference": ftx.get("reference"),
                    "formance_txid": ftx.get("txid"),
                    "expected": None,
                    "actual": {
                        "txid": ftx.get("txid"),
                        "reference": ftx.get("reference"),
                    },
                }
            )
            continue
        formance_by_txid.setdefault(str(txid_meta), []).append(ftx)

    # Expected assets: each posting's OWN asset (its ``asset``, else
    # "<base or currency>/2"), plus GBP/2 for a legacy row with no postings.
    # A per-asset mirror therefore compares every asset it actually uses; a
    # hardcoded {GBP/2, currency/2} would flag a legitimate JPY/0 or BTC/8
    # balance as foreign even though the posting path produced it.
    expected_assets = {DEFAULT_EXPECTED_ASSET}
    for tx in pg_transactions:
        nominal = tx.base_currency or tx.currency or "GBP"
        if not tx.postings:
            expected_assets.add(f"{nominal}/2")
            continue
        for posting in tx.postings:
            expected_assets.add(posting_asset(posting, nominal))

    # Addresses the in-scope mirror postings touch — each must be present in
    # get_balances (Contract F13 gap 1).
    mirror_addresses: set[str] = set()

    for tx in pg_transactions:
        tid = str(tx.id)
        candidates = formance_by_txid.get(tid, [])
        if not candidates:
            missing.append(
                {
                    "kind": "missing_mirror",
                    "transaction_id": tid,
                    "reference": tx.reference,
                    "expected": tid,
                    "actual": None,
                }
            )
            continue

        if len(candidates) > 1:
            duplicate_rows.append(
                {
                    "kind": "duplicate",
                    "transaction_id": tid,
                    "reference": tx.reference,
                    "txids": [c.get("txid") for c in candidates],
                    "indices": list(range(len(candidates))),
                }
            )

        expected_postings = build_formance_postings(
            tx.postings,
            # F64-3: a foreign document's postings are base; compare the
            # mirror in the same currency the posting path used.
            currency=tx.base_currency or tx.currency or "GBP",
            codes=codes,
            # F3: parity must expect the SAME postings the mirror sent. An
            # entry with a declared hub was mirrored one flow per leg
            # against it; expecting the greedy pairing here would report a
            # faithful mirror as mismatch. NULL = greedy, per row.
            hub_code=getattr(tx, "mirror_hub_account_code", None),
        )
        expected_ref = tx.reference or tid
        expected_multiset = _postings_multiset(expected_postings)

        # Every candidate row is diffed; each mismatch gets its own entry.
        for ftx in candidates:
            for posting in ftx.get("postings") or []:
                if isinstance(posting, dict):
                    for key in ("source", "destination"):
                        value = posting.get(key)
                        if value:
                            mirror_addresses.add(str(value))
            actual_postings = ftx.get("postings") or []
            if _postings_multiset(actual_postings) != expected_multiset:
                entry = {
                    "kind": "postings",
                    "transaction_id": tid,
                    "reference": tx.reference,
                    "expected": expected_postings,
                    "actual": actual_postings,
                }
                if len(candidates) > 1:
                    entry["formance_txid"] = ftx.get("txid")
                leg_mismatches.append(entry)
            if ftx.get("reference") != expected_ref:
                entry = {
                    "kind": "reference",
                    "transaction_id": tid,
                    "reference": tx.reference,
                    "expected": expected_ref,
                    "actual": ftx.get("reference"),
                }
                if len(candidates) > 1:
                    entry["formance_txid"] = ftx.get("txid")
                leg_mismatches.append(entry)

    # ---- Balance-level parity -------------------------------------------
    # Expected balances are keyed by (account, asset): an account may hold
    # GBP in one entry and USD in another (criterion 4 only forbids two
    # assets in ONE entry), and summing them would compare pence to cents.
    # Each total is in that asset's own minor units.
    expected_balance: dict[tuple[Any, str], int] = {}
    expected_assets_by_account: dict[Any, set[str]] = {}
    for tx in pg_transactions:
        nominal = tx.base_currency or tx.currency or "GBP"
        for posting in tx.postings:
            asset = posting_asset(posting, nominal)
            key = (posting.account_id, asset)
            expected_balance[key] = expected_balance.get(key, 0) + (
                posting.debit_amount - posting.credit_amount
            )
            expected_assets_by_account.setdefault(
                posting.account_id, set()
            ).add(asset)

    per_asset_balances, parse_errors, foreign_assets = (
        _parse_balances_per_asset(balances_response, expected_assets)
    )
    # Addresses seen in the balance read come from the per-asset keys — the
    # cross-asset sum is deliberately never computed, even just to test
    # presence.
    seen_addresses = {address for (address, _asset) in per_asset_balances}
    seen_addresses.update(f["address"] for f in foreign_assets)
    seen_addresses.update(e["address"] for e in parse_errors)

    # Gap 1: an address the in-scope mirror postings touch but get_balances
    # omits is reported, never assumed to be 0.
    for address in sorted(mirror_addresses - seen_addresses):
        missing_balance_addresses.append(
            {"kind": "missing_balance", "address": address}
        )

    def assets_at(address: str) -> dict[str, int]:
        """Nonzero per-asset balances at ONE address, never their total.

        An address holding GBP and USD has no single number: adding pence to
        cents is not a total.  Every question below therefore asks "does ANY
        asset hold a nonzero balance", which is the only question a
        cross-asset sum cannot answer wrongly.  Foreign assets are included
        because they are money at that address too.
        """
        out: dict[str, int] = {}
        for (addr, asset), minor in per_asset_balances.items():
            if addr == address and minor != 0:
                out[asset] = out.get(asset, 0) + minor
        for finding in foreign_assets:
            if finding["address"] == address and finding["value"] != 0:
                out[finding["asset"]] = (
                    out.get(finding["asset"], 0) + finding["value"]
                )
        return out

    # Gap 5: every balance address not resolvable to a COA code is foreign.
    # The entry carries the PER-ASSET balances plus, for an address holding
    # exactly one asset, the legacy ``value`` key.  A multi-asset address
    # OMITS ``value``: it has no single figure, and inventing a cross-asset
    # sum would be a number in no currency at all.
    for address in sorted(seen_addresses):
        if address not in code_to_account:
            present_assets = {
                asset
                for (addr, asset) in per_asset_balances
                if addr == address
            } | {
                finding["asset"]
                for finding in foreign_assets
                if finding["address"] == address
            }
            assets = assets_at(address)
            entry = {
                "kind": "foreign_address",
                "address": address,
                "assets": assets,
            }
            if len(present_assets) == 1:
                entry["value"] = assets.get(next(iter(present_assets)), 0)
            foreign_addresses.append(entry)

    # Gap 2: the balance universe is every COA account with an in-scope
    # posting (posted+reversed), regardless of is_active, plus every COA
    # account Formance holds a nonzero balance for.  "Nonzero" is PER
    # ASSET: an address of +100 GBP and -100 USD nets to zero but plainly
    # holds money, so a sum-based test would silently drop its drift.
    universe: list[Account] = [
        a for a in accounts if a.id in expected_assets_by_account
    ]
    universe_ids = {a.id for a in universe}
    for address in sorted(seen_addresses):
        account = code_to_account.get(address)
        if account is None or account.id in universe_ids:
            continue
        if assets_at(address):
            universe.append(account)
            universe_ids.add(account.id)

    # Addresses whose value is missing or unparseable are reported by their
    # own finding — never compared as an assumed 0.
    unfixed = {e["address"] for e in missing_balance_addresses}
    unfixed.update(e["address"] for e in parse_errors)

    for account in universe:
        if account.code in unfixed:
            continue
        actuals = {
            asset: minor
            for (address, asset), minor in per_asset_balances.items()
            if address == account.code
        }
        account_assets = expected_assets_by_account.get(account.id)
        if not account_assets:
            # No in-scope postings: a nonzero balance in ANY asset is drift
            # (expected 0 in each).  Reported PER ASSET — a single nonzero
            # asset keeps the legacy entry shape (no ``asset`` key), while
            # several assets each get their own entry naming the asset.
            # Summing first would let +100 GBP and -100 USD cancel into a
            # "no drift" that is not true in either currency.
            nonzero = {
                asset: value for asset, value in actuals.items() if value != 0
            }
            for asset in sorted(nonzero):
                entry = {
                    "kind": "balance",
                    "account_id": str(account.id),
                    "account_code": account.code,
                    "expected": 0,
                    "actual": nonzero[asset],
                }
                if len(nonzero) > 1:
                    entry["asset"] = asset
                balance_mismatches.append(entry)
            continue
        multi = len(account_assets) > 1
        for asset in sorted(account_assets):
            expected = expected_balance.get((account.id, asset), 0)
            actual = actuals.pop(asset, 0)
            if actual != expected:
                entry = {
                    "kind": "balance",
                    "account_id": str(account.id),
                    "account_code": account.code,
                    "expected": expected,
                    "actual": actual,
                }
                # The report shape for a single-asset account is unchanged;
                # the asset is named only where it disambiguates.
                if multi:
                    entry["asset"] = asset
                balance_mismatches.append(entry)
        # A balance the account holds in ANOTHER expected asset (typically
        # GBP/2 when the account books in USD) is drift too: expected 0.
        for asset in sorted(actuals):
            if actuals[asset] != 0:
                balance_mismatches.append(
                    {
                        "kind": "balance",
                        "account_id": str(account.id),
                        "account_code": account.code,
                        "expected": 0,
                        "actual": actuals[asset],
                        "asset": asset,
                    }
                )

    # ---- Report ----------------------------------------------------------
    ok = not (
        missing
        or orphans
        or leg_mismatches
        or balance_mismatches
        or parse_errors
        or duplicate_rows
        or foreign_addresses
        or foreign_assets
        or missing_balance_addresses
    )
    if ok:
        summary = (
            f"Ledger parity OK: {len(pg_transactions)} transactions and "
            f"{len(universe)} accounts verified"
        )
    else:
        findings = [
            (len(missing), "missing"),
            (len(orphans), "orphans"),
            (len(leg_mismatches), "leg mismatches"),
            (len(balance_mismatches), "balance mismatches"),
            (len(parse_errors), "parse errors"),
            (len(duplicate_rows), "duplicate rows"),
            (len(foreign_addresses), "foreign addresses"),
            (len(foreign_assets), "foreign assets"),
            (len(missing_balance_addresses), "missing balance addresses"),
        ]
        summary = "Ledger parity FAILED: " + ", ".join(
            f"{count} {label}" for count, label in findings if count
        )
    return ParityReport(
        ok=ok,
        missing_in_formance=missing,
        orphans_in_formance=orphans,
        leg_mismatches=leg_mismatches,
        balance_mismatches=balance_mismatches,
        parse_errors=parse_errors,
        duplicate_rows=duplicate_rows,
        foreign_addresses=foreign_addresses,
        foreign_assets=foreign_assets,
        missing_balance_addresses=missing_balance_addresses,
        summary=summary,
    )
