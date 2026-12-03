# CONTRACT-KEYS-4 — chat-ui admin panel

Loop: loop-director. Feature: admin credential vault, iteration 4 of 5.
Branch: `cloud-main`. Repository: `/Users/johnpellew/agentic-accounting-v3`.
F1 (`33cdae1`), F2 (`037412a`) and F3 (`a09f807`) are committed. The API is complete;
this iteration gives it a usable admin panel in the cloud UI.

## Goal

Add an **API keys** panel to `chat-ui`:

- a topbar button and modal;
- **My keys** for every authenticated user (their own DeepSeek/JEV keys);
- **Company keys** for owner/admin only (company-level LLM keys, Stripe, Paddle, Lemon
  Squeezy, Whop, Gumroad, Kajabi);
- provider catalog driven fields, masked metadata only, add/rotate/revoke, and clear
  errors;
- a restricted chat-ui proxy to the F2 API, forwarding the caller's session and the
  selected `entity_id`; writes are refused in sandbox mode.

No API changes, no migration, no new API routes, no runtime changes.

## Boundaries

Allowed to modify:

- `chat-ui/server.py` (nine proxy routes and one private forward helper)
- `chat-ui/index.html` (button, modal, CSS, JavaScript)

Allowed to create:

- `chat-ui/tests/test_credentials_proxy.py`

Must NOT modify:

- anything under `api/` (models, services, routes, validators, migration, tests)
- `chat-ui/tests/*` other than the new test file (do not edit the failing
  `test_f56_inline_script_parses`)
- `docs/loop/admin-keys/PLAN.md` or this contract
- `chat-ui/requirements.txt` (no new dependency)
- `scripts/*`, `MCP_DOCUMENTATION.md`, the route manifest

Do not add a generic catch-all proxy. Only the nine explicit paths below may be
forwarded. Do not log request/response bodies; a credential is only ever in the request
body on its way to the API.

## chat-ui proxy (`chat-ui/server.py`)

Add a private helper and nine routes. The helper:

```python
CREDENTIAL_API_PREFIX = "/api/v1/admin/credentials"

async def _forward_credential(method, path, *, body=None, params=None):
    if method != "GET" and _sandbox_mode():
        return _sandbox_read_only()
    headers = await _admin_auth_headers()
    url = f"{API_BASE_URL}{CREDENTIAL_API_PREFIX}{path}"
    try:
        client = _get_upstream_client()
        resp = await client.request(
            method, url, headers=headers, json=body, params=params
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)
```

- `_admin_auth_headers()` is the existing session-first helper; the `/api/` middleware
  already refuses a request with no `aa_session` cookie, so the owner fallback is not a
  way around the caller's role. Do not bypass it.
- `GET` is allowed in sandbox mode (the API still enforces role/entity); POST/PUT/DELETE
  return `_sandbox_read_only()` locally and never reach upstream.
- Forward `dict(request.query_params)` for every entity route (the API reads
  `X-Entity-Id` or `?entity_id=`; the browser sends the query form).
- Do not read, echo, or log the body; pass it through as JSON.

Routes (exact):

```
GET    /api/admin/credentials/providers          -> GET  /providers
GET    /api/admin/credentials/user               -> GET  /user
POST   /api/admin/credentials/user               -> POST /user
PUT    /api/admin/credentials/user/{credential_id} -> PUT /user/{credential_id}
DELETE /api/admin/credentials/user/{credential_id} -> DELETE /user/{credential_id}
GET    /api/admin/credentials/entity             -> GET  /entity
POST   /api/admin/credentials/entity             -> POST /entity
PUT    /api/admin/credentials/entity/{credential_id} -> PUT /entity/{credential_id}
DELETE /api/admin/credentials/entity/{credential_id} -> DELETE /entity/{credential_id}
```

Status and JSON pass through unchanged (`_admin_passthrough`); transport failure is 502
`upstream_unreachable`. No audit proxy in this iteration.

## UI (`chat-ui/index.html`)

### Entry point

- Add a topbar button before/next to Company:
  ```html
  <button class="topbar-pill" id="credentials-btn" title="API keys"
          style="cursor:pointer;font-family:inherit">🔑 Keys</button>
  ```
- Add `credentials-btn` to the sandbox-mode hidden admin controls list (the existing
  `['add-company-btn', 'company-admin-btn', 'settings-btn', 'delete-company-btn']`
  loop). A sandbox visitor must not see it; the proxy still refuses writes.
- Add a `#credentials-overlay` modal using the existing `.modal-overlay` /
  `.modal-panel` / `.modal-header` / `.modal-body` classes. It contains:
  - title "API keys";
  - a short line "Secrets are write-only. They are never shown again.";
  - two scope tabs: `My keys` (`data-credential-scope="user"`) and `Company keys`
    (`data-credential-scope="entity"`, id `credentials-company-tab`);
  - `#credentials-status` and `#credentials-error` status areas;
  - `#credentials-list` (provider cards and existing key rows);
  - `#credential-form` (hidden until add/rotate), with `#credential-form-title`,
    `#credential-provider` (read-only label), `#credential-name`, dynamic
    `#credential-fields`, Save and Cancel buttons.
- Add a `.cred-*` CSS block near the admin styles; reuse the existing variables and
  `.admin-input` / `.admin-select` / `.modal-btn-primary` / `.modal-btn-secondary`
  classes. Keep it simple and consistent; no framework.

### Behaviour

- `window.openCredentials()`:
  - open the overlay; clear status/error; reset the form;
  - `fetch('/api/session')` to learn `data.user.role`; company tab is visible only for
    `owner`/`admin`; if not, force scope `user`;
  - fetch providers (`/api/admin/credentials/providers`) and the current scope's list;
  - if scope is `entity` and `AppState.entityId` is null, show "Select a company in the
    top bar first." instead of a list.
- Scope tabs switch the list; reload it. The selected entity is
  `AppState.entityId`; append `?entity_id=<encoded>` to entity list/create/rotate/revoke
  proxy calls.
- Provider cards are grouped by category (`llm`, `payments`, `ecommerce`) with headings
  LLM, Payments, Commerce. Each provider shows:
  - label and category;
  - every existing credential row for that provider: `name`, a short fingerprint
    (`fingerprint.slice(0, 8)`), `updated_at` (local date/time), and Rotate / Revoke;
  - "Not configured" when no row;
  - an **Add key** button (always available; a provider may have several named keys).
- Add/rotate form:
  - provider label; name input (default `default`; on rotate prefilled; on add, if
    `default` exists, the user may type another name);
  - fields are rendered from the catalog: label, `type="password"` for `secret: true`,
    `type="text"` otherwise, `required` when the field is required; `autocomplete="off"`,
    `spellcheck="false"` on secret inputs; small help text;
  - Add uses `POST /api/admin/credentials/{user|entity}` with
    `{provider_id, name, fields}`; Rotate uses
    `PUT /api/admin/credentials/{user|entity}/{id}` with `{name, fields}`;
  - on success: clear the secret inputs, hide the form, reload the list, show
    `Saved — fingerprint <short>`; never render the submitted value anywhere;
  - on error: show `detail.message` / `detail.type` / string detail via `textContent`,
    never the request body; keep the form open so the user can fix it;
  - Cancel hides the form and clears inputs.
- Revoke: `confirm('Revoke this key? ...')`, then DELETE; reload. If the API returns 404,
  treat as already gone and reload.
- Close: hide the overlay, clear all inputs/state. The secret must not survive in the
  DOM, `AppState`, `localStorage`, or a URL.
- Role/entity are UI affordances only; the API is the authority. Handle 401 with
  "Session expired — sign in again", 403 with "You do not have permission", 503 with
  "The credential vault is not configured" (from `detail.type`/message).
- Use `esc()` for any user-controlled text inserted into HTML; prefer
  `document.createElement` + `textContent`. Never interpolate a secret into HTML.
- Do not change the existing Settings/Company modals or the chat flow.

## Tests (`chat-ui/tests/test_credentials_proxy.py`)

Follow `tests/test_server.py` and `tests/test_sandbox_guard.py`: `TestClient(server.app,
cookies={"aa_session": "test-token"})`, and a `MockTransport` assigned to
`server._upstream_client` / `server._llm_upstream_client`. No live API, no network.

Cover at least:

1. `GET /api/admin/credentials/providers` without a cookie -> 401 (middleware).
2. With a session: providers forwards to `/api/v1/admin/credentials/providers`, sends
   `Authorization: Bearer test-token`, and passes status/JSON through.
3. `POST /api/admin/credentials/user` forwards the JSON body and 201 status; the body is
   not logged (the test can assert the captured request body, not logs).
4. `PUT` and `DELETE` user routes forward the path and body/status.
5. Entity list forwards `?entity_id=...`; entity create/rotate/revoke forward the query
   and the body; the path is `/api/v1/admin/credentials/entity...`.
6. Sandbox mode (`SANDBOX_MODE=1`): every non-GET credential proxy returns 403
   `sandbox_read_only` and captures no upstream request; a GET still forwards.
7. Upstream transport failure -> 502 `upstream_unreachable`.
8. Static UI check: `index.html` contains `credentials-btn`, `credentials-overlay`,
   `openCredentials`, `credentials-company-tab`, and no `sk-` literal; the button id is
   in the sandbox hidden list.
9. No test asserts or prints a real secret; use obvious placeholders.

## Verification commands

```bash
cd chat-ui
../api/.venv/bin/python -m pytest -q
# baseline: 236 passed / 1 pre-existing failed
# (tests/test_server.py::test_f56_inline_script_parses); zero NEW failures

cd ../api
.venv/bin/python -m pytest -q
# baseline: 4136 passed / 27 failed / 50 skipped; zero new failures (API unchanged)

cd .. && git status --porcelain   # only chat-ui/server.py, chat-ui/index.html,
                                  # chat-ui/tests/test_credentials_proxy.py,
                                  # and docs/loop/admin-keys/CONTRACT-KEYS-4.md (new)
```

The existing inline-script parse test must not gain a new failure; if it still fails, the
failure is the same pre-existing one and is acceptable. Do not edit it.

## Definition of done

- Nine proxy routes exist, session-auth forwarded, entity query forwarded, sandbox writes
  refused, 502 on transport failure.
- The modal supports user and company scopes, provider catalog fields, add/rotate/revoke,
  masked metadata only, role gating, selected-entity binding, and safe error text.
- No secret in the DOM after save/close, no localStorage/URL, no body logging.
- chat-ui tests: no new failures (the one pre-existing parse failure may remain); API
  suite unchanged.
- No API file changed; no new dependency.

## Report schema (Generator)

```json
{
  "files_created": ["..."],
  "files_modified": ["..."],
  "tests_written": ["..."],
  "tests_passing": 0,
  "chatui_suite": {"passed": 0, "failed": 0, "new_failures": []},
  "api_suite": {"passed": 0, "failed": 0, "new_failures": []},
  "known_limitations": ["..."],
  "summary": "..."
}
```
