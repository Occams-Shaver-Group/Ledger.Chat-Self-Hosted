# CONTRACT-KEYS-3 — key resolution and runtime wiring

Loop: loop-director. Feature: admin credential vault, iteration 3 of 5.
Branch: `cloud-main`. Repository: `/Users/johnpellew/agentic-accounting-v3`.
F1 (`33cdae1`) and F2 (`037412a`) are committed. The store and admin API exist and pass
4112 tests (27 pre-existing failures). This iteration makes a stored key actually used by
the LLM calls, with the precedence user > entity > existing config.

## Goal

Add a request-scoped LLM credential resolver and wire it around the LLM-bearing service
calls:

- a user-scope credential for the acting user wins;
- otherwise the entity-scope credential for the request's entity;
- otherwise today's `llm_config` key (env/file/settings) is unchanged;
- a stored credential that cannot be decrypted fails closed with 503, never silently
  falls back;
- in Katra-vault mode the process still never holds the key: stored credentials are not
  decrypted or used.

No new HTTP routes; no UI; no schema migration.

## Boundaries

Allowed to create:

- `api/src/services/llm_credential.py`
- `api/tests/unit/test_llm_credential.py`
- `api/tests/unit/test_llm_credential_routes.py`

Allowed to modify:

- `api/src/services/llm_config.py`
- `api/src/services/credential_service.py` (only `resolve_credential`'s **user-scope**
  lookup, as described below; no other behaviour)
- `api/src/routes/chat.py` (only the `chat_message` handler; imports/signature/wrapping)
- `api/src/routes/orchestrator.py` (only the `message` and `document` handlers;
  imports/wrapping)

Must NOT modify:

- `api/src/models/*`, `api/src/services/credential_cipher.py`,
  `api/src/services/credential_catalog.py`, migration 065
- `api/src/routes/credentials.py`, `api/src/validators/credential.py` (F2)
- `api/src/index.py`, `api/src/middleware/auth.py` (no routes, no permission row)
- `chat-ui/*`, `tests/fixtures/route_manifest.json`, any tenancy manifest/guard test
- `scripts/gen_mcp_docs.py`, `MCP_DOCUMENTATION.md` (no route count changes)
- `docs/loop/admin-keys/PLAN.md` or this contract

Do not add a dependency to a route decorator if it changes the route manifest; wire the
context manager inside the handler instead. Do not modify `llm_vault.py`.

## Critical tenancy coupling (must be fixed and tested)

`IntegrationCredential` has an `entity_id` column. Under `ENTITY_SCOPE_MODE=enforce`, the
T3 `do_orm_execute` listener injects `entity_id = <bound>` into every ORM SELECT that
touches the model. A **user-scope** row has `entity_id IS NULL`, so the existing ORM
`_find_active(... scope_type="user" ...)` lookup in `resolve_credential` returns no row
whenever an entity is bound. The chat route is entity-scoped, so the user's key would
silently disappear.

Fix it only in the user-scope branch of `resolve_credential`:

- Query the `IntegrationCredential.__table__` with a Core `select(table).where(...)`
  (`provider_id`, `scope_type == "user"`, `user_id == user_id`, `name`, `status ==
  "active"`). Core table selects carry no ORM entity and therefore bypass the listener;
  this is the documented escape hatch in `scope_enforcement.py`.
- The query is pinned to the caller's `user_id`, so bypassing the entity filter does not
  widen access: user-scope credentials are deliberately not entity-scoped.
- Use `.mappings().first()`; the mapping supports attribute access, so the existing
  `_decrypt_row` can take it.
- Leave the entity-scope branch as the ORM query. Under `enforce` it must remain filtered
  by the bound entity; do not bypass it.
- Add a comment saying exactly why the user branch is Core and the entity branch is ORM.
- Do not change `create/list/rotate/revoke`, audit, or any other F1/F2 behaviour.

Tests must prove this with `ENTITY_SCOPE_MODE=enforce` and a bound entity: create a user
row (`entity_id NULL`) and an entity row; `resolve_credential(user_id=..., entity_id=...)`
returns the user row (source `"user"`). Without the fix the user row is invisible and the
test fails.

## `llm_config.py` request-scoped override

Add a ContextVar override that is invisible until set and always reset:

```python
from contextvars import ContextVar, Token

_request_api_key: ContextVar[str | None] = ContextVar("llm_request_api_key", default=None)
_request_key_source: ContextVar[str] = ContextVar("llm_request_key_source", default="")

@dataclass(frozen=True)
class RequestKeyTokens:
    key: Token
    source: Token

def set_request_api_key(key: str, source: str) -> RequestKeyTokens: ...
def reset_request_api_key(tokens: RequestKeyTokens) -> None: ...
def request_key_source() -> str: ...
```

- `get_api_key()`: in vault mode return `""` exactly as today; if the override is not
  `None`, return it; otherwise today's `_config["api_key"]`.
- `set_request_api_key` sets both ContextVars; `reset` resets in reverse order. Do not
  cache a token globally.
- `request_key_source()`: `"katra-vault"` in vault mode; the override source
  (`"user"`/`"entity"`) when set; otherwise `"config"` if `_config["api_key"]` is non-empty,
  else `"none"`.
- `key_source()` stays unchanged for deployment-level callers.
- No logging of `key` or the override; a `repr` of `RequestKeyTokens` must not contain a
  secret (tokens are opaque, but do not add fields).
- Existing `update_config`, `get_config`, file persistence and vault semantics must not
  change; existing `llm_config` tests must pass.

## `llm_credential.py`

```python
@dataclass(frozen=True)
class ResolvedLlmCredential:
    credential_id: uuid.UUID
    provider_id: str
    scope_type: str       # "user" | "entity"
    name: str
    fields: dict[str, str]
    source: str            # "user" | "entity"

    @property
    def api_key(self) -> str: ...

async def resolve_llm_credential(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    entity_id: uuid.UUID | None,
    provider_id: str | None = None,
    name: str = "default",
) -> ResolvedLlmCredential | None: ...

@asynccontextmanager
async def use_llm_credential(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    entity_id: uuid.UUID | None,
    provider_id: str | None = None,
) -> AsyncIterator[None]: ...
```

- `provider_id` defaults to `os.getenv("LLM_CREDENTIAL_PROVIDER", "llm.deepseek")`.
  Validate it through `credential_catalog.get_provider`; a non-LLM or unknown provider is
  a configuration error (503, type `llm_credential_configuration`), never a silent
  fallback. JEV is supported by passing `"llm.jev"`; no JEV call site is required.
- `resolve_llm_credential` calls `credential_service.resolve_credential(...)`; returns
  `None` when no row exists; maps `CredentialUnavailable` to a 503 `vault_unavailable`
  (fail closed). It must not read env or `llm_config` itself.
- `use_llm_credential`:
  - if `llm_vault.vault_enabled()`: yield without touching the DB or decrypting anything;
  - else resolve; if `None`, yield (today's config remains the fallback);
  - if a row is found, require a non-empty `api_key` (503 if missing); set the override
    with its source; `yield`; reset in `finally`.
  - A stored row that fails to decrypt raises `HTTPException(503,
    detail={"type": "vault_unavailable", "message": "The stored credential could not be
    opened."})`; do not fall back to the entity row or config.
  - Never log fields or the key. Its `ResolvedLlmCredential` repr must not render `fields`
    (use a redacted custom `__repr__`; this exact defect was found in F1).
- `use_llm_credential` must be safe to nest; each call sets and resets its own token pair.

## Route wiring (exact)

`api/src/routes/chat.py` — `chat_message` only:

- Add `request: Request` and `db: AsyncSession = Depends(get_db)` parameters (import
  `Request` from fastapi; `get_db`/`AsyncSession`).
- Resolve the entity signal with `resolve_entity_id(request, required=False)` (import from
  `src.tenancy.context`); this is the standard `X-Entity-Id`/`?entity_id=` signal and
  does not depend on `ENTITY_SCOPE_MODE` being on.
- Wrap the existing `try: result = await _chat_service.process_message(...)` **inside**
  the context manager, so a helper 503 propagates as 503 and is not caught by the broad
  `except Exception`:

```python
async with use_llm_credential(db, user_id=current_user.id, entity_id=entity_id):
    try:
        result = await _chat_service.process_message(...)
    except HTTPException:
        raise
    except Exception as exc:
        ...
```

- Do not change the WebSocket path in this iteration; note it as a known limitation.

`api/src/routes/orchestrator.py` — `message` and `document` only:

- `message`: after `scope_id` is resolved and before `_message_response(...)`, wrap the
  call:
  ```python
  async with use_llm_credential(db, user_id=current_user.id, entity_id=scope_id):
      response = await _message_response(data, db, scope_id)
  ```
- `document`: after `scope_id` is resolved and around the `orchestrate_document(...)`
  call, wrap the same way with `user_id=current_user.id, entity_id=scope_id`.
- Do not change `_resolve_scope`, the audit response, approve/reject/pending, or any
  other route. The context covers the screening/advice/orchestrate LLM calls.
- If the helper raises 503, let it propagate. Do not catch it into a generic 500.

## Tests

`test_llm_credential.py` — at least:

1. `resolve_llm_credential` returns a user row over an entity row; entity when no user;
   `None` when neither; JEV provider works.
2. **Under `ENTITY_SCOPE_MODE=enforce` and `entity_scope(entity_id)`, the user row still
   resolves while an entity row also exists** (the coupling above). Also assert the
   entity branch remains filtered when the bound entity differs.
3. A tampered user row raises `CredentialUnavailable` and does not return the entity row.
4. Missing/invalid master key raises `CredentialUnavailable`/503; no plaintext fallback.
5. `use_llm_credential` sets `llm_config.get_api_key()` to the stored key and
   `request_key_source()` to the source; after the context, both are restored to the
   original. Test nested contexts.
6. No row -> no override; vault mode -> no override, source `katra-vault`.
7. `repr(ResolvedLlmCredential)` does not contain the secret; error messages do not.

`test_llm_credential_routes.py` — at least:

1. Use `tests/unit/credential_api_support.py`'s `api` fixture and SQLite store. Create a
   user DeepSeek key; monkeypatch `src.routes.chat._chat_service.process_message` to
   capture `llm_config.get_api_key()` and return a minimal valid result. POST
   `/api/v1/chat/message` with `X-Entity-Id`; assert 200, the captured key is the user
   key, and after the request `llm_config.get_api_key()` is the config value (reset).
2. Entity fallback: no user key, an entity key; the captured key is the entity key.
3. No stored key: the captured key is the existing config value.
4. A tampered user key -> 503, not 502; response has no key; the config value is not used.
5. The response body contains no secret substring.
6. Optionally, a direct source-level assertion that the orchestrator handlers contain the
   `async with use_llm_credential` wrapper is not a substitute for the chat integration
   test; prefer an actual call if practical, otherwise leave the orchestrator proof to
   the verifier's code inspection.

Do not use a network. Do not print a real secret. Use `sk-test-...` values and the
`assert_no_secret` helper if convenient.

## Verification commands

```bash
cd api
.venv/bin/python -m pytest tests/unit/test_llm_credential.py \
  tests/unit/test_llm_credential_routes.py -q
.venv/bin/python -m pytest tests/unit/test_credential_service.py \
  tests/unit/test_credentials_routes.py -q
.venv/bin/python -m pytest -q                 # full suite
.venv/bin/python -m alembic heads             # still 065
.venv/bin/python scripts/isolation_manifest.py --check --manifest tests/fixtures/route_manifest.json
```

Baseline: **4112 passed / 27 failed / 50 skipped** on `cloud-main` at F2 commit `037412a`.
No new routes, so the manifest and MCP counts must not move. The verifier runs the full
suite independently.

## Definition of done

- A stored user key overrides entity/config on the chat and orchestrator REST paths;
  entity wins over config; config remains the fallback.
- The entity-enforce user-row test passes; the entity branch remains entity-filtered.
- Broken stored credentials fail closed with 503; no secret in any response/log/repr.
- Context override is reset after the request; no cross-request leak.
- Vault mode is unchanged (process still holds no key).
- Full suite has zero new failures; no forbidden file changed; no route/manifest count
  changes.

## Report schema (Generator)

```json
{
  "files_created": ["..."],
  "files_modified": ["..."],
  "tests_written": ["..."],
  "tests_passing": 0,
  "full_suite": {"passed": 0, "failed": 0, "new_failures": []},
  "alembic_head": "065",
  "known_limitations": ["..."],
  "summary": "..."
}
```
