# T2 — Route isolation declarations

**Status:** loop contract, iteration 2.
**Programme:** `docs/contracts/TENANCY-ISOLATION.md` §8, slice T2.
**Depends on:** T1 (`api/src/tenancy/inventory.py`, 44 tests green).
**Date:** 2026-12-02

## Goal

Give every route an explicit isolation declaration, record the resulting manifest as a
committed golden file, and make an undeclared route fail the build.

**T2 records intent; it does not enforce it.** The decorator is a no-op at request time. It
attaches metadata and returns the function unchanged. Enforcement is T3 (scoping) and T4
(permissions). This slice must not change the behaviour of a single request.

## Why this is the point of no return

From T2 on, every future route must say what it touches. The golden manifest is what makes
that true mechanically: a new route fails the test until its declaration is reviewed, and a
removed route leaves a stale entry that also fails. Neither can be silently absorbed.

## Boundaries

MUST NOT:

- change request behaviour, add or remove a dependency, or enforce anything
- touch `alembic/`, `chat-ui/`, `gateway/`, `skills/`
- rename, move or delete a route
- edit a test other than the new manifest test

Permitted writes:

- NEW `src/tenancy/scope.py`
- `src/tenancy/__init__.py` (exports)
- `src/tenancy/inventory.py` (read the declaration's keywords)
- NEW `scripts/isolation_manifest.py`
- NEW `tests/fixtures/route_manifest.json`
- NEW `tests/test_tenancy_manifest.py`
- every existing `src/routes/*.py`, `src/middleware/auth.py`, `src/middleware/approval.py`,
  and `src/index.py` — **only** to add one import and one decorator per route

## Interface

```python
Auth  = Literal["public", "authenticated"]
Scope = Literal["none", "self", "tenant", "entity:required", "entity:optional"]

@dataclass(frozen=True)
class Isolation:
    auth: Auth
    scope: Scope
    module: str | None       # permission-matrix module name
    access: str              # "read" | "write"

def isolated(*, auth: Auth, scope: Scope, module: str | None = None,
             access: str = "read"): ...
```

`isolated(...)` returns a decorator that attaches `__isolation__: Isolation` to the function
and returns that same function object. It must not wrap it, and must not alter
`__name__`/`__doc__`.

**Decorator order is load-bearing.** It goes *below* the route decorator, immediately above
`async def`:

```python
@router.get("/{id}")
@isolated(auth="authenticated", scope="entity:required", module="invoices", access="read")
async def get_invoice(...): ...
```

`@router.get` registers the object returned by the decorator beneath it. Placed above, the
attribute would land on a function FastAPI never sees. The inventory records this placement
as `RouteInfo.decl_order_ok` (AST source order: `isolated` after every route decorator and
immediately above the `def`), and an out-of-order route fails the manifest test.

## Taxonomy

`module` is the permission-matrix name; `access` is `read` for GET/HEAD/WS and `write` for
POST/PUT/PATCH/DELETE unless the table says otherwise. **T3/T4 MUST read `perm_module`, never
`module`** — in the inventory and the manifest, `module` is the source file path, not a
permission-matrix name.

| Module | scope | auth |
|---|---|---|
| health (`src/index.py`) | `none` | public |
| auth — `register`, `login` | `self` | public |
| auth — everything else | `self` | authenticated |
| entities — `setup-options` | `tenant` | public |
| entities — everything else | `tenant` | authenticated |
| documents | `tenant` | authenticated |
| approval settings | `tenant` | authenticated |
| approvals | **`entity:required`** (owner decision 2026-12-02) | authenticated |
| transactions, invoices, bills, coa, contacts, bank, bank_rules, reconciliation, vat, tax, mtd, fx, recurring, reports, formance_reports, ledger_outbox, approvals | `entity:required` | authenticated |
| chat, orchestrator | `entity:required` (they carry `entity_id` in the body; the declaration records the requirement, T3 enforces it) | authenticated |
| tools | `entity:optional` (resolves the active entity at call time) | authenticated |
| bug_reports | `tenant` | public — guarded by a service token, not a session |
| sandbox | `tenant` | public — the redeem link is how a visitor obtains a session |
| chat websocket | `entity:required` | public — the handshake authenticates itself |

## The blessed public set

The test must assert equality with a **hardcoded list**, so a new public route cannot appear
without a deliberate edit to that list. The generator records the actual set in its report and
in the test; the Director reviews it before commit.

Expected shape: health, auth login, auth register, entities setup-options, sandbox redeem,
the bug-report routes, and the chat websocket.

## Success criteria

1. All 156 routes carry `__isolation__`; zero undeclared.
2. `tests/fixtures/route_manifest.json` is generated from the tree and equals it exactly:
   no missing route, no stale entry, no changed declaration.
3. The public set equals the hardcoded blessed list, and the test fails if a route is added
   to or removed from it.
4. The decorator is a no-op at runtime: the decorated function is the same object, with the
   same `__name__` and `__doc__`, and `__isolation__` carries the expected values.
5. `inventory.scan()` reports `auth`, `scope`, `module` and `access` per route (extend
   `RouteInfo`), and the existing 44 T1 tests still pass.
6. `scripts/isolation_manifest.py --check` exits non-zero when the tree and the manifest
   disagree, and `--write` regenerates it deterministically (byte-identical across runs).
7. `python -m pytest tests/ -q` — no new failures.

## Non-goals

- Enforcement of any kind (T3, T4).
- Deciding whether a scope is *correct* for the handler — only that it is declared.
- Removing the dead `require_module_access` call-site problem (T4).
