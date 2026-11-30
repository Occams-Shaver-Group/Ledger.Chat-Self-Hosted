# CONTRACT F1 — sandbox signed-link redemption

Feature workspace: `docs/loop/sandbox/`. Parent plan: `PLAN.md`.

## Goal (one sentence)

A visitor holding the marketing site's signed link can exchange it, exactly
once per click, for a low-privilege Ledger.Chat session — and there is no
password path into the sandbox.

## Boundaries — must NOT touch

- Normal self-hosted behaviour when `SANDBOX_MODE` is unset or not `"1"`.
- The marketing site repository in this slice (F4 changes it).
- Billing, Paddle, MTD, open banking, Katra profile or the MCP gateway.
- The existing auth routes' first-user bootstrap and owner/admin login.
- `chat-ui/index.html` layout beyond the minimum hooks needed to stop the login
  overlay appearing when sandbox mode is on; F2 owns the banner and admin hiding.

## Interfaces

### Link (minted by the website, verified here)

```
https://sandbox.ledger-chat.com/#e=<urlencoded email>&id=<signup uuid>&exp=<unix seconds>&t=<hex>
t = HMAC-SHA256(SANDBOX_LINK_SECRET, "sandbox:" + lower(email) + ":" + id + ":" + exp).hexdigest()[:32]
```

- `exp` is an absolute Unix timestamp; links older than `now - 60s` are invalid;
  links further than 90 days in the future are invalid.
- The token is in the fragment. The landing page reads it in JavaScript and
  POSTs it; no GET query contains the token.

### API — `POST /api/v1/sandbox/redeem`

Internal endpoint, included **without** the app-wide `_AUTH` dependency.
Requires header `X-Sandbox-Secret: <SANDBOX_REDEEM_SECRET>` (constant-time
compare). If `SANDBOX_MODE != "1"` → `404`. If the secret is unset or wrong →
`503` / `403` respectively. Request:

```json
{"e": "visitor@example.com", "id": "uuid", "exp": 1790000000, "t": "hex"}
```

Success `200`:

```json
{"access_token": "<JWT>", "token_type": "bearer", "expires_in": 28800,
 "user": {"id": "...", "email": "sandbox+abc123@sandbox.invalid",
          "display_name": "Sandbox guest abc1", "role": "accountant",
          "is_active": true, "created_at": "...", "updated_at": "..."}}
```

Failure: `401` invalid/expired token (do not say which), `429` rate limited,
`503` sandbox not configured.

### Synthetic user

- Email: `sandbox+<sha256(lower(email))[:16]>@sandbox.invalid`.
- Display name: `Sandbox guest <first 4 of hash>`.
- Role: `SANDBOX_USER_ROLE`, default `accountant`; refuse `owner`/`admin`.
- Password: `secrets.token_urlsafe(32)`, hashed and never returned. This user is
  not intended to log in by password; `/api/login` is closed at the UI in F2.
- Reuse the same synthetic user for repeat links with the same email. If the
  row exists with a role outside the allowed sandbox roles, create a suffixed
  synthetic email rather than elevate it.
- Never store the visitor's plaintext email in `users`. The redemption row
  stores `email_hash` only.

### Redemption record

New table `sandbox_redemptions` (migration `048_sandbox_redemptions`; 047 was
already `047_entity_country_follows_jurisdiction` on main):

| column | type | notes |
|---|---|---|
| `id` | UUID PK | `gen_random_uuid()` |
| `signup_id` | UUID nullable | from the link; correlates the site signup |
| `email_hash` | VARCHAR(64) not null | sha256 hex of lower(email); no plaintext |
| `user_id` | UUID FK users.id ON DELETE SET NULL | who was issued |
| `token_exp` | BIGINT not null | link expiry |
| `redeemed_at` | timestamptz not null default now() | |
| `ip_hash` | VARCHAR(64) nullable | sha256 of client IP |
| `user_agent` | VARCHAR(300) nullable | clipped |

Indexes: `(redeemed_at)`, `(signup_id)`, `(email_hash)`.

### chat-ui routes

- `GET /sandbox` — small landing page. No session required. Shows the form only
  when a fragment is present; otherwise shows "This is a private sandbox — use
  the link in your email" with the public site CTA.
- `POST /sandbox/redeem` — reads JSON `{e,id,exp,t}`, calls the API with the
  service secret, and on success sets:
  `aa_session=<jwt>; HttpOnly; Secure=<COOKIE_SECURE>; SameSite=Lax; Path=/; Max-Age=<expires_in>`
  then `303` to `/`. On failure, renders a generic invalid/expired page with a
  link to `https://ledger-chat.com/#sandbox`. Never echo the email or token.
- `GET /api/login`/`POST /api/login` — when `SANDBOX_MODE=1`, return `404`
  `{"status":"error","type":"sandbox_link_required"}`.
- The existing `/api/session` 401 path must be able to tell the page it is in
  sandbox mode; expose `window.__AA_SANDBOX__ = true` and
  `window.__AA_SITE_URL__` in the served HTML (F2 consumes them).

### Configuration

| var | default | meaning |
|---|---|---|
| `SANDBOX_MODE` | `0` | enables the feature |
| `SANDBOX_LINK_SECRET` | unset | shared with the website; HMAC key |
| `SANDBOX_REDEEM_SECRET` | unset | chat-ui → API service header |
| `SANDBOX_USER_ROLE` | `accountant` | must be `accountant` or `bookkeeper` |
| `ACCESS_TOKEN_TTL` | `900` | sandbox compose sets `28800` |
| `COOKIE_SECURE` | `1` | chat-ui cookie flag |

## Success criteria

1. Valid link → `200`, JWT decodes to a real user with role `accountant`,
   synthetic email, and an 8 h TTL when configured.
2. Repeat valid link → same synthetic user, new JWT, another redemption row.
3. Tampered `t`, wrong secret, expired `exp`, missing `id`, malformed email →
   401/422 and no user is created.
4. Redemption rows contain no plaintext visitor email.
5. `SANDBOX_MODE=0` → `/api/v1/sandbox/redeem` 404, `/api/login` unchanged.
6. chat-ui `/sandbox` page contains the "Enter the sandbox" button and no token
   in a server-rendered query string; POST success sets all four cookie flags.
7. Existing API auth tests and all chat-ui tests still pass.
8. Full API suite passes at the same or better count than baseline. Baseline:
   `api` 2,700+ tests (run `api/.venv/bin/python -m pytest tests -q`); chat-ui
   168.

## Test commands

```sh
cd api && .venv/bin/python -m pytest tests/unit/test_sandbox_*.py -q
cd api && .venv/bin/python -m pytest tests -q
cd chat-ui && .venv/bin/python -m pytest tests -q
```

## Implementation notes

- Add `api/src/services/sandbox_service.py` with pure helpers:
  `verify_link(...)`, `synthetic_email(...)`, `redeem(...)`. The route is thin.
- Add `api/src/models/sandbox_redemption.py`; import it in `models/__init__` if
  the project's metadata discovery requires it.
- Add migration `047_sandbox_redemptions.py`; next number after 046. Use
  `op.create_table` with `postgresql.UUID(as_uuid=True)`, `server_default=sa.text("gen_random_uuid()")`.
- Add `api/src/routes/sandbox.py`; include it in `index.py` **without** `_AUTH`.
- Add `chat-ui/sandbox.html` (or render inline in `server.py`; a file keeps the
  HTML reviewable) and the two routes in `chat-ui/server.py`.
- Rate limit: at most 30 successful/failed redemptions per `ip_hash` per hour,
  counted from `sandbox_redemptions`; return 429 beyond. Hash the client IP with
  a per-deployment salt: `sha256(SANDBOX_REDEEM_SECRET + ip)`.
- `X-Forwarded-For` may be used for the client IP when present; take the first
  value and clip. Store only the hash.
- No new dependency.
