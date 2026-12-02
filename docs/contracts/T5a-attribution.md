# T5a — Actor attribution

**Status:** loop contract, iteration 6.
**Programme:** `docs/contracts/TENANCY-ISOLATION.md` §8 slice T5 (part one of two).
**Depends on:** T3/T3b (mixin + session-hook pattern), T4 (`PermissionRoute`).
**Date:** 2026-12-02

## Goal

Every row that represents a financial act records who created it. Today `transactions`,
`postings`, `invoices` and `credit_notes` carry only `created_at` — so the answer to "who
posted this?" is unrecoverable, and the audit trail is timestamps with no person attached.

## Why this is T5a and not T5

T5 as planned is two independent features: **attribution** (schema + a stamping hook) and
**membership/invite** (tokens, endpoints, an accept flow, a security surface). They share no
code. Building them in one slice would mean one verifier pass judging two unrelated risk
profiles. T5b is the invite flow.

## Design

Same shape as T3, deliberately: a mixin, a ContextVar, a session event — no service threading.

Writes happen in services, schedulers, importers and tests, almost none of which have a
`current_user` in scope. Threading a user through every call site would touch dozens of
signatures and would be wrong anyway: a scheduled report has no user, and stamping it with
the last person who happened to be in the process would be worse than stamping nothing.

```python
class AttributedMixin:
    created_by: Mapped[UUID | None]   # FK users.id ON DELETE SET NULL, indexed

current_actor: ContextVar[UUID | None]

@contextmanager
def actor_scope(user_id: UUID | None) -> Iterator[None]: ...

def attribution_mode() -> Literal["off", "log", "enforce"]:   # env ATTRIBUTION_MODE
```

A `before_flush` session event stamps `created_by` from `current_actor` on every pending new
object that has the attribute and does not already carry one. An explicit value always wins —
an importer that knows the historic actor must not be overwritten by whoever is logged in
while the import runs.

`ATTRIBUTION_MODE`: `off` disables, **`log` is the default** (stamp when an actor is present,
record when it is not, never fail the write), `enforce` raises when a row would be written
with no actor. `enforce` is not the default because schedulers, importer paths and the
migration itself legitimately have no user; a default that breaks them would be replaced by
an escape hatch in a week.

`created_by` is nullable for the same reason `entity_id` is: one schema serves self-hosted,
where historical rows have no actor to invent.

## The four tables

| Table | Model | Why |
|---|---|---|
| `transactions` | `transaction` | the draft/posted record |
| `postings` | `transaction` | the double-entry legs — the rows the books are made of |
| `invoices` | `invoice` | an issued document with legal effect |
| `credit_notes` | `invoice` | the same class of document; omitting it while attributing invoices is the half-done pattern T3b had to come back for |

## Boundaries

MUST NOT:

- change any service, route, handler or scheduler signature
- change existing rows' meaning; the column starts NULL everywhere
- touch `alembic/versions/05{0,1,2,3,4}*`, `chat-ui/`, `gateway/`, `skills/`

Permitted writes:

- NEW `src/tenancy/attribution.py`
- `src/tenancy/__init__.py` (exports)
- the two model modules (`transaction.py`, `invoice.py`) — mixin base only
- NEW `alembic/versions/055_actor_attribution.py`
- `src/middleware/permissions.py` — set the actor contextvar where the user is already resolved
- NEW `tests/test_tenancy_attribution.py`
- this contract, `docs/contracts/README.md`, `TENANCY-ISOLATION.md` §8

## Success criteria

1. Migration `055` (`down_revision = "054"`) adds nullable `created_by` + FK
   `fk_<table>_created_by_users` (ON DELETE SET NULL) + index `ix_<table>_created_by` to
   exactly those four tables; the `054:055` range compiles offline with four `ADD COLUMN`.
2. All four models expose `created_by`; the inventory's model report is unaffected
   (`created_by` is not `entity_id`).
3. With an actor set and mode `log`: a new row of each type is stamped on flush.
4. With an actor set and an **explicit** `created_by` already on the object: the explicit
   value wins and is not overwritten.
5. With no actor and mode `log`: the row is written with `created_by = NULL` and one violation
   is recorded.
6. With no actor and mode `enforce`: the flush raises, and the message names the model.
7. Mode `off`: nothing is stamped and nothing is recorded.
8. `actor_scope` resets the contextvar on exit, including on exception.
9. Accepting a request resolves the actor: a request authenticated as user X stamps X on the
   row it creates (proved against a synthetic app, not `src.index`).
10. `tests/` — no new failures.

## Non-goals

- Membership, invites, role changes (T5b).
- Backfilling historical rows — there is no actor to backfill with, and inventing one would
  put a false name on a real document.
- Attributing reads or the chat audit (the audit already has `user_id` in
  `orchestrator_turns`).
