# CONTRACT F43 — LLM Provider Key Lives in the Katra Vault

## Goal

No provider API key on disk, in the environment, or in either process's
memory. The key is stored once in the Katra Vault; Katra injects
`Authorization: Bearer <secret>` into the outbound HTTPS request server-side
and returns only the upstream status and body.

Deployment opt-in is `LLM_VAULT_URL`. Without it the product keeps its
self-hosted behaviour (BYO key in the settings modal) unchanged.

## Changes (exact)

### A. Shared transport — `api/src/services/llm_vault.py` (new)

- `vault_enabled()` is truthy when `LLM_VAULT_URL` is set.
- `post_chat(api_url, payload, *, timeout, api_key="")`:
  - **vault mode** — POSTs `{secret_id, service, method, url,
    inject_header:"Authorization", inject_scheme:"Bearer",
    body:<payload as JSON string>, headers:{content-type}}` to
    `{LLM_VAULT_URL}/api/v1/vault/capability/http`, authenticating with the
    identity key read from `LLM_VAULT_KEY_FILE`. `api_key` is ignored.
  - **direct mode** — POSTs to `api_url` with `Authorization: Bearer
    <api_key>`, exactly as before.
  - Surfaced as `LLMTransportError` with the Katra blocked reason, the
    upstream status, or the transport failure — never the secret.
- Env: `LLM_VAULT_URL`, `LLM_VAULT_KEY_FILE` (default
  `~/.katra/keys/katra-shoshin.key`), `LLM_VAULT_SECRET_ID` (default
  `team:my-team/DEEPSEEK_API_KEY`), `LLM_VAULT_SERVICE` (default `deepseek`).
- Test seam `_transport` (an `httpx.AsyncBaseTransport`) mirrors
  `chat-ui/server.py`'s existing `_upstream_client` seam.

### B. Call sites

| File | Change |
|---|---|
| `api/src/services/llm_router.py` | `_call_llm` uses `llm_vault.post_chat` |
| `api/src/services/orchestrator.py` | `call_llm` uses `llm_vault.post_chat` |
| `chat-ui/server.py` | `_llm_explain_books` uses `llm_vault.post_chat` |

`chat-ui` loads the module from `api/src/services/` as a **plain module**
(`sys.path` insert). Importing `src.services` would execute the package
`__init__` and drag SQLAlchemy/Pydantic into a process that does not use them.

### B2. Container image

The chat-ui image must ship that module, so its build context is the **repo
root** (`docker-compose.yml`: `context: .`, `dockerfile: chat-ui/Dockerfile`)
and the Dockerfile copies both files:

```
COPY chat-ui/server.py chat-ui/index.html ./
COPY api/src/services/llm_vault.py ./
```

Building from `./chat-ui` alone would omit the module and `server.py` would
fail to import. A root `.dockerignore` keeps the larger context small.

### C. Config honesty

- `llm_config.get_api_key()` returns `""` in vault mode.
- `llm_config.update_config` ignores `api_key` in vault mode and clears it;
  `_load_from_disk` skips a stale persisted key.
- `GET /api/v1/chat/llm-config` and `GET /api/llm-config` report
  `key_source: "katra-vault"`, `has_key: true`, `api_key: ""`.
- `POST /api/llm-config` (chat-ui) returns `config.ignored == ["api_key"]`;
  the settings modal disables the key field with placeholder
  `managed by Katra Vault`.

## Limits inherited from the Katra capability core (not negotiable here)

- Upstream aborted after **30 s** — a slower generation surfaces as
  `Katra vault blocked the request: timeout`, not as success.
- https on port 443, public hostnames only (SSRF guard), no redirects.
- Response body capped at 5 MB.

The client timeout is widened to `max(timeout + 10, 40)` so Katra's ceiling
wins and reports a reason instead of a bare client read timeout.

## Security properties

- The provider key never enters either service: not argv, env, memory, logs,
  or files.
- The runtime credential is a Katra **identity** key: scoped to one identity
  and revocable, and it can only use secrets that identity may open.
- The secret is `approval_required: false` (the same posture as the other
  team integrations), so no expiring approval can silently break chat.
- Katra writes one value-free audit row per capability use.

## Tests

- `api/tests/unit/test_llm_vault.py` — capability request shape, blocked
  reason, upstream status, unreachable Katra, missing identity file, direct
  mode, and the config/vault interaction (key never stored or reported).
- `api/tests/test_llm_config.py` — route reports `katra-vault`, hides a key,
  refuses one.
- `chat-ui/tests/test_server.py` — vault-mode GET hides the key; POST
  refuses one and reports `ignored`.

## Deployment (thebrick)

`start-api.sh` / `start-ui.sh` carry `LLM_VAULT_URL`,
`LLM_VAULT_KEY_FILE`, `LLM_VAULT_SECRET_ID`, `LLM_VAULT_SERVICE` and **no**
`LLM_API_KEY`. Restart `aa-api` and `aa-ui`.

## Rollback

Remove `LLM_VAULT_URL` and restore `LLM_API_KEY` in both start scripts; the
direct path is untouched by this contract. The vault secret stays in place
either way.
