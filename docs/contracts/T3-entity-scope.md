# T3 — Entity scope mechanism

**Status:** loop contract, iteration 3.
**Programme:** `docs/contracts/TENANCY-ISOLATION.md` §4, §8 slice T3.
**Depends on:** T1 (inventory, 44 tests), T2 (declarations + manifest, 43 tests).
**Date:** 2026-12-02

## Goal

Make an unscoped entity query *inexpressible*, not merely discouraged: add the missing
`entity_id` columns, provide a declarative mixin, and install a session hook that injects the
entity predicate on reads and refuses an unpredicated write.

## The design decision that keeps this slice safe

> **Superseded in part by T6a (`T6-tenant-context.md`).** T3 shipped the hook
> **inert**: nothing set `current_entity_scope` and `off` was the default, so
> the mechanism ran zero times in production for four slices. T6a binds a real
> entity per request and moved the default to `log`. The mechanism below is
> unchanged; read "inert unless armed" as "inert until T6a".

The hook is **armed by the request, not by each route**. Routes do not set the
scope themselves — that would be one more list to keep in sync — so
`PermissionRoute` appends a binding dependency for every route whose declaration
is `entity:required` or `entity:optional` (T6a). The switch has three positions:

| `ENTITY_SCOPE_MODE` | Behaviour |
|---|---|
| `off` | listener returns immediately; zero behaviour change. Not even `X-Entity-Id` is read. |
| `log` (default since T6a) | criteria injected; an unscoped query is recorded and allowed |
| `enforce` | criteria injected; an unscoped read or an unpredicated write raises |

`enforce` remains an operator decision, taken once `violations()` is empty. It
is not the default because it turns every unscoped statement into a 500, and a
nightly scheduler has no request to scope.

## Boundaries

MUST NOT:

- change any route, service, router or response shape
- change existing column definitions on the ten models that already have `entity_id`
- touch `chat-ui/`, `gateway/`, `skills/`
- set `ENTITY_SCOPE_MODE` to anything but `off` in the app, docker-compose or `.env.example`
  *(a T3 boundary only: T6a moved the default to `log` deliberately — see that contract)*

Permitted writes:

- NEW `src/tenancy/scope_enforcement.py`
- `src/tenancy/__init__.py` (exports)
- the eight model modules listed below (add the mixin only)
- NEW `alembic/versions/053_entity_scope_columns.py`
- NEW `tests/test_tenancy_scope.py`
- `pyproject.toml` only if a dependency is genuinely required (it should not be)
- this contract and `TENANCY-ISOLATION.md` §1/§6 if a number changes

## Known written outside the declared boundary

Seven integration-test modules were edited to add `entity_id CHAR(36)` to their hand-written
SQLite DDL. They are test fixtures, not application code, but they are outside the
permitted-writes list above and are recorded here rather than silently absorbed:

- `tests/integration/test_f57_chat_sale_invoice.py` — hand-written `documents` DDL; the
  `Document` model gained the mixin, so its INSERT now names `entity_id`.
- `tests/integration/test_formance_reports_e2e.py` — hand-written `documents` DDL, same
  model/DDL drift.
- `tests/integration/test_invoice_approval_flow.py` — hand-written `documents`,
  `approval_requests` and `approval_steps` DDL; all three models gained the mixin.
- `tests/integration/test_invoice_entity_scope.py` — the fixture's `documents` DDL must
  declare the column this entity-scope test exercises.
- `tests/integration/test_invoice_seller_and_archive.py` — hand-written `documents` DDL, same
  model/DDL drift.
- `tests/integration/test_multi_entity_e2e.py` — hand-written `approval_requests` and
  `approval_steps` DDL; the fixture seeds rows per entity and cannot seed a column its DDL
  does not declare.
- `tests/integration/test_orchestrator_e2e.py` — hand-written `documents` DDL, same
  model/DDL drift.

## The tables

Rule: **a table that holds one company's data and can be queried directly needs the column.**
"He is a child row" is not an exemption — the hook only sees the primary entity, so a
directly-queried child without the column is an unfilterable leak.

| Module | Tables gaining `entity_id` |
|---|---|
| `bank_rule` | `bank_rules` |
| `document` | `documents` |
| `reconciliation` | `reconciliation_sessions`, `reconciliation_matches` |
| `recurring` | `recurring_templates`, `recurring_transactions`, `recurring_invoices` |
| `vat` | `vat_periods`, `vat_returns`, `vat_adjustments` |
| `approval` | `approval_requests`, `approval_steps` — **NOT `approval_settings`** |
| `report` | `report_templates`, `scheduled_reports` |
| `chat_memory` | `chat_memory_turns` |

`approval_settings` stays tenant-level by the T2 taxonomy (a deployment setting, not a
company's). Adding a column there would contradict the declaration the owner approved.

## Interfaces

```python
class EntityScoped:
    """Declarative mixin: entity_id nullable, FK entities.id ON DELETE SET NULL, indexed.

    Nullable because one schema serves self-hosted, where NULL is the legacy global book.
    Under DEPLOYMENT_MODE=cloud the tripwire treats NULL as a violation.
    """

current_entity_scope: ContextVar[uuid.UUID | None]

@contextmanager
def entity_scope(entity_id: uuid.UUID | None) -> Iterator[None]: ...

class UnscopedQuery(RuntimeError): ...

def scope_mode() -> Literal["off", "log", "enforce"]: ...
```

The listener is `@event.listens_for(Session, "do_orm_execute")`.

**No mapper registry.** At execute time the listener inspects the entities involved in the
statement and applies `with_loader_criteria(cls.entity_id == scope, include_aliases=True)` to
each one that has an `entity_id` attribute. A registry would need a circular import and would
silently miss a model added later; attribute detection cannot.

## Success criteria

1. Migration `053` is the new head, `down_revision = "052"`, and compiles offline
   (`alembic upgrade head --sql`) with 15 `ALTER TABLE … ADD COLUMN entity_id` statements and
   no `approval_settings`.
2. Every listed model has an `entity_id` attribute; `approval_settings` does not.
3. With mode `off`: a query on a scoped model returns rows from every entity (unchanged).
4. With mode `enforce` and a scope set: a `select` on a scoped model returns only that
   entity's rows, including through a join and an alias.
5. With mode `enforce` and **no** scope set: the read raises `UnscopedQuery`.
6. With mode `log` and no scope set: the read succeeds and records exactly one violation,
   retrievable for assertion.
7. A write (`update`/`delete`) is **scope-injected, not scope-checked**: in `log` and
   `enforce` the current scope is ANDed into the statement, so a write naming a different
   entity affects **zero rows** and a write with no predicate is constrained to the current
   entity. A write to a model with no `entity_id` raises in `enforce` and is recorded in `log`.
8. Modes are read from the environment at call time, not cached at import, so a test can switch
   between them in one process.
9. The mechanism tests run on **in-memory SQLite with two synthetic models**, so they need no
   Postgres. A separate static test asserts the real models' attributes.
10. `tests/` — no new failures.

## Backfill

The migration adds the column nullable and backfills only where attribution is unambiguous:
if exactly one entity exists, set `entity_id` on every row of the 15 tables. Otherwise leave
rows NULL and record it in the migration docstring — guessing which company an unattributed
row belongs to would corrupt the books more thoroughly than leaving it visibly unscoped.

## Non-goals

- Arming `enforce` anywhere real (T6). *`log` was armed by T6a; `enforce` is still an operator step.*
- Populating `entity_id` on insert (each model's own service does that, later slices).
- Fixing `vat_service`'s 9-box query — it becomes correct automatically once the hook is armed,
  which is the point of the design.

Delivered in T3b: migration `054` adds `entity_id` to the six remaining ledger tables —
`bank_transactions`, `credit_notes`, `invoice_lines`, `ledger_outbox`, `postings`, `vat_lines`.
