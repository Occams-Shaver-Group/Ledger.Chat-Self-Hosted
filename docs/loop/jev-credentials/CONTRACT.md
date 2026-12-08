# CONTRACT — JEV credentials in Settings

**Status:** implementation contract (loop-director iteration 1)

## Goal

Let an owner/admin manage the JEV (TypeSafe safety-model) endpoint, model and
API key from the chat UI Settings modal, exactly as the main LLM's values are
managed today, and make the runtime safety gate (chat triage) and the bug
reporting tool use the saved values immediately.

## Why

The Settings modal manages the main LLM (DeepSeek) but JEV — the model that
triage calls before any chat message or bug report reaches the LLM/GitHub —
is configuration-file/environment only. A self-hoster cannot rotate or set the
JEV key without editing deployment files.

## Boundaries (must NOT touch)

- No port of the cloud-hosted encrypted credential vault: no new tables, no
  Alembic migration, no per-user/per-entity credentials, no audit table.
- Do not change the main LLM's precedence: `LLM_VAULT_*` still wins over a
  stored `api_key`; existing `/api/llm-config` semantics and tests stay.
- Do not change the chat gate's decision logic, thresholds, prescreen markers,
  or the bug-report redaction/publication rules. Only the credential source
  changes.
- Do not touch `orchestrator.py`, `bug_report_service.py` business logic,
  `vault_capability.py`, or `egress_policy.py`.
- No secret may appear in a response, log line, exception, or test fixture
  assertion message. Metrics/status may name the source only.
- Do not modify anything under `docs/contracts/`, generated `SKILL.md`, or
  unrelated Settings sections.

## Success criteria

1. **API storage.** `llm_config` persists `jev_api_url`, `jev_model`,
   `jev_api_key` in the same private 0600 config file as the main LLM values.
   Defaults come from `JEV_API_URL` (`https://openrouter.ai/api/alpha/decisions`),
   `JEV_MODEL` (`~typesafe/jev-latest`), `JEV_API_KEY` (empty). Partial updates
   leave omitted fields unchanged; an explicit `clear_jev_api_key` removes the
   stored key (env/broker fallback applies again).
2. **API view.** `GET /api/v1/chat/llm-config` returns a `jev` object with
   `api_url`, `model`, `has_key`, `api_key` (first 8 chars + `***` or `""`),
   and `key_source` in `settings | environment | katra-vault | none`. The full
   key is never returned, even in vault/broker mode.
3. **Resolution order.** A stored key wins over `JEV_API_KEY`; env wins over
   the Katra capability broker (`JEV_VAULT_URL` + `JEV_VAULT_SECRET_ID`).
   `triage_service.configured()`, `ask_jev()` and `triage()` read the live
   config (key, URL, model) so a save takes effect without a restart. With no
   stored/env key and no broker, behaviour is unchanged (`hold`, layer none).
   `DISABLE_EXTERNAL_EGRESS=true` still fails closed and never calls out.
4. **Validation.** `jev_api_url` goes through the existing public-http(s)
   validator (no loopback/private/link-local/metadata, no credentials). A
   refused value changes nothing and answers 422. `jev_model` is bounded and
   refuses control characters. Setting a value logs only the URL change and
   actor, never the key.
5. **chat-ui proxy.** `GET /api/jev-config` and `POST /api/jev-config` are
   owner/admin-only and sandbox read-only, forward with the signed-in user's
   bearer token, return the API `jev` object, and surface upstream validation
   (422) or transport (502) failures instead of reporting success. POST accepts
   `{jev_api_url?, jev_model?, jev_api_key?, clear_jev_api_key?}`.
6. **UI.** The Settings modal has a "Safety model (JEV)" section with endpoint,
   model, API key (password, masked placeholder), a source line
   (`saved in Settings` / `from environment` / `managed by Katra Vault` /
   `not configured`), a hint that chat and bug reports fail closed without it,
   and a "Clear key" control. The full key is never placed in the DOM. Save
   calls the new proxy and reports its error.
7. **Tests.** New tests cover: defaults, partial update, clear, persistence
   reload, masking/no-leak, source precedence, URL/model validation, triage
   direct-call URL/model, broker fallback, egress-disabled fail-closed, route
   GET/POST, chat-ui admin/sandbox/forward/error paths, and Settings markup.
   Existing full suites show no new failures.
8. **End-to-end.** On the running stack: save a fake key via `/api/jev-config`,
   GET shows `settings` + masked key; a chat message fails closed through the
   direct JEV path (proving the saved credential is used); clear the key and
   the broker path works again.
9. **Deployment plumbing.** The file persistence is wired in
   `docker-compose.yml` (`LLM_CONFIG_PATH=/data/llm_config.json`, a named
   `llm_config_data` volume, and `JEV_API_URL/JEV_MODEL/JEV_API_KEY`
   passthrough) and the API image creates `/data` owned by the runtime user;
   `.env.example` documents the block. Without this a saved key would vanish
   on restart.

## Interfaces

`api/src/services/llm_config.py`

```python
get_jev_config() -> dict[str, str]          # api_url, model, api_key (full)
get_jev_api_url() -> str
get_jev_model() -> str
get_jev_api_key() -> str
jev_key_source() -> str                     # settings|environment|katra-vault|none
update_jev_config(fields: dict, *, clear_key: bool = False) -> dict[str, str]
```

`api/src/routes/chat.py`

```python
class LLMConfigUpdate(BaseModel):
    # existing: api_url, model, api_key
    jev_api_url: Optional[str] = None
    jev_model: Optional[str] = None
    jev_api_key: Optional[str] = None
    clear_jev_api_key: bool = False
```

`GET /api/v1/chat/llm-config` → `{...existing..., "jev": {...}}`

`chat-ui/server.py` → `GET|POST /api/jev-config`

`chat-ui/index.html` element ids: `settings-jev-url`, `settings-jev-model`,
`settings-jev-key`, `settings-jev-clear`, `settings-jev-source`,
`settings-jev-hint`.

## Test commands

- API targeted: `cd api && python -m pytest tests/unit/test_llm_config*.py tests/unit/test_triage_service.py tests/unit/test_chat_llm_config*.py -q` (use the repo venv/container)
- API full suite, diff FAILED against baseline.
- chat-ui: container with pytest; node tests on the host.
- Docker gate: rebuild `accounting-api` and `chat-ui` with the vault override,
  health check, then human approval before merge.
