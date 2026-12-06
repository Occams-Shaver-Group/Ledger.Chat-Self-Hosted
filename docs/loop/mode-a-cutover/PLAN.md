# Mode A cutover — loop plan

**Repo:** `Occams-Shaver-Group/Ledger.Chat-Self-Hosted`
**Base:** `3728249` (self-hosted `main`)
**Branch:** `feat/mode-a-cutover`
**Goal:** make the eBook's Mode A cutover executable end-to-end on the
self-hosted product: opening TB, open AR/AP, uncleared bank, schedules,
clearing proof, target read-back and a local evidence pack. No Mode B.

## Scope boundary

In scope: the live cutover (the four things + open sub-ledgers) and a
read-only archive produced locally by the skill. Out of scope: full
historical replay, CMIF staging/importer in the product, `migration_mode`
semantics, `scheduled_postings`, dimensions, inventory, certificate viewer,
cloud tenancy, MCP entity-list, `report.run` format/entity_id, approvals or
document upload over MCP.

## Test environment

- App venv: `api/.venv` (Python 3.12, `uv pip install -e ".[dev]"`).
- Postgres: `postgresql+asyncpg://test:test@localhost:5432/test_db`.
- Schema: `DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db alembic upgrade head`.
- PG tests use `MODE_A_TEST_DATABASE_URL` pointing at the same scratch DB.
- Baseline: `python -m pytest tests -q`.

## Atomic features

| # | Feature | Contract |
|---|---|---|
| 1 | Opening-item model and posting service | `CONTRACT-F-MA-01.md` |
| 2 | AR/AP ageing and verify integration | to be written |
| 3 | Atomic batch commit, rollback, clearing lock | to be written |
| 4 | MCP tools and capability-probe full mode | to be written |
| 5 | End-to-end worked example and evidence pack | to be written |

Checkpoint after five features: hand back to the owner for validation before
the docs/release workstream.

## Hard rules

- No historical replay or Mode B code.
- Opening items never post Revenue or VAT.
- Every opening journal balances to the penny in the entity's base currency.
- One entity per batch.
- The local Postgres is a scratch database; tests must not assume live data.
