"""Verify the Formance mirror end to end against a LIVE ledger.

WHAT THIS PROVES
----------------
Everything below the HTTP call has been tested against fakes for most of this
project's life, and that is exactly how three wire-format defects survived
(see ``docs/investigation/FORMANCE-COVERAGE.md`` §7). This script closes that
gap by driving the **real** posting builder and the **real** client against a
running ledger and comparing what comes back.

It answers one question, and only this one:

    does a balanced journal, encoded the way the application encodes it,
    arrive in the ledger with the same postings and the same balances?

WHAT IT DOES NOT PROVE
----------------------
It does not start the API, so it proves nothing about the mirror *call site*
(the outbox, the retry path, entity→ledger resolution). It uses a journal of its
own rather than one from the application database, so it touches no customer
data.

SAFETY
------
It writes to whatever ledger you name, so name a scratch one. It never deletes
anything: Formance v2.3.21 has no delete-ledger endpoint (405), so the ledger it
uses is left behind and its name is printed.

USAGE
-----
    FORNANCE_LEDGER_URL=http://127.0.0.1:3068/v2 \
        python scripts/verify_live_mirror.py --ledger probe-mirror-<ts>

Exit code 0 means every comparison held.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
import uuid
from decimal import Decimal

# A sale with VAT: Dr trade debtors 120.00 / Cr revenue 100.00 / Cr output VAT 20.00.
# Chosen because it is the shape every ecommerce sale reduces to, and because it
# exercises three legs against one debit -- the case greedy pairing can silently
# re-narrate while leaving balances correct.
JOURNAL = (
    ("1100", 12_000, 0),      # debit 120.00 -> trade debtors
    ("4000", 0, 10_000),      # credit 100.00 -> revenue
    ("2210", 0, 2_000),       # credit  20.00 -> output VAT
)


class _Leg:
    """Duck-typed stand-in for ``PostingCreate`` (the builder accepts any)."""

    def __init__(self, account_id: uuid.UUID, debit: int, credit: int) -> None:
        self.account_id = account_id
        self.debit_amount = debit
        self.credit_amount = credit


def _expected_balances() -> dict[str, str]:
    """Net per account, as major-unit strings, from the journal above."""
    net: dict[str, int] = {}
    for code, debit, credit in JOURNAL:
        net[code] = net.get(code, 0) + debit - credit
    return {code: str(Decimal(pence).scaleb(-2)) for code, pence in net.items()}


async def _run(base_url: str, ledger: str, currency: str) -> int:
    from src.services.formance_client import FormanceClient
    from src.services.transaction_service import build_formance_postings

    codes = {uuid.uuid5(uuid.NAMESPACE_URL, code): code for code, _, _ in JOURNAL}
    legs = [
        _Leg(uuid.uuid5(uuid.NAMESPACE_URL, code), debit, credit)
        for code, debit, credit in JOURNAL
    ]
    reference = f"live-mirror-{int(time.time())}"

    client = FormanceClient(base_url=base_url)
    failures: list[str] = []

    created = await client.create_ledger(ledger)
    print(f"ledger            {ledger} created={created}")

    postings = build_formance_postings(legs, currency=currency, codes=codes)
    print(f"postings built    {len(postings)}")
    for posting in postings:
        print(f"  {posting['source']:>6} -> {posting['destination']:<6} "
              f"{posting['amount']:>10} {posting['asset']}")

    result = await client.create_transaction(ledger, postings, reference=reference)
    txid = result.get("txid")
    if txid is None:
        failures.append("create_transaction returned no txid")
        print("FAIL create_transaction returned no txid")
        return 1
    print(f"transaction       txid={txid}")

    read_back = await client.get_transaction(ledger, txid)
    if read_back.get("txid") != txid:
        failures.append(f"txid round-trip: sent {txid}, read {read_back.get('txid')}")
    if read_back.get("reference") != reference:
        failures.append(
            f"reference round-trip: sent {reference!r}, read {read_back.get('reference')!r}"
        )

    sent = sorted((p["source"], p["destination"], p["amount"], p["asset"]) for p in postings)
    got = sorted(
        (p["source"], p["destination"], p["amount"], p["asset"])
        for p in read_back.get("postings", [])
    )
    if sent != got:
        failures.append(f"postings differ: sent {sent}, read {got}")

    balances = {
        row["address"]: row["balances"]
        for row in (await client.get_balances(ledger))["data"]
    }
    for code, expected in _expected_balances().items():
        actual = balances.get(code, {}).get(f"{currency}/2")
        if actual != expected:
            failures.append(f"balance {code}: expected {expected}, got {actual}")

    if failures:
        print("\nFAIL")
        for failure in failures:
            print(f"  - {failure}")
        return 1

    print(f"\nPASS  postings and balances round-tripped through {base_url}")
    print(f"      ledger {ledger!r} is left behind (no delete endpoint on v2.3.21)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", default=f"probe-mirror-{int(time.time())}")
    parser.add_argument(
        "--base-url",
        default=os.getenv("FORNANCE_LEDGER_URL") or os.getenv("FORMANCE_LEDGER_URL"),
        help="Ledger API base URL INCLUDING the /v2 prefix",
    )
    parser.add_argument("--currency", default="GBP")
    args = parser.parse_args(argv)

    if not args.base_url:
        print("set FORNANCE_LEDGER_URL (with the /v2 prefix) or pass --base-url", file=sys.stderr)
        return 2
    return asyncio.run(_run(args.base_url, args.ledger, args.currency))


if __name__ == "__main__":
    raise SystemExit(main())
