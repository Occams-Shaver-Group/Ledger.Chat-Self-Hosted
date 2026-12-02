# T3b — the six remaining entity columns

**Status:** loop contract, iteration 4.
**Programme:** `docs/contracts/TENANCY-ISOLATION.md` §8 slice T3, follow-up.
**Depends on:** T3 (`dad18be`) — mixin, listener, migration `053`.
**Date:** 2026-12-02

## Goal

Close the six ledger tables that T3's module-level scope missed, so the hook can filter every
table that holds one company's data.

## Why they were missed

The original audit worked at **module** level and each of these sits in a file whose parent
model already carries `entity_id` — `invoice.py` has `Invoice.entity_id`, so `CreditNote` and
`InvoiceLine` looked covered. They were not. A directly-queried child without the column
cannot be constrained by `with_loader_criteria`, so each is an unfilterable read and an
unconstrainable write.

## The six

| Table | Model module | Why it needs its own column |
|---|---|---|
| `bank_transactions` | `bank_account` | queried directly by the bank pane and reconciliation |
| `credit_notes` | `invoice` | queried directly; carries AR |
| `invoice_lines` | `invoice` | queried by the invoice PDF builder and the report engine |
| `ledger_outbox` | `ledger_outbox` | read directly by the Formance worker, which has no request scope |
| `postings` | `transaction` | the double-entry rows themselves — the highest-value table in the system |
| `vat_lines` | `vat` | summed by the 9-box return, which is the original defect |

## Boundaries

MUST NOT:

- change any route, service, router, response or query
- change the ten pre-existing `entity_id` declarations or the 15 added in `053`
- arm `ENTITY_SCOPE_MODE` anywhere
- edit migration `053` — it is committed; a new `054` keeps the chain auditable

Permitted writes:

- the five model modules above (mixin base only)
- NEW `alembic/versions/054_entity_scope_remaining.py`
- `tests/test_tenancy_scope.py` and `tests/test_tenancy_inventory.py` (expectations)
- NEW `docs/contracts/T3b-entity-scope-remaining.md` (this file)
- `docs/contracts/T3-entity-scope.md` — one line recording the follow-up
- integration fixtures, only if a hand-written SQLite DDL now needs the column

## Interfaces

Reuses T3's `EntityScoped` unchanged. No new mechanism.

## Success criteria

1. Migration `054` (`down_revision = "053"`) adds nullable `entity_id` + FK
   `fk_<table>_entity_id_entities` (ON DELETE SET NULL) + index `ix_<table>_entity_id` to
   exactly these 6 tables and no others; it compiles offline for the `053:054` range.
2. All six models report `has_entity_id = True` from the inventory, including via the inherited
   mixin.
3. Inventory totals: **32 with `entity_id`, 6 without**, and the remaining six are exactly
   `approval_settings, bug_reports, entities, sandbox_redemptions, tax_jurisdictions, users`.
4. The T3 scope tests still pass unchanged; new tests assert the six are in the T3b tuple and
   that a scoped select on a synthetic child-style model filters correctly.
5. `tests/` — no new failures.

## Explicitly not in scope

The six that legitimately stay unscoped, so the next reader does not "fix" them:

| Table | Why it has no `entity_id` |
|---|---|
| `approval_settings` | tenant-level by the approved T2 taxonomy |
| `users` | deployment-level; tenancy arrives as a membership table in T5 |
| `entities` | it *is* the entity |
| `tax_jurisdictions` | reference data shared by every company |
| `bug_reports` | deployment-level telemetry |
| `sandbox_redemptions` | sandbox infrastructure |

## Risk

`postings` and `invoice_lines` are large and hot. The column is nullable with a `SET NULL` FK
and an index, so the `ALTER` is lock-light on Postgres 11+ (no default backfill, no rewrite).
The backfill follows T3's rule: stamp every row only where exactly one entity exists,
otherwise leave NULL. Adding the column to a large table is cheap; backfilling it is the
expensive operation, and it is deliberately conditional.
