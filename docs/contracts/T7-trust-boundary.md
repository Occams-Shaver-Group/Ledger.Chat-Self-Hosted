# T7 — Trust boundary

**Status:** delivered for the items that were holes. One item (JWT refresh) is
**deferred with a reason**, one (socket attribution) remains open, and arming
`enforce` is now known to be **blocked** by a specific surface — see §5.

## 1. What this slice is for

Every earlier slice decided *who may do what inside the tenant*. This one
decides what the tenant boundary itself rests on: the credential that opens it,
the browser rules around it, and the two routes where a declaration was not
enforced.

The theme is the programme's recurring one: **a control that is declared or
assumed but never executed**. All three holes below had that shape.

## 2. Login throttling — the password endpoint had no ceiling

`POST /auth/login` accepted unlimited attempts. Invite tokens deliberately have
no limit (T5b: 256 bits of randomness makes guessing infeasible, and a throttle
there is only a denial-of-service lever). A **password** is the opposite: chosen
by a human, reused across sites, and attackable from a leaked list at scale. The
two endpoints need opposite answers.

**Two keys, and both must pass:**

| Key | Catches |
|---|---|
| `pair:` (client, email) | ten wrong guesses at one account |
| `ip:` (client) | credential stuffing — one password against many accounts |

Neither alone works. Keying on the email alone lets an attacker lock a victim
out by failing against their address from anywhere. Keying on the IP alone lets
a botnet spread its attempts across addresses. The per-pair counter never sees
stuffing, because every pair is new; the per-client counter never sees a
targeted guess at one account, because the client has only one failure.

Only **failures** are counted and a success clears the **pair** key only — a
success proves this client knows this password, which says nothing about the
other accounts it is trying.

A failure against an unknown address is recorded identically, so the throttle is
not an account-existence oracle.

The table is capped and LRU-evicted, with at most `max_failures` timestamps per
key. The attacker chooses the email, therefore the key — the same lesson as the
entity-scope evidence bucket.

**`X-Forwarded-For` is not trusted by default.** Honouring it unconditionally
would let an attacker rotate the key with a header and defeat the limit entirely;
it is read only when `TRUST_PROXY_HEADERS=1` declares a rewriting proxy. This is
T6b's `Host` decision applied to the same class of header.

Knobs: `LOGIN_THROTTLE_ENABLED`, `LOGIN_THROTTLE_MAX_FAILURES` (default 10),
`LOGIN_THROTTLE_WINDOW_SECONDS` (default 900). An unparseable limit is a
`ValueError`, not a silent default.

**Honest limit:** per worker, not global. Four uvicorn workers give four times
the attempts. A shared counter needs Redis; the limit is a brake, and the
`Retry-After` number is honest about the single-worker case only. It is also
not a lockout — a restart forgets every counter, which is acceptable for a brake
and would be unacceptable for a lockout. That is *why* it is not a lockout.

## 3. CORS — `*` with credentials is not "open"

The app shipped `allow_origins=["*"]` with `allow_credentials=True`. A browser
refuses to send credentials to a wildcard origin, so Starlette **echoes the
caller's own Origin** and adds `Access-Control-Allow-Credentials: true` — which
is exactly what the wildcard was meant to prevent: any website may make a
credentialed cross-origin request and read the response.

The blast radius was small because this API authenticates with a bearer token in
a header, not a cookie, so there is no ambient credential to attach. It is fixed
anyway: that margin is a coincidence of today's auth scheme rather than a
decision, and the first session cookie would make the hole live and silent.

| `CORS_ORIGINS` | Origins | Credentials |
|---|---|---|
| unset | `["*"]` | **false** |
| comma-separated list | exactly those | true |

Asserted against the middleware the app actually installs, not against the
helper — a helper agreeing with itself would prove nothing.

## 4. The chat socket's declared permission

`WS /api/v1/ws/chat/{session_id}` declares `module="chat", access="read"` and
`auth="public"`. `PermissionRoute` is an `APIRoute`; a WebSocket route is a
different class and receives none of its dependencies — so the declaration was
in the manifest and checked nowhere. T6a found this while binding the entity
scope and fixed the scope half; this fixes the permission half.

`_websocket_permitted` mirrors `permission_mode()` exactly: `off` adds nothing,
`log` records a would-be denial through the **same** bucket as the HTTP path
(`record_would_be_denial` — one recorder, one list), and `enforce` closes the
socket with 4403.

**It refuses nobody today**, and that is asserted rather than implied: `chat`
read is `viewer`, the lowest role, so every real role passes. The value is that
the declaration is no longer a lie and that raising the required level later
will actually take effect. A role the matrix does not know *is* refused, so the
check fails closed rather than passing because the level is low.

**Still open:** the socket installs **no attribution actor**, for the same
structural reason (`request_actor` is a dependency `PermissionRoute` would have
added). Consequences: rows the chat path creates get `created_by = NULL`, and
`ATTRIBUTION_MODE=log` records a violation each time. It fails into the log, not
into corruption, which is why it is a recorded gap rather than a blocker.

## 5. `enforce` is blocked, and now we know by what

`docs/VERIFICATION-BACKLOG.md` V5 said arming `ENTITY_SCOPE_MODE=enforce` needs
a clean `violations()` under real traffic. This slice found a concrete reason it
cannot be clean yet:

`Document` **is** `EntityScoped`, but all six document routes declare
`scope="tenant"`, so no entity is bound, and `DocumentService.list_documents`
issues `select(Document)` with **no entity predicate at all**. Under `enforce`
those statements raise `UnscopedQuery` — every document list, upload and fetch
would 500.

**Decision: documents stay tenant-wide, deliberately.** A document is uploaded
*before* anyone knows which company it belongs to; the `reviewed` status is the
assignment step. Filtering the list by entity would hide exactly the unattributed
uploads the reviewer needs to see. This is a product decision, not an oversight,
and it is consistent with tenant-wide roles (G3): the entity axis is a
correctness boundary, and here correctness means "show me everything awaiting
assignment".

**The consequence must be honoured:** `enforce` cannot be armed until every
tenant-scoped route over an `EntityScoped` model is either resolved or exempted.

**Correction (T8).** §5 originally said "documents is currently the only one".
That was wrong, and it was wrong in the way that matters: it was a coverage
claim with no scan behind it. The T8 matrix found a second surface —
`GET /entities/{entity_id}/tax-registrations`, which takes the entity in the
**path**, filtered correctly with its own predicate, and therefore never leaked
— but bound no scope, so `enforce` would have raised on its query. It is fixed
by declaration rather than exempted: the binding now accepts a path parameter
named `entity_id` as a third signal, and the route declares `entity:required`.
See `T8-adversarial-matrix.md` §4.

The honest residue: **documents is now the only *known* surface, established by
reading the service**, not by a complete static scan. Static reachability turned
out to be unreliable in both directions (it misses a model reached through a
service and over-flags a module that imports a model another route uses), so the
complete enumeration is a **runtime** measurement — arm `log`, drain
`violations()` — not a source scan.

## 6. Deferred: JWT refresh

`ACCESS_TOKEN_TTL` is 900 s and there is no refresh token, so a user re-enters
their password every 15 minutes.

**Deferred deliberately, not forgotten.** A correct refresh needs its own
credential: a refresh token with rotation and revocation, which means a table, a
migration, and a revocation story — a slice, not a patch. The cheap alternative
(sliding renewal of the access token on a valid one) is worse than nothing: it
lets a stolen token live forever, which is the property expiry exists to deny.

Recorded as G7 in the backlog.

## 7. Acceptance

| Check | Result |
|---|---|
| Full suite | 3463 passed, 27 failed — the same pre-existing Postgres-availability failures, **zero new** |
| New tests | 23 in `test_tenancy_trust_boundary.py` |
| Login 429 | asserted against the shipping route, not a helper |
| CORS pairing | asserted on the installed `CORSMiddleware` options |
| Socket permission | every real role passes (documented no-op); unknown role refused; log records; off is silent |
| Throttle isolation | suite-wide run shows the process-wide counter does not leak between tests |

## 8. Not done here

- **T8** — the adversarial matrix. §5's claim ("documents is the only one") is
  the thing that matrix should prove rather than assert.
- **Socket attribution** (§4).
- **JWT refresh** (§6, G7).
- **Password strength and reuse** — a login throttle limits guessing; it says
  nothing about the password chosen.
- **Account lockout** — deliberately absent: an attacker who can lock accounts
  has a denial-of-service lever, and the 429 already slows guessing.

## 9. Provenance

- `TENANCY-ISOLATION.md` §7 — the companion proofs, of which this covers the
  trust-boundary half only.
- `T5b-invites.md` — the reasoning for *not* throttling 256-bit tokens, which
  this slice inverts for passwords.
- `T6-tenant-context.md` §5 — the entity-scope half of the socket gap.
- `../VERIFICATION-BACKLOG.md` — V5, now qualified by §5; G2 and G7.
