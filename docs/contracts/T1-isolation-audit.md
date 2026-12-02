# T1 — Isolation inventory (audit mode)

**Status:** loop contract, iteration 1.
**Programme:** `docs/contracts/TENANCY-ISOLATION.md` §8, slice T1.
**Date:** 2026-12-02

## Goal

Produce a **read-only, AST-based inventory** of the API's isolation posture: every route and
whether it declares an isolation contract, every router inclusion and whether it requires
authentication, and every model and whether it carries `entity_id`. It changes no behaviour
and enforces nothing — it produces the worklist the rest of the programme is built from.

## Why AST and not runtime introspection

T2 onward needs a test that reads `app.routes`. That works in CI only if importing the app is
cheap and side-effect free, which it is not: `src/index.py` constructs the FastAPI app at
import time with a database engine, routers and settings. An AST scan runs in any environment,
sees the decorator the developer actually wrote, and cannot be fooled by a router that was
never included. The runtime check in T2 then cross-checks the AST result against
`app.routes`, so the two must agree.

## Boundaries

MUST NOT:

- modify anything under `src/` except the new `src/tenancy/` package
- modify any route, model, service, migration, `src/index.py`, `chat-ui/`, `gateway/`
- change runtime behaviour of any kind — no decorators applied, no hooks registered
- touch `tests/` except to add the one new test file
- import the FastAPI app, open a database connection, or make a network call

Permitted writes:

- `src/tenancy/__init__.py`
- `src/tenancy/inventory.py`
- `scripts/isolation_audit.py`
- `tests/test_tenancy_inventory.py`
- this contract

## Interfaces

```python
@dataclass(frozen=True)
class ScanError:
    path: str              # relative to the scan root; "src" for a missing src/
    message: str

@dataclass(frozen=True)
class RouteInfo:
    module: str            # e.g. "src/routes/transactions.py"
    function: str          # e.g. "list_transactions"
    method: str            # "GET" ... or "WS" for @x.websocket/@x.websocket_route
    path: str              # router prefix + decorator path, e.g. "/api/v1/transactions/"
    line: int
    router_var: str        # e.g. "router"
    auth_required: bool | None   # router-level deps only; None = router never included.
                                 # False = "no router-level dependencies", NOT "unauthenticated"
                                 # (bug_reports_router and chat_ws_router authenticate internally)
    has_isolation_decl: bool
    declared_scope: str | None

@dataclass(frozen=True)
class ModelInfo:
    module: str
    class_name: str
    table: str
    has_entity_id: bool
    entity_id_nullable: bool | None

@dataclass(frozen=True)
class RouterInfo:
    var: str
    module: str
    prefix: str
    included: bool
    auth_required: bool | None   # same router-level-deps reading as RouteInfo

@dataclass(frozen=True)
class Inventory:
    routes: tuple[RouteInfo, ...]
    models: tuple[ModelInfo, ...]
    routers: tuple[RouterInfo, ...]
    errors: tuple[ScanError, ...] = ()   # unreadable/unparsable files + missing expected paths

def scan(app_dir: Path) -> Inventory
def summarise(inv: Inventory) -> str        # human report, deterministic ordering
def as_json(inv: Inventory) -> dict         # stable, JSON-serialisable; exposes errors
```

CLI: `python scripts/isolation_audit.py [--json] [--root API_DIR]`. Exits **0 always** in
audit mode; it is a report, not a gate.  An incomplete scan is still exit 0 but is impossible
to read as clean: the header says `scan: INCOMPLETE (N errors)` (a clean scan says
`scan: CLEAN`), an ERRORS section lists every failure, and the CLI writes each error to stderr.
`summarise()` labels the per-router column `deps` and the summary line
`router-level deps: N with, M without`; the bare phrase `auth required` is not used.

## What it must detect

| # | Detection | How |
|---|---|---|
| D1 | A route decorated with `@router.<method>(...)` | walk `src/routes/*.py` for decorated functions |
| D1b | A WebSocket route decorated with `@router.websocket(...)` / `websocket_route(...)` | same walk; `RouteInfo.method` is the literal `"WS"`, because `app.routes` includes it and T2 cross-checks against that |
| D2 | Whether that function carries an isolation declaration | a decorator named `isolated` (or attribute `isolated`) in its decorator list; scope read from its `scope=` keyword when present |
| D3 | The router's prefix | `APIRouter(prefix="/api/v1/...")` assignment in the same module |
| D4 | Whether a router is included with authentication | parse `src/index.py` for `app.include_router(<var>, dependencies=<any>)`; record the presence of a `dependencies` keyword and whether any argument names `_AUTH` |
| D5 | A router that is **never included** | in `RouterInfo.included = False` — this is how a dead router is found |
| D6 | A model with `entity_id` | class body of a `Base` subclass under `src/models/*.py`, looking for `entity_id` assigned with `mapped_column`/`Column`; nullable read from the `nullable=` keyword (default True when absent) |
| D7 | A model's table name | `__tablename__` assignment |

## Success criteria

1. `scan()` over the real `api/` tree returns routes whose count **equals the number of
   `@router.<method>(` / `@router.websocket(` decorators found by a naive source count** —
   the test computes both, so it is a self-consistency check and not a brittle magic number.
   Exactly one `"WS"` route is found and its path ends `/ws/chat/{session_id}`.
2. Every route reports the module it came from, and at least one route is reported for
   `src/routes/transactions.py`.
3. `auth_required` is `False` for the routers `index.py` includes with **no** `dependencies`
   (`bug_reports_router`, `chat_ws_router`, `entities_public_router`, `sandbox_router`) and
   `True` for a router included with `_AUTH`. This is asserted by router variable name, so a
   future change to the auth wiring changes the test. The field means "router-level
   dependencies only": `False` does **not** mean unauthenticated, and the report says so.
4. Models: `src/models/transaction.py` reports `has_entity_id=True`; `src/models/vat.py`
   reports `has_entity_id=False`. (Both were verified by hand during the audit; if the scan
   disagrees, the scan is wrong.)
5. `summarise()` is deterministic: two runs over the same tree produce byte-identical output,
   and the routes are sorted by `(module, line)`.
6. `as_json()` round-trips through `json.dumps` without error and contains no Path objects.
7. Fixture coverage in `tmp_path` for each of: a declared route, an undeclared route, a router
   included with auth, a router included without auth, a router never included, a model with
   `entity_id`, a model without.
8. `python -m pytest tests/test_tenancy_inventory.py -q` passes.
9. `python -m pytest tests/unit -q` shows no new failures.
10. **Fail-closed reporting.** An unparsable file, a missing `src/` or a missing
    `src/index.py` lands in `Inventory.errors`; `summarise()` then contains `INCOMPLETE` and an
    ERRORS section naming the path, the CLI writes the same to stderr, and exit code stays 0.
    A real-tree scan with no such failures says `scan: CLEAN` and has `errors == ()`.

## Non-goals

- Enforcing anything. This slice cannot fail a build.
- Detecting Core `select()`/`text()` violations (T7's companion, not T1).
- Reading `app.routes`, importing the app, or resolving dependency injection.
- Any UI, route, storage or schema change.

## Known interpretive hazard

`@router.get(...)` also appears in `middleware/auth.py` and `middleware/approval.py` (2 and 1
decorators respectively). They must be scanned the same way as `src/routes/` — a route is a
route wherever it is declared, and excluding a directory because it "looks like middleware"
would be exactly the kind of hand-maintained exclusion this programme exists to abolish.
