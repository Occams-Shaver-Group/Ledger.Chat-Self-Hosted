# T4 — Enforce the declared permissions

**Status:** loop contract, iteration 6 (refinement round 1).
**Programme:** `docs/contracts/TENANCY-ISOLATION.md` §8 slice T4.
**Depends on:** T2 (156 declarations, all carrying `perm_module` + `access`), T3/T3b.
**Date:** 2026-12-02

## Goal

Make the permission matrix real. Today `require_module_access` has **zero call sites**, so a
`viewer` can post, reverse, file VAT and submit to HMRC. After T4, the permission comes from
the declaration T2 already wrote — not from a second list someone has to remember to update.

## The trap this slice exists to avoid

`MODULE_PERMISSIONS` has **9** entries. T2 declared **27** `perm_module` values. And
`check_module_permission` returns `False` for an unknown module:

```python
perms = MODULE_PERMISSIONS.get(module)
if perms is None:
    return False
```

So wiring `require_module_access("bills", "write")` today would **deny everyone, including the
owner** — a total lockout of bills, documents, chat, orchestrator, tax, mtd, fx, recurring,
bank_rules, approvals settings, entities, tools, formance_reports, ledger_outbox and
bug_reports. A 403 that means "the matrix forgot your module" is indistinguishable from one
that means "you lack permission", and the user would be blamed for our omission.

Therefore: **an undeclared module must fail at import, not at request time**, and the matrix
must cover every module T2 declared. Both are success criteria.

## Boundaries

MUST NOT:

- change any handler's logic, signature, response shape or query
- change a declaration's `perm_module` or `access` (that is T2's contract)
- remove `require_role` calls that already exist — this adds the missing layer, it does not
  replace the explicit ones
- touch `chat-ui/`, `gateway/`, `skills/`, `alembic/`

Permitted writes:

- NEW `src/middleware/permissions.py`
- `src/middleware/auth.py` — extend `MODULE_PERMISSIONS`, add a strict lookup helper
- every `src/routes/*.py` + `src/index.py` — **only** to pass `route_class=` when constructing
  the router/app
- NEW `tests/test_tenancy_permissions.py`
- NEW `docs/contracts/T4-permissions.md` (this file)
- `docs/contracts/README.md`

## The matrix, extended to 28 rows (27 declared)

Existing rows unchanged. New rows marked ★.

| module | read | write | why |
|---|---|---|---|
| coa, transactions, contacts | viewer | accountant | existing |
| bank | viewer | bookkeeper | existing |
| reconciliation, invoices | bookkeeper | bookkeeper | existing — deliberately no viewer read |
| vat | viewer | accountant | existing |
| reports | viewer | viewer | existing |
| admin | admin | admin | existing |
| ★ bills | bookkeeper | bookkeeper | mirrors invoices |
| ★ bank_rules | viewer | bookkeeper | bank configuration |
| ★ documents | viewer | bookkeeper | upload supports bookkeeping |
| ★ chat | viewer | bookkeeper | chat drafts entries |
| ★ orchestrator | viewer | bookkeeper | same capture path as chat |
| ★ tools | viewer | accountant | the MCP executor can post, so it is accountant-level |
| ★ tax | viewer | accountant | mirrors vat |
| ★ mtd | viewer | accountant | filing is an accountant act |
| ★ fx | viewer | accountant | revaluation posts journals |
| ★ recurring | viewer | accountant | generates future postings |
| ★ formance_reports | viewer | viewer | reports |
| ★ approvals | viewer | accountant | approving is the control, not the drafting |
| ★ approval_settings | viewer | admin | configuration |
| ★ entities | viewer | admin | creating/closing a company is an admin act |
| ★ ledger_outbox | admin | admin | posting infrastructure |
| ★ auth | viewer | admin | `/me` is self-service; `/users*` carry `require_role` |
| ★ bug_reports | viewer | viewer | anyone may report a bug |
| ★ sandbox | viewer | viewer | sandbox link redemption |
| ★ health | viewer | viewer | unauthenticated in practice |

**28 rows, 27 declared.** The 9 existing rows + 19 new rows total **28** keys. Every row
except `admin` is declared by at least one route. `admin` is a **reserved** row: no route
declares it; it exists for explicit admin-level checks (`check_module_permission(...,
"admin", ...)` / a future `require_module_access(..., "admin", ...)`) and the F27 admin
surface, which lives outside `api/src`. The set-equality test pins the exception to
exactly `{"admin"}` in both directions, so any *other* extra row — a forgotten rename —
still fails.

## Interfaces

```python
class PermissionRoute(APIRoute):
    """An APIRoute that enforces the endpoint's own isolation declaration.

    Reads endpoint.__isolation__. If auth == "authenticated", appends
    Depends(require_module_access(perm_module, access)). If the declared
    perm_module is absent from MODULE_PERMISSIONS, raises at construction
    (import time), never at request time.
    """

def permission_mode() -> Literal["off", "log", "enforce"]:   # env PERMISSION_MODE, default "enforce"
```

Routers are constructed with `route_class=PermissionRoute`, and `FastAPI(route_class=...)` for
`@app.get` routes. Enforcement is therefore derived from the declaration, so a route cannot be
guarded by one list and described by another.

`PERMISSION_MODE` is an operational escape hatch, matching `ENTITY_SCOPE_MODE`: `off` bypasses,
`log` records the would-be denial and allows, `enforce` is the default. Unknown values raise.

Public routes (`auth == "public"`) are skipped without touching the database.

## Success criteria

1. `MODULE_PERMISSIONS` has **28** rows: the **27** `perm_module` values present in the
   manifest, plus the reserved `admin` row. A test asserts set equality in both directions
   with the exception pinned to exactly `{"admin"}`; any other extra row or a missing row
   fails.
2. Constructing a `PermissionRoute` whose declaration names an unknown module raises, and the
   message names the module. A test proves it.
3. Every router in the tree constructs with `route_class=PermissionRoute` — asserted by AST, so
   a new module cannot quietly skip it.
4. With `PERMISSION_MODE=enforce`, a `viewer` gets **403** on writes to every module whose
   write role is above viewer, and **200** on the reports read (viewer can read).
5. A `bookkeeper` gets 403 on `transactions` write (accountant) and 200 on `bank` write.
6. An `accountant` gets 403 on `ledger_outbox` and `entities` writes, and on `admin` writes
   through the reserved `admin` row (no route declares it; it exists for explicit
   admin-level checks); an `owner` gets through.
7. `PERMISSION_MODE=log` records the denial and returns 200; `off` neither records nor denies.
8. Public routes work with no token at all.
9. `tests/` — no new failures beyond ones the change deliberately causes, each updated to assert
   the correct new behaviour (a test asserting a viewer CAN post was asserting the bug).

## Risks to watch

- **Lockout.** A wrong role in the extended matrix denies a legitimate user. The test in
  criterion 1 (set equality both ways) is what stops a module being forgotten; the per-role
  tests in 4–6 are what stop a role being wrong.
- **Hidden dependency interaction.** `require_module_access` depends on `get_current_user`,
  which needs a DB session. Routes that already declare `get_current_user` will resolve it
  twice — FastAPI caches dependencies per request, so this is a no-op, but a route that
  currently has *no* auth dependency would gain one. That is the intent for `authenticated`
  routes; public ones are skipped.
- **`/auth/me` lockout — RESOLVED (refinement round 1).** The first `auth` row was
  `{"read": "admin", "write": "admin"}`, but `GET /auth/me` declares `module="auth",
  access="read"` and is self-service: every viewer got 403 on their own profile and the
  chat UI broke. The row is now `{"read": "viewer", "write": "admin"}`. The audit of every
  auth route: `POST /register` and `POST /login` are public (register still requires an
  owner/admin *in the handler* once a first user exists); `GET /users`,
  `GET /users/{id}` and `PATCH /users/{id}` carry `require_role("owner", "admin")`;
  `DELETE /users/{id}` carries `require_role("owner")`; `GET /me` has no `require_role`
  and is the self-service route the read level must serve. **Rule: a module that mixes
  self-service with administration must have its read level set for the self-service
  route, with explicit `require_role` on the administrative ones.** Regression cover:
  `test_viewer_gets_200_on_the_real_auth_me_route` (T4 matrix) and
  `test_get_me_success` (viewer) in `tests/unit/test_auth_routes.py`.
- **Sandbox.** The sandbox creates an ephemeral **accountant**, so it keeps working. If it ever
  becomes a `viewer`, the trial breaks in a way that looks like a bug in the trial.
