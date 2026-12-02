# T8 — Adversarial matrix

**Status:** delivered for the half that needs no database — and that half is the
whole of 127 HTTP routes. The behavioural half (real rows in two entities) is
`VERIFICATION-BACKLOG.md` **V10**, blocked on the same missing Postgres as V1–V4.

## 1. What this slice is for

Every previous slice proved a mechanism *somewhere*. This one proves it
*everywhere the manifest says it should be*, and proves the negative too: that
routes outside the entity axis are not bound.

The distinction is not academic. T6a proved the binding on one synthetic route
and T6b proved one filtered read. Neither showed the wiring reached all 127. A
route that lost its binding would look perfectly isolated in review and be
unscoped in production — the failure mode this programme exists to find.

## 2. The matrix is generated, and actually runs

The matrix iterates `tests/fixtures/route_manifest.json` — the file T2 makes the
build maintain. A route added tomorrow is covered the moment it is declared,
without editing a test.

| Matrix | Cases | Claim |
|---|---|---|
| `entity:required` and `entity:optional` HTTP routes | 127 | a malformed `X-Entity-Id` is refused **400** |
| `entity:required` routes whose entity is not in the path | 126 | a **missing** entity is refused 400 |
| `tenant` / `self` / `none` HTTP routes | 32 | the binding does **not** refuse them |

**Why no database is needed:** the entity binding is a dependency
`PermissionRoute` appends *before* the endpoint's own parameters, so it runs
before body validation and before any handler opens a session. Verified
directly rather than assumed — `POST /api/v1/coa/` with a malformed header
answers **400**, not 422, with no database present.

That property is what turns a design claim into 281 executable assertions.

**What each matrix proves, precisely:**

- the malformed-header matrix proves the binding is *firing* on every route that
  declares one. A route that lost it would answer 500 or 503, both of which are
  distinguishable from the binding's 400 — so this is a real check, not a
  "something went wrong" assertion.
- the missing-entity matrix proves `enforce` semantics, not just parsing.
- the negative matrix proves the binding follows the **declaration** rather than
  applying globally. If a `tenant` route refused a malformed header, every route
  would be bound — which would hide the rows those routes exist to show.

The chat WebSocket is excluded from the HTTP matrices because a socket has no
status code; it is covered by `test_tenancy_context.py`
(`__entity_scope_bound__`) and `test_tenancy_trust_boundary.py`.

## 3. What the matrix cannot prove

It cannot prove **root isolation** — that entity B's rows are invisible to a
request scoped to entity A. That needs real rows in two entities and a database.
T6a does prove it once, end-to-end, on SQLite with a synthetic model; the matrix
does not generalise it, because the real handlers need Postgres-only constructs
(`gen_random_uuid()`, `JSONB`, the invitation CHECK).

So the gate sentence "zero leaks" is met in the sense of *zero unenforced
declarations*, and not yet in the sense of *zero reachable rows*. V10 states the
difference and the command that closes it.

## 4. What the matrix found — and the claim it disproved

T7 §5 asserted that `documents` was the **only** `tenant`-scoped surface over an
entity-scoped model. The matrix found a second:

**`GET /api/v1/entities/{entity_id}/tax-registrations`** takes the entity in the
**path**, queries `entity_tax_registrations` (which carries `entity_id`), and
declared `tenant`. It never leaked — its own predicate filtered correctly — but
it bound no scope, so `ENTITY_SCOPE_MODE=enforce` would have raised on its query
and 500'd the route.

**Fixed by declaration, not by exemption.** The binding now accepts a path
parameter named `entity_id` as a **third signal** alongside the header and the
query parameter, and all three must agree:

| Signals present | Outcome |
|---|---|
| one | that entity |
| several, agreeing | that entity |
| several, disagreeing | **400** (`more than one entity`) |

The route now declares `entity:required`, and T2's taxonomy records the
exception with the reason.

### What this says about static analysis

I tried to *compute* the surface list rather than assert it, with an AST scan.
It failed in both directions, which is worth recording so nobody tries it again
the same way:

- **Missed one.** `routes/documents.py` never imports `Document`; it reaches it
  through `DocumentService`. A direct-import scan found nothing there — it
  missed the exact surface it existed to find.
- **Over-flagged the other.** Extending the scan one hop into `src/services`
  and `src/models` flagged `src/index.py`, `routes/approvals.py` and four models
  in `routes/entities.py` that no tenant route touches.

The reason is structural: *where a query is written* is not *where the route
lives*, and deciding it needs a call graph. So the slice keeps what is checkable
without one:

- the non-entity axis is **counted** (`tenant` 20, `self` 11, `none` 1) — a new
  cross-entity route fails the build until someone reviews it;
- the two surfaces are **pinned individually** with their reasons;
- the complete enumeration is a **runtime** measurement (arm `log`, drain
  `violations()`) — V5's command, not a source scan.

A prose claim about coverage is worth exactly what the scan behind it is. This
slice's contribution is that the scan is now a run, not a sentence.

## 5. Acceptance

| Check | Result |
|---|---|
| Matrix cases executed | 281 route × assertion cases, all green |
| Entity-scoped HTTP routes covered | 127 of 127 |
| Non-entity HTTP routes covered (negative) | 32 of 32 |
| Full suite | 3489 passed, 27 failed — the same pre-existing Postgres failures, **zero new** |
| Manifest | regenerated, `OK (160 entries)`; one route's scope changed, recorded as a taxonomy override with its reason |

## 6. Not done here

- **Root isolation at scale** (V10) — needs Postgres.
- **The socket's entity and permission behaviour** under a live handshake — the
  binding is proven present, not exercised against a real client.
- **Cross-tenant** isolation, which is T6b's axis and needs two databases.
- **LLM context bleed** (`chat_memory` keyed by user+session, not entity) and
  **Formance `ledger_name` derivation** — still V7/V8, still open.

## 7. Provenance

- `TENANCY-ISOLATION.md` §5 — tests 3–4, which this implements in the form the
  build machine allows.
- `T2-route-declarations.md` — the manifest this slice generates from.
- `T6-tenant-context.md` — the binding; §2 records the path signal added here.
- `T7-trust-boundary.md` §5 — the claim this slice disproved.
- `../VERIFICATION-BACKLOG.md` V5, V9, V10.
