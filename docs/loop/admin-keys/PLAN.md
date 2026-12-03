# Cloud admin panel + credential vault — plan

Status: approved design, not implemented. Branch: `cloud-main`.
Loop protocol: `loop-director` (per-feature contract, Generator + independent Verifier,
max 3 refinements, revert on failure, Katra work-log every iteration).

## 1. Goal

Give the cloud-hosted product an admin panel where:

- a **user** can store their own LLM provider key (DeepSeek, JEV), and
- an **owner/admin** can store the **company's** gateway keys (Stripe, Paddle,
  Lemon Squeezy) and ecommerce keys (Whop, Gumroad, Kajabi),

without the plaintext ever being readable back through the API, the UI, logs, or a
database dump. The vault is generic: adding a provider is a code change in one catalog,
not a schema migration.

## 2. What this is not

- Not a general-purpose secret manager, password manager, or OAuth token broker.
- Not an HSM/KMS integration in v1. The master key is supplied by the deployment's
  secret store (env var); the schema carries a key version so KMS/rotation can be added
  without rewriting rows.
- No payment-provider API calls, webhook ingestion, or OAuth flows in v1. The panel
  stores and resolves credentials; integration code consumes them later.
- No master-key rotation automation in v1. Rotation is an operational runbook.
- No cross-tenant sharing: each tenant database has its own credentials.

## 3. Threat model and invariants

Protected against:

1. **Database dump / backup leak** — every secret field is AES-256-GCM ciphertext.
   The master key is not in the database. A dump alone yields nothing.
2. **API read-back** — create/update accept secrets; every read returns metadata only
   (provider, name, fingerprint, configured field names, timestamps). There is no
   endpoint that returns a stored secret.
3. **Cross-user access** — a user-scope credential is visible only to its owner.
   Even an owner/admin cannot read another user's secret or metadata.
4. **Cross-entity access** — entity-scope credentials are bound to `X-Entity-Id`
   (or `entity_id` query) through the existing `entity:required` tenancy binding, and
   only owner/admin may manage them.
5. **Cross-tenant access** — tenant middleware selects the database before any query;
   no credential query can cross it.
6. **Accidental disclosure** — secrets never appear in logs, error messages, `repr`,
   audit rows, tests, or API responses. Field names may appear; values may not.
7. **Tampering** — GCM authentication plus an AAD that names the credential id,
   provider, scope and owner. Moving a ciphertext to another row or scope fails to
   decrypt.
8. **Fail-open on a broken key** — if a stored credential exists but cannot be
   decrypted (missing master key, wrong key version, tampered row), the caller fails
   closed; it does not silently fall back to the company key or env.

Out of scope for v1 (documented, not silently ignored): a compromised application
process can decrypt keys it is entitled to use; a malicious owner/admin can replace a
company key (audited, but they are the trust boundary); browser XSS on the chat origin
can act as the logged-in user (mitigations: HttpOnly cookie, no secret in DOM,
SameSite=Lax, CSP where available).

## 4. Data model

Two tables in each tenant database.

### `integration_credentials`

| column | type | notes |
|---|---|---|
| `id` | UUID PK | generated in Python before encryption (AAD binds it) |
| `provider_id` | varchar(64) | catalog id, e.g. `llm.deepseek` |
| `category` | varchar(32) | `llm`, `payments`, `ecommerce` (denormalised for listing) |
| `scope_type` | varchar(16) | `user` or `entity` |
| `user_id` | UUID FK users.id, nullable | set only for `user` scope |
| `entity_id` | UUID FK entities.id, nullable | set only for `entity` scope |
| `name` | varchar(100) | default `default`; allows several Stripe stores |
| `ciphertext` | bytea | AES-256-GCM output |
| `nonce` | bytea(12) | random per write |
| `key_version` | varchar(32) | e.g. `v1` |
| `fingerprint` | varchar(32) | first 16 hex of SHA-256(plaintext); display only |
| `field_names` | json | sorted names of the encrypted fields (no values) |
| `status` | varchar(16) | `active` or `revoked` |
| `created_by` | UUID FK users.id | actor |
| `created_at`, `updated_at`, `rotated_at`, `last_used_at` | timestamptz | `rotated_at`/`last_used_at` nullable |

Constraints:

- `scope_type IN ('user','entity')`; `status IN ('active','revoked')`.
- exactly one owner column is set:
  `(scope_type='user' AND user_id IS NOT NULL AND entity_id IS NULL) OR
   (scope_type='entity' AND entity_id IS NOT NULL AND user_id IS NULL)`.
- partial unique indexes (active rows only):
  `(provider_id, user_id, name)` for user scope,
  `(provider_id, entity_id, name)` for entity scope.
- lookup indexes on `(user_id, provider_id)` and `(entity_id, provider_id)`.

Revocation is soft: `status='revoked'`. The row stays for audit and the unique index
allows a new active row with the same name (rotation after compromise).

### `integration_credential_audit`

`id`, `credential_id` FK, `actor_user_id` FK, `action` (`created|rotated|revoked`),
`provider_id`, `scope_type`, `name`, `detail` JSON (field names only), `created_at`.
No ciphertext, nonce, fingerprint or secret value.

## 5. Cryptography

- AES-256-GCM via `cryptography.hazmat.primitives.ciphers.aead.AESGCM`.
- Master key: `CREDENTIALS_MASTER_KEY`, base64 of exactly 32 random bytes.
  `CREDENTIALS_MASTER_KEY_ID` defaults to `v1`. Missing/invalid key => vault
  unavailable (HTTP 503), never plaintext and never a default key.
- Per-write 12-byte random nonce; never reused.
- AAD is canonical JSON of
  `{credential_id, provider_id, scope_type, owner_id, key_version}`. It is rebuilt on
  decrypt; moving a row or changing its scope fails authentication.
- Plaintext is canonical JSON of the provider's field map (`sort_keys`, compact).
- `fingerprint = sha256(plaintext).hexdigest()[:16]`, stored for "is this the same
  key?" display; it is not reversible and is not a secret.
- Error messages name the class of failure (`missing_master_key`, `wrong_key_version`,
  `authentication_failed`), never the key or plaintext.

## 6. Provider catalog (v1)

The catalog is code (`api/src/services/credential_catalog.py`), not a table. Adding a
provider is one `ProviderSpec` entry plus tests; no migration.

| id | label | category | allowed scopes | fields (required / optional) | env fallback |
|---|---|---|---|---|---|
| `llm.deepseek` | DeepSeek | llm | user, entity | `api_key` / `base_url` | `LLM_API_KEY` |
| `llm.jev` | JEV | llm | user, entity | `api_key` / `base_url` | `JEV_API_KEY` |
| `payments.stripe` | Stripe | payments | entity | `secret_key` / `webhook_secret` | none |
| `payments.paddle` | Paddle | payments | entity | `api_key` / `webhook_secret` | none |
| `payments.lemonsqueezy` | Lemon Squeezy | payments | entity | `api_key` / `webhook_secret` | none |
| `ecommerce.whop` | Whop | ecommerce | entity | `api_key` / `company_id`, `webhook_secret` | none |
| `ecommerce.gumroad` | Gumroad | ecommerce | entity | `access_token` | none |
| `ecommerce.kajabi` | Kajabi | ecommerce | entity | `api_key` / `webhook_secret` | none |

Rules:

- Unknown provider, unknown field, empty required field, non-string value, or a scope
  the provider does not allow => 422 with a message naming the field/provider, never
  echoing the value.
- Values are length-bounded (4096 chars each, 16 KiB plaintext total) to keep a
  credential a credential, not a file store.
- LLM providers are the only ones allowed at user scope. Payment/ecommerce keys are
  company-level only; a user cannot attach their personal Stripe key to the company.
- Env fallback is metadata for the resolver, not a stored credential. Payment/ecommerce
  have no env fallback: the company must configure them in the panel.

## 7. Scopes, roles and precedence

- `user` scope: owner is `user_id`; any authenticated user may create/list/rotate/revoke
  **their own**. The service enforces `owner_id == actor`; an admin has no override.
- `entity` scope: owner is `entity_id`; routes use `scope="entity:required"` and
  `require_role("owner","admin")`. The existing tenancy model is tenant-wide roles, so
  any owner/admin in the tenant may manage any entity's keys, exactly as they manage
  that entity's other settings. Non-admin roles get 403.
- A credential's provider must allow the scope; this is checked by the service, not only
  the route.
- Runtime precedence for LLM providers:
  1. active `user` credential for the acting user (name `default`),
  2. active `entity` credential for the selected entity (name `default`),
  3. deployment env fallback (only where the catalog names one),
  4. empty/unconfigured.
  If step 1 finds a row but decryption fails, stop with an error; do not fall through.
- Payment/ecommerce resolution is entity-only and has no env fallback.

## 8. API surface

All under `/api/v1/admin/credentials`, authenticated. `module="credentials"` is added to
`MODULE_PERMISSIONS` with read/write open to every authenticated role; entity routes add
their own owner/admin guard, and user routes are self-only in the service.

```
GET    /providers                       catalog (no secrets)
GET    /user                            list my credentials (metadata)
POST   /user                            create my credential
PUT    /user/{credential_id}            rotate my credential (full field replacement)
DELETE /user/{credential_id}            revoke my credential
GET    /entity?entity_id=...            list company credentials (owner/admin)
POST   /entity?entity_id=...            create company credential (owner/admin)
PUT    /entity/{credential_id}?...      rotate company credential (owner/admin)
DELETE /entity/{credential_id}?...      revoke company credential (owner/admin)
GET    /audit?scope=user|entity&...     audit trail (self or owner/admin)
```

Write bodies: `{provider_id, name, fields: {...}}` for create;
`{fields: {...}, name?: ...}` for rotate. Lists return metadata only. `DELETE` returns
the revoked metadata (idempotent). Status codes: 201 create, 200 read/rotate/revoke,
401 unauthenticated, 403 wrong role/owner, 404 unknown or other owner's id, 409 active
duplicate name, 422 validation, 503 vault unavailable.

Entity routes carry `@isolated(auth="authenticated", scope="entity:required",
module="credentials", access="read|write")`; user routes use `scope="self"`.

## 9. UI (chat-ui)

A new **API keys** modal in `chat-ui/index.html`, opened from a topbar button:

- Scope tabs: **My keys** (everyone) and **Company keys** (owner/admin only; hidden or
  disabled based on `/api/session` user role).
- Provider cards grouped by category. Each shows configured/not, fingerprint,
  `last updated`, and Add / Rotate / Revoke.
- Add/rotate form: provider select, name (default `default`), dynamically rendered
  fields, all `type=password`, `autocomplete=off`, `spellcheck=false`.
- The secret input is cleared after save; the panel then shows only the new fingerprint.
  No secret is ever written to `localStorage`, a URL, or a log.
- Errors are typed and human-readable (`vault_unavailable`, `forbidden`,
  `duplicate_name`, `validation`).
- `chat-ui/server.py` proxies the exact credential paths with the session bearer and the
  caller's `entity_id`; write methods are refused while `SANDBOX_MODE=1` with the
  existing `sandbox_read_only` response. The proxy only forwards the credential prefix,
  never an arbitrary upstream path.

## 10. Runtime use (the point of storing the key)

`llm_config.get_api_key()` is the single LLM key getter for the orchestrator and router.
F3 adds a request-scoped override:

- a dependency on LLM-bearing routes resolves the effective credential (user > entity >
  env) and installs it in a `ContextVar` for the request;
- `llm_config.get_api_key()` returns the override when set, otherwise today's env/config;
- the `finally` resets the token;
- `key_source()` reports `user`, `entity`, `env` or `none` for status displays, never
  the key.

JEV gets the same resolver API; its call site is a later integration. DeepSeek is the
model the chat actually uses today.

## 11. Atomic features (loop order)

**F1 — Store core (this iteration).** Model + migration 065 + cipher + catalog +
service + unit tests. No HTTP, no UI, no `llm_config` changes.

**F2 — Admin API.** Validators, router, `credentials` permission row, registration,
RBAC/scope enforcement, audit endpoints, API tests, sandbox guard.

**F3 — Resolution and runtime wiring.** `resolve_llm_key` with user > entity > env,
fail-closed decryption, `llm_config` request-scoped override, dependency on
chat/orchestrator LLM routes, `key_source`, tests. Optional DeepSeek validation call
(no key echo) if it can be done without a network dependency in tests.

**F4 — Admin UI.** chat-ui proxy + API keys modal, role gating, masked state, add/
rotate/revoke, error states, chat-ui tests.

**F5 — Hardening and deployment.** Write rate limit (audit-row based, no new infra),
Origin/CSRF guard on proxy writes, master-key ops docs + generator script, fresh-DB
migration proof, staging deploy on `johnpellew`, end-to-end create/rotate/revoke/resolve
proof, full suite, work-log/checkpoint.

Each feature gets its own `CONTRACT-KEYS-N.md`; no feature starts until the previous one
is PASS and committed.

## 12. Test strategy

- Unit: cipher round-trip/tamper/AAD/missing key; catalog validation; service
  create/list/rotate/revoke/resolve/precedence/ownership/audit.
- API: ASGI client, dependency-overridden DB, real auth dependency overrides for roles;
  assert no secret in any response, 403/404 for cross-user/entity, duplicate conflict,
  vault unavailable 503.
- UI: chat-ui TestClient with mocked upstream; session required, proxy path/method/
  query forwarding, sandbox write refusal, role-based tab visibility.
- Regression: full `api` suite before/after each feature; baseline on `cloud-main` is
  recorded in the work-log. The 27 standing failures are pre-existing and must not grow.
- E2E (F5): real Postgres migration 065, create a user key and a company key, resolve
  user > entity, rotate, revoke, confirm ciphertext only in the DB, confirm no plaintext
  in API responses or container logs.

## 13. Operations

- Generate a key:
  `.venv/bin/python -c "from src.services.credential_cipher import generate_master_key; print(generate_master_key())"`
- Store it in the deployment secret store as `CREDENTIALS_MASTER_KEY`; set
  `CREDENTIALS_MASTER_KEY_ID=v1`. Never commit it, never put it in a compose file.
- Back up the database and the master key separately. Losing the key means the
  ciphertext is unrecoverable; that is the design, not an accident.
- Compromise runbook: revoke the key at the provider, revoke the row in the panel,
  create a replacement, audit the `integration_credential_audit` rows. Master-key
  rotation (new id + re-encrypt) is a documented follow-up, not v1.
- Missing master key: read/list still work (metadata is not encrypted); create/rotate/
  resolve return 503 `vault_unavailable`. The panel shows "vault not configured".

## 14. Repository / delivery notes

- Work happens on `cloud-main`. The working tree currently has `cloud-main` ahead of
  `cloud/main` by the docs commit `4263e7a`; the iMac cannot push the HTTPS `cloud`
  remote (no credential). Push path: bundle -> `thebrick` -> its cloud clone with
  `~/.ssh/id_ed25519_ledgercloud`.
- `origin` is the self-hosted remote; do not push cloud work there.
- The staging lab is the Linux box `johnpellew` (`~/ledger-lab`, API loopback 18000).
  F5 deploys there; F1-F4 are local + CI-style tests only.
- The upstream self-hosted cherry-pick `09b0887` is pushed and verified
  (`origin/sandbox/live-sandbox`).
