# CONTRACT-KEYS-5 — hardening and operations

Loop: loop-director. Feature: admin credential vault, iteration 5 of 5.
Branch: `cloud-main`. Repository: `/Users/johnpellew/agentic-accounting-v3`.
F1 (`33cdae1`), F2 (`037412a`), F3 (`a09f807`) and F4 (`b5432e8`) are committed.
This iteration hardens the write path, guards the proxy against cross-origin writes,
and documents the master-key operation. Deployment/E2E follows after this passes.

## Goal

- Per-actor write rate limit on credential create/rotate/revoke (429, `Retry-After`).
- Origin/Referer guard on every non-GET chat-ui credential proxy route.
- A standalone master-key generator and an operations document.
- Compose/env plumbing for `CREDENTIALS_MASTER_KEY`, `CREDENTIALS_MASTER_KEY_ID`,
  `CREDENTIAL_WRITE_LIMIT_PER_HOUR`, and `CHATUI_ALLOWED_ORIGINS`.

No schema migration, no new API route, no UI redesign.

## Boundaries

Allowed to modify:

- `api/src/services/credential_service.py` (rate limit only)
- `api/src/routes/credentials.py` (429 `Retry-After` header only)
- `chat-ui/server.py` (Origin guard only)
- `docker-compose.yml` (credential/rate-limit/origin env plumbing)
- `.env.example` (the same variables, documented; never read `.env`)

Allowed to create:

- `api/tests/unit/test_credentials_rate_limit.py`
- `chat-ui/tests/test_credentials_origin.py`
- `scripts/generate_credentials_key.py`
- `docs/loop/admin-keys/OPERATIONS.md`

Must NOT modify:

- models, cipher, catalog, migration 065, F1/F2/F3/F4 tests
- `api/src/index.py`, `api/src/middleware/auth.py`, validators, manifest/MCP docs
- `chat-ui/index.html`, existing chat-ui tests
- `docs/loop/admin-keys/PLAN.md` or this contract
- `.env` (contains real local values; never read or commit it)

No new API route, so the manifest/MCP/guard counts must not move.

## Rate limit (`credential_service.py`, `routes/credentials.py`)

Add:

```python
class CredentialRateLimited(CredentialError):
    status_code = 429
    # code "rate_limited"

def _write_limit_per_hour() -> int:
    # CREDENTIAL_WRITE_LIMIT_PER_HOUR, default 30, clamp 1..1000;
    # an invalid value falls back to 30 (do not fail open to unlimited)

async def _enforce_write_rate_limit(
    db: AsyncSession, *, actor_id: uuid.UUID | None
) -> None:
    # actor_id is None -> no limit (system/test callers)
    # count IntegrationCredentialAudit rows for this actor in the last hour;
    # >= limit -> raise CredentialRateLimited("rate_limited")
```

- Count only the actor's audit rows in `[now-1h, now]`; all actions count. This is a
  per-actor, per-tenant DB count; no new table and no Redis.
- Call it:
  - `create_credential`: after provider/name/field validation, before encryption/insert;
  - `rotate_credential`: after the active row is found and fields validated, before
    encryption/update;
  - `revoke_credential`: after the active row is found; an already-revoked idempotent
    return does **not** consume a slot.
- A refused write must insert no credential and no audit row; the count query is a read.
- The route error helper adds `headers={"Retry-After": "3600"}` for a 429. The detail
  remains `{"type": "rate_limited", "message": ...}`; no secret, no actor id.
- Do not rate-limit reads, lists or audit reads.
- No migration/index in this iteration; the audit table is small and the query is
  actor-filtered. Note the index opportunity in OPERATIONS.md.

Tests (`test_credentials_rate_limit.py`):

1. With `CREDENTIAL_WRITE_LIMIT_PER_HOUR=2`, two creates succeed and the third raises
   `CredentialRateLimited`; the DB has exactly 2 credentials and 2 audit rows.
2. A rotate and revoke count toward the limit; an idempotent second revoke does not.
3. `actor_id=None` is not limited.
4. The API route returns 429 with `Retry-After: 3600`, typed detail, no secret, and no
   third row.
5. Invalid env value falls back to 30; a value below 1 is clamped to 1.
6. Different actors have independent counts.

Use the `api` fixture from `tests/unit/credential_api_support.py` for the route test and
its `factory` for the service test. Monkeypatch the env per test.

## Origin guard (`chat-ui/server.py`)

Add:

```python
def _credential_origin_allowed(request: Request) -> bool:
    """Same-origin, or an explicit CHATUI_ALLOWED_ORIGINS entry."""
```

- For non-GET requests only. Read `Origin`; if absent, use `Referer`; if neither is
  present, allow (non-browser client). Parse with `urllib.parse.urlsplit`; use
  `scheme://netloc` only (ignore a path). A malformed value is refused.
- Allowed = the request's own origin (`request.url.scheme://request.url.netloc`) plus
  every comma-separated entry in `CHATUI_ALLOWED_ORIGINS` (trimmed, trailing slash
  removed). `Origin: null` is refused. No wildcard.
- In `_forward_credential`, for non-GET, check Origin **before** the sandbox check and
  return `JSONResponse(403, {"status": "error", "type": "origin_refused"})` without
  calling upstream.
- `_forward_credential` takes the `request`; pass it from all nine routes. GET is not
  origin-checked.
- Do not log the header values or body.

Tests (`test_credentials_origin.py`):

1. A user POST with `Origin: https://evil.test` -> 403 `origin_refused`, no upstream
   request.
2. `Origin: http://testserver` (TestClient same origin) -> forwards.
3. `CHATUI_ALLOWED_ORIGINS=https://app.example.test` and that Origin -> forwards.
4. Missing Origin/Referer -> forwards (non-browser clients).
5. A GET with an evil Origin -> still forwards (no state change).
6. `Origin: null` -> 403.
7. Sandbox + allowed Origin on a write -> 403 `sandbox_read_only` (origin passed).
8. The guard applies to all four entity write routes and all user/ create writes.

## Master-key generator and operations

`scripts/generate_credentials_key.py`:

- stdlib only (`base64`, `secrets`); prints exactly:
  ```
  CREDENTIALS_MASTER_KEY=<base64 of 32 bytes>
  CREDENTIALS_MASTER_KEY_ID=v1
  ```
- No file writes, no logging, no arguments needed. It must not print anything else.
- Verify by running it and base64-decoding the value to 32 bytes.

`docs/loop/admin-keys/OPERATIONS.md` must cover:

- generating a key and storing it in the deployment secret store;
- the two env vars and the 503 behaviour when absent/invalid;
- backing up the database and key separately (losing the key loses the ciphertext);
- write rate limit and how to change it;
- `CHATUI_ALLOWED_ORIGINS` for a reverse proxy, and the same-origin default;
- audit query (`integration_credential_audit`), soft revoke, rotation (replace the
  credential; master-key rotation is a future re-encryption runbook, not v1);
- incident runbook: revoke at the provider, revoke in the panel, audit, replace;
- no secrets in logs/tickets/screenshots;
- the staging deploy sequence (compose profile `ui`, migrate 065, set env, verify).

## Compose/env plumbing

`docker-compose.yml`:

- `accounting-api.environment`: add
  ```yaml
  CREDENTIALS_MASTER_KEY: ${CREDENTIALS_MASTER_KEY:-}
  CREDENTIALS_MASTER_KEY_ID: ${CREDENTIALS_MASTER_KEY_ID:-v1}
  CREDENTIAL_WRITE_LIMIT_PER_HOUR: ${CREDENTIAL_WRITE_LIMIT_PER_HOUR:-30}
  ```
- `chat-ui.environment`: add
  ```yaml
  CHATUI_ALLOWED_ORIGINS: ${CHATUI_ALLOWED_ORIGINS:-}
  ```

`.env.example`: add the same four variables with comments (empty key, `v1`, `30`,
empty allowlist). Never read `.env`.

No test needs Docker; the verifier can check the YAML statically.

## Verification commands

```bash
cd api
.venv/bin/python -m pytest tests/unit/test_credentials_rate_limit.py -q
.venv/bin/python -m pytest tests/unit/test_credentials_service.py \
  tests/unit/test_credentials_routes.py tests/unit/test_llm_credential.py -q
.venv/bin/python -m pytest -q                 # baseline 4136/27/50; zero new

cd ../chat-ui
../api/.venv/bin/python -m pytest tests/test_credentials_origin.py -q
../api/.venv/bin/python -m pytest -q          # baseline 258/1; zero new

cd ..
api/.venv/bin/python scripts/generate_credentials_key.py
# base64-decode the key to 32 bytes
git status --porcelain   # only the allowed files + this contract
```

Existing baselines:
- API: **4136 passed / 27 failed / 50 skipped** (27 pre-existing environment failures).
- chat-ui: **258 passed / 1 failed** (pre-existing `test_f56_inline_script_parses`).
Zero new failures in either suite.

## Definition of done

- Rate limit is per actor, durable via audit rows, 429 + Retry-After, no row/audit on
  refusal; tests cover create/rotate/revoke/idempotent revoke/actors.
- Origin guard refuses cross-origin writes before sandbox/upstream; same-origin and
  allowlisted origins pass; GET unaffected; tests cover all write families.
- Generator prints exactly the two lines and yields a 32-byte key.
- OPERATIONS.md is complete and contains no secret.
- Compose/env plumbing present; no API route/manifest change.
- API and chat-ui suites have zero new failures.

## Report schema (Generator)

```json
{
  "files_created": ["..."],
  "files_modified": ["..."],
  "tests_written": ["..."],
  "tests_passing": 0,
  "api_suite": {"passed": 0, "failed": 0, "new_failures": []},
  "chatui_suite": {"passed": 0, "failed": 0, "new_failures": []},
  "key_generator_bytes": 32,
  "known_limitations": ["..."],
  "summary": "..."
}
```
