# CONTRACT-KEYS-6 — WebSocket chat uses stored keys

Loop: loop-director. Follow-up B to the credential vault. Branch: `cloud-main`.
Repository: `/Users/johnpellew/agentic-accounting-v3`. Base commit: `b0928f1`
(F1-F5, 4146 passed / 27 pre-existing failed / 50 skipped).

## Goal

The WebSocket chat path (`/api/v1/ws/chat/{session_id}`) must use the same effective
credential as REST chat: stored user key → stored entity key → existing `llm_config`
key, with the same fail-closed behaviour and the same request-scoped reset. No new
route, no schema change.

## Boundaries

Allowed to modify:

- `api/src/routes/chat.py` (WS handler and one private async context manager only)
- `api/tests/integration/test_chat_ws.py` (add the WebSocket proof and stub the new
  DB-backed context for the existing no-Postgres WS tests)

Must NOT modify:

- `llm_config.py`, `llm_credential.py`, `credential_service.py`, models, cipher,
  catalog, migration 065
- any REST route, validator, middleware, index, manifest, MCP docs, chat-ui
- `docs/loop/admin-keys/PLAN.md` or this contract

No new route, so the manifest/MCP/guard counts and alembic head 065 must not move.

## Implementation

In `api/src/routes/chat.py`, add a private async context manager near the WS handler:

```python
@asynccontextmanager
async def _ws_llm_context(user, websocket):
    """One DB session for this message, one request-scoped key, always reset."""
```

- Entity id: `current_entity_scope.get()` first (set by `websocket_entity_scope` when
  the mode is not `off`); if `None`, fall back to
  `resolve_entity_id(websocket, required=False)`. A malformed/ambiguous signal may
  raise `HTTPException`; treat it as no entity (the user-level key still resolves) or
  close 4400, but do not crash the socket.
- Open exactly one session from `get_db()`:
  ```python
  gen = get_db()
  db = await anext(gen)
  try:
      async with use_llm_credential(db, user_id=user.id, entity_id=entity_id):
          yield
  finally:
      await gen.aclose()
  ```
- Wrap the `_chat_service.process_message(...)` call for **each** incoming message, not
  the whole socket, so a rotate between messages takes effect and the key does not
  outlive the message. The existing timeout/cancel handling stays.
- A helper `HTTPException` (503 vault unavailable / configuration) must be caught before
  the generic `except Exception` and send a typed WS error, e.g.
  `{"type":"error","content":"Credential vault unavailable; ask an owner to check the key."}`
  Do not turn it into a 502/500 and do not fall back to config.
- `use_llm_credential` already handles vault mode, no stored row, missing key and
  decrypt failure; do not duplicate that logic. No secret in the socket payload.
- Do not change the handshake/auth/permission gate or the REST `chat_message` path.

## Tests (`tests/integration/test_chat_ws.py`)

The existing WS suite has no Postgres. Add a module-level autouse fixture that patches
`src.routes.chat._ws_llm_context` with a no-op async context manager, so existing
routing tests keep working. Add one new test that **overrides** the patch with a fake
context that installs `llm_config.set_request_api_key("sk-ws-test", "user")`, resets it
in `finally`, and patches `ChatService.process_message` to capture
`llm_config.get_api_key()` and return a minimal `{"message":{"text":"ok"}, "tool_call":
None, "session_id": ...}`.

Assert:

1. The socket returns the assistant message.
2. The captured key is the request-scoped key.
3. After the context exits, `llm_config.get_api_key()` is back to the deployment config
   (not the test key) — the no-cross-message-leak property.

Add a second test if practical: when the fake context raises `HTTPException(503)`, the
socket receives a typed error rather than a traceback/500, and the connection remains
usable. If the TestClient WS harness cannot express that cleanly, report it as a known
limitation rather than weakening the test.

Do not print the test key. No real credentials.

## Verification

```bash
cd api
.venv/bin/python -m pytest tests/integration/test_chat_ws.py -q
.venv/bin/python -m pytest tests/unit/test_llm_credential.py \
  tests/unit/test_llm_credential_routes.py -q
.venv/bin/python -m pytest -q        # baseline 4146/27/50; zero new failures
.venv/bin/python -m alembic heads    # 065
.venv/bin/python scripts/isolation_manifest.py --check --manifest tests/fixtures/route_manifest.json
```

## Definition of done

- WS chat uses the stored user/entity key via the shared context manager, per message.
- Context is reset after each message; no cross-request/socket leak.
- Fail-closed 503 becomes a typed WS error, not a generic exception.
- Existing WS routing tests still pass; new WS key test passes.
- Full suite has zero new failures; no route/manifest/migration change.

## Report schema

```json
{
  "files_modified": ["..."],
  "tests_written": ["..."],
  "tests_passing": 0,
  "full_suite": {"passed": 0, "failed": 0, "new_failures": []},
  "alembic_head": "065",
  "known_limitations": ["..."],
  "summary": "..."
}
```
