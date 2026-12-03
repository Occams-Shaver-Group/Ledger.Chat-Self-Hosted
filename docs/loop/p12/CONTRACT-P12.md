# CONTRACT — Per-asset report presentation

## What is wrong now
P10 made a report refuse when a single CODE holds two assets. But a book can hold two
assets on DIFFERENT codes — bank 1000 in GBP and bank 1010 in USD — and the report
engine then sums them into one "total assets" figure: pence + cents. That is the same
class of untruth, one level up, and it is currently silent. Separately, the refusal
that does exist makes a genuinely multi-currency book unable to produce any statement
at all.

## Goal
Every statement is computed and presented PER ASSET. A single-asset book returns
exactly what it returns today. A multi-asset book gets one self-consistent statement
per asset (or one for the asset it names), and never a figure that adds two assets.

## Boundaries — MUST NOT touch
- The Postgres report engine (`ReportService`) and its aggregation — out of scope.
- The parity verifier, the mirror encoder, posting logic, invoices/stock.
- The ageing reports' document-level logic: they keep their current behaviour and
  refusal (see 7).
- Formance client wire format.

## Success criteria
1. **Per-asset balances, no blanket refusal.**
   `_ledger_balances` (api/src/services/formance_reports.py) returns balances keyed by
   `(code, asset)` across all codes, computed with each asset's own precision, as-at
   adjustment included. It no longer raises because a code holds two assets. Keep a
   small `fold_single_asset(...)` helper that raises the existing named
   `ReportEngineError` when a caller genuinely needs one figure and a code holds more
   than one asset.
2. **Asset discovery.** A helper returns the sorted assets PRESENT in the book (any
   nonzero balance or, for flow reports, any nonzero flow in the window). Zero
   everywhere means no asset; callers treat that as a single empty report.
3. **The core statements accept an asset.**
   `generate_bs`, `generate_pl`, `generate_tb`, `generate_cash_flow` gain
   `asset: str | None = None`. With an asset, every balance and flow map is filtered to
   it BEFORE any section total, identity check or profit computation — so each number,
   including the BS identity and the P&L subtotals, is computed inside one asset. With
   `asset=None` and exactly one asset present (including the empty book), the output is
   BYTE-IDENTICAL to today.
4. **Multi-asset envelope.** With `asset=None` and more than one asset present, the
   route returns, instead of a 422:
   ```json
   {"report_type": "<type>", "asset": null, "multi_asset": true,
    "assets": ["GBP/2", "USD/2"],
    "reports": {"GBP/2": <the exact single-asset payload>, "USD/2": {...}}}
   ```
   Each inner payload is produced by the same code path with `asset` set, so each is
   independently identity-checked. A broken asset raises as it would alone.
5. **No cross-asset total can survive.** Add a test with two assets on DIFFERENT codes
   (the case that silently summed before): the envelope shows each asset's bank total
   separately, and the sum of the two totals is nowhere presented as one number.
6. **Cross-check degrades honestly.** The Postgres cross-check (`verify_against_postgres`)
   aggregates by code with no asset dimension. For a single-asset report it is
   unchanged. In the multi-asset envelope set `cross_check.ok = null` with a note that
   the Postgres engine has no per-asset view — never a false diff computed by comparing
   one asset against a cross-asset Postgres total. With an explicit `asset`, run the
   cross-check as today and state that it compares the base-currency Postgres total.
7. **Chart of accounts and ageing.** `_run_coa_report` accepts the same `asset` and
   returns that asset's balances; with `asset=None` and multiple assets it keeps
   today's named refusal and the message now names the assets and tells the caller to
   pass `asset`. The ageing reports keep their current refusal and are documented as
   not yet per-asset (they list documents, whose currency is the document's).
8. **Route.** `GET /{report_type}` gains `asset: Optional[str]` validated as
   `<CODE>/<precision>` (same pattern as postings), passed to every generator. An
   unknown or absent asset is a 422 naming the valid assets, not an empty report.
9. **Tests.** New: two assets on different codes produce the envelope and no summed
   total; `asset=GBP/2` yields the GBP-only statement with the identity holding;
   `asset=USD/2` likewise; a single-asset book with and without `asset` is unchanged;
   the as-at path filters per asset; the cross-check is null-not-false in the envelope;
   an unknown asset is 422 naming the present assets; the CoA report's refusal message
   names the assets. Existing tests must not regress.
10. **Docs.** `docs/investigation/FORMANCE-COVERAGE.md` §4b: reports present per asset;
    the remaining gap is the Postgres cross-check and ageing, both named.

## Verification
`cd api && .venv/bin/python -m pytest tests -q -p no:cacheprovider`
Baseline: 3975 passed / 27 failed (pre-existing Postgres absence).
Requirement: same 27 failures, +new passing tests.
