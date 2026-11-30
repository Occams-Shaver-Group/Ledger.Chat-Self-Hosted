# CONTRACT F2 — sandbox guardrails, session UX, share link

Feature workspace: `docs/loop/sandbox/`. Depends on F1.

## Goal

A visitor in `SANDBOX_MODE` can exercise the accounting product but cannot
administer it, reach global settings, trigger external side effects, or use a
password door — and the UI says plainly that this is a shared demo and offers
a share link back to the site's CTA.

## Boundaries — must NOT touch

- Normal self-hosted behaviour with `SANDBOX_MODE` unset.
- F1's link verification/redeem contract.
- The seed data, reset script, GCP infra or website repository (F3-F5).
- The bug reporter's triage, rate limit, GitHub filing or screenshot handling.
- Existing role semantics for `owner`/`admin`/`accountant`/`bookkeeper`/`viewer`.

## API guard

Add `api/src/middleware/sandbox.py` with a Starlette middleware that answers
`403 {"detail": "This action is disabled in the live sandbox."}` for these
method/path combinations when `SANDBOX_MODE=1`:

| Method | Path |
|---|---|
| POST | `/api/v1/entities/` (exact, optional trailing slash) |
| PATCH, DELETE | `/api/v1/entities/{id}` |
| POST | `/api/v1/entities/{id}/setup` |
| * | `/api/v1/auth/register`, `/api/v1/auth/users...` (writes) |
| PUT | `/api/v1/approval-settings/` |
| * | `/api/v1/mtd/...` |
| * | `/api/v1/open-banking/...` |
| POST, PATCH, DELETE | `/api/v1/recurring/...` |
| POST | `/api/v1/invoices/{id}/send` |
| POST | `/api/v1/chat/llm-config` |
| POST | `/api/v1/skills/reload` |

Everything else is allowed. In particular: creating/approving invoices,
bills, transactions, journals, contacts, reconciliations, bank imports, VAT
summaries, reports, chat/orchestrator, document upload/OCR, and the bug
reporter remain available.

Also change `api/src/routes/entities.py::create_entity` to require
`owner`/`admin` (it currently accepts any authenticated user). This is a
product correctness fix, not only a sandbox guard. Add a test that an
`accountant` gets 403.

## chat-ui guard

- `_admin_auth_headers()` must **not** fall back to the owner service account
  when `SANDBOX_MODE=1` and there is no session. Return `{}` instead.
- Block these chat-ui routes in sandbox mode with a 403 JSON
  `{"status":"error","type":"sandbox_read_only"}`:
  - `POST /api/settings`
  - `POST /api/llm-config`
  - `POST /api/entities`, `PATCH /api/entities/{id}`, `DELETE /api/entities/{id}`
- Keep GET `/api/llm-config` (it masks the key) and GET `/api/account`.
- `POST /api/sandbox/event` (new): accepts `{"event": "share"|"company_switch"}`,
  logs one structured line (no email/token), returns `{"status":"ok"}`; 404
  outside sandbox mode. Session required by the existing middleware.

## UI

- Inject `window.__AA_SANDBOX__` (already F1) and `window.__AA_SANDBOX_RESET__`
  (default `"03:00 UTC"`) into `index.html`.
- When `window.__AA_SANDBOX__`:
  - Show a persistent banner: "Live sandbox — demo data is shared with other
    visitors and resets nightly at <reset>. Switch company (US / UK / EU) in the
    top bar." Give it `id="sandbox-banner"`.
  - Hide `#add-company-btn`, `#company-admin-btn`, `#settings-btn` and
    `#delete-company-btn`. Do not merely disable them.
  - Show `#share-btn` in the top bar (next to the bug button). Clicking it:
    1. builds `SITE_URL + "/?utm_source=sandbox&utm_medium=app&utm_campaign=share#sandbox"`;
    2. uses `navigator.share` when available, otherwise copies to clipboard;
    3. posts `{"event":"share"}` to `/api/sandbox/event`;
    4. shows a transient "Link copied" / "Shared" note.
  - On a 401 from `/api/session`, show a full-screen sandbox expired panel
    (`id="sandbox-expired"`) with: "This sandbox session has ended. Use the link
    in your email, or ask for a new one." and a link to
    `SITE_URL + "/#sandbox"`. Never show the email/password login overlay.
  - The login overlay must stay hidden even if some other path calls
    `showLogin()`.
- The bug icon (`#bug-btn`) stays visible and functional. The bug report is
  attributed to the synthetic `@sandbox.invalid` user, so no visitor address
  reaches the public issue.
- Outside sandbox mode, none of the banner/share/expired elements appear and
  the login overlay works exactly as today.

## Success criteria

1. In sandbox mode, `POST /api/v1/entities/` is 403 even for an owner token;
   `PATCH/DELETE /api/v1/entities/{id}` are 403; `POST /entities/{id}/setup`
   is 403.
2. In sandbox mode, `POST /api/v1/mtd/submit/...`, all `/api/v1/open-banking/*`,
   all `/api/v1/recurring/*` writes, `POST /invoices/{id}/send`,
   `POST /chat/llm-config`, `POST /skills/reload`, `PUT /approval-settings/`
   and auth user writes are 403.
3. In sandbox mode, creating an invoice, approving it, posting a journal,
   reading a report, chatting, uploading a document and filing a bug are not
   blocked by the middleware.
4. `create_entity` requires owner/admin in every mode; an accountant gets 403.
5. chat-ui blocks the five admin routes in sandbox mode; normal mode passes
   through as today.
6. `_admin_auth_headers` never returns an owner token without a session in
   sandbox mode.
7. The served HTML contains `sandbox-banner`, `share-btn`, `sandbox-expired`
   hooks; the admin buttons are hidden by script when the flag is true; the
   bug button remains visible.
8. A 401 `/api/session` in sandbox mode renders the expired panel, not the
   login form.
9. Full API and chat-ui suites pass with only additive test changes.

## Test commands

```sh
cd api && .venv/bin/python -m pytest tests/unit/test_sandbox_guard.py tests/unit/test_entity_create_preflight.py -q
cd api && .venv/bin/python -m pytest tests -q
cd chat-ui && .venv/bin/python -m pytest tests -q
```

## Implementation notes

- Add the middleware in `api/src/index.py` after CORS; use `BaseHTTPMiddleware`
  or a plain ASGI middleware. The path patterns must be anchored and must not
  match `/api/v1/entities/setup-options` (GET is allowed anyway).
- The chat-ui route guards can be a small helper called at the top of each
  handler; do not add a broad middleware that could block the UI's own reads.
- Use `textContent` for the banner/share text; never inject the site URL into
  innerHTML.
- The share URL must never contain the visitor's sandbox token.
- Keep the existing `showLogin()` function for normal mode; add
  `showSandboxExpired()` and branch in `ensureSession`.
- Run the full API suite after the `create_entity` role change; fix any test
  that assumed an accountant could create a company by giving it an owner
  token, not by weakening the guard.
