# The live deployment on thebrick

What actually runs, where its credentials live, and how to change it without
breaking it. Written 2026-11-28 after moving every credential out of the
checkout; the migrations section was reviewed on 2026-11-29 (head `035`).
The file describes the running system, not an aspiration.

## What runs

| Unit | Process | Port | Started by |
|---|---|---|---|
| `aa-api.service` | `api/.venv/bin/python -m uvicorn src.index:app` | 8000 | `/home/johnpellew/aa-run/start-api.sh` |
| `aa-ui.service` | `chat-ui/.venv/bin/python -m uvicorn server:app` | 3000, published as HTTPS `:4443` | `/home/johnpellew/aa-run/start-ui.sh` |
| `aa-bugfix-worker.service` / `.timer` | `scripts/bugfix_worker.py --once` every 30 min | — | systemd timer |
| `aa-agmt@<account>.service` | AGMT `python -m server --store …` | 9120 + | `/home/johnpellew/agmt-trial/venv/bin/python` |
| `accounting-postgres` / `-redis` / `-formance` / `-formance-pg` | containers | 5432 / 6379 / 3068 (loopback) | `docker compose`, project dir `/home/johnpellew/aa-run` |
| `agmt-service.service` | the agent's own AGMT store (47k rows, affect lane) | tailnet :9110 | unrelated to ledger.chat |

The code lives in `/home/johnpellew/aa-run`, which is a **git checkout** (not a
copy) — but its git metadata is not the source of truth. On 2026-11-28 its HEAD
was `1a2956f` (F42) while `main` was `7bec67f`, with 100 files differing and
migrations `018`–`024` untracked at the time (`025`–`035` have since been
added; see [Migrations](#migrations)): deploys are `rsync`, so **the working tree,
not HEAD, is what runs**. Never `git clean -xdf` there — it would delete those
migrations and both launchers. The launchers are untracked and *not*
gitignored; this document is their record.

## Where the credentials are

Nothing secret is in the checkout. Three root-only files and one directory hold
everything:

| Path | Mode | Holds |
|---|---|---|
| `/etc/ledger-chat/api.env` | `0600 root:root` | `DATABASE_URL`, the vault block (`LLM_VAULT_URL/KEY_FILE/SECRET_ID/SERVICE`), the AgentMail vault block |
| `/etc/ledger-chat/ui.env` | `0600 root:root` | `OWNER_EMAIL/PASSWORD`, the vault block |
| `/etc/ledger-chat/compose.env` | `0600 root:root` | the compose variables (DB/MinIO/Katra credentials). **The JWT pair is deliberately not here.** |
| `/etc/ledger-chat/jwt/{private,public}.pem` | `0400 root:root` | the JWT signing keys, delivered by `LoadCredential=` |
| `/etc/ledger-chat/backup-<date>/` | `0600 root:root` | the pre-change launchers and `.env`, for rollback |

The units read them, not the shell:

```ini
# aa-api.service
EnvironmentFile=/etc/ledger-chat/api.env
LoadCredential=jwt_private:/etc/ledger-chat/jwt/private.pem
LoadCredential=jwt_public:/etc/ledger-chat/jwt/public.pem
```

`LoadCredential` is why the PEMs are root-only: systemd copies each into a
per-unit tmpfs and the service reads `$CREDENTIALS_DIRECTORY/<name>`. The
launcher turns them back into the two env vars the app already understood:

```bash
export JWT_PRIVATE_KEY="$(cat "$CREDENTIALS_DIRECTORY/jwt_private")"
```

Both launchers **refuse to start** when the environment is missing rather than
degrading silently — one guard for `DATABASE_URL`/`OWNER_PASSWORD`, one for
`CREDENTIALS_DIRECTORY`, one for the LLM credential. That last guard exists
because the first attempt at this move dropped `LLM_VAULT_URL` (it is a URL, not
a secret, so a "credentials only" filter skipped it) and the only symptom was a
DeepSeek **401** at request time — an error that reads like a bad key.

## Invoking compose

Compose no longer finds a `.env` in its project directory. Pass the file:

```bash
ssh thebrick
sudo docker compose --env-file /etc/ledger-chat/compose.env -f /home/johnpellew/aa-run/docker-compose.yml ps
```

Omitting it fails loudly — every required variable uses `${VAR:?…}`.

## Exposure boundaries (M-series)

Five settings decide what the API and the MCP surfaces publish. All are read
from the process environment, so on thebrick they belong in
`/etc/ledger-chat/api.env` for the systemd API (or `compose.env` for the
compose stack); a value exported only in a shell profile is not seen by the
unit.

| Variable | Safe default | Effect |
|---|---|---|
| `CORS_ALLOW_ORIGINS` | empty | Browser origins the API answers, comma-separated. Empty means none — the UI proxies server-side. `*` is public, token-only, and drops credentialed CORS. |
| `REPORT_RECIPIENT_ALLOWLIST` | empty | Exact addresses and/or domains a scheduled report may be mailed to. Empty accepts any valid address. |
| `WS_ALLOW_QUERY_TOKEN` | `0` | `1` re-opens the deprecated WebSocket `?token=` handshake. Keep `0`: a bearer token in a URL lands in proxy logs, browser history and `Referer`. |
| `CHAT_SESSION_COOKIE` | `aa_session` | Cookie the API reads for the chat WebSocket handshake **only**. HTTP requests authenticate with a bearer token; there is no cookie path for HTTP auth. chat-ui currently hardcodes the same name, so change both together. |
| `MCP_AUTH_TOKEN` | required | The MCP gateway refuses to start without it. `formance-mcp` refuses a non-loopback `MCP_HOST` without it: its image now defaults to `MCP_HOST=127.0.0.1`, and a networked deployment overrides the host **and** sets this token. |

Restart `aa-api` after editing `api.env` (and `aa-ui` if the cookie name
changes). The compose stack passes the first four through with the same
defaults; see `.env.example`.

## Migrations

The live schema head is **052** (`052_login_attempts`), verified
2026-12-06. The checkout also carries `053_documents_entity_scope`,
`054_vat_entity_scope` and `055_recurring_entity` (the documents, VAT-period
and recurring-template entity scopes); `alembic upgrade head` applies them on
the next deploy. The API runs from a systemd launcher, not the Docker
entrypoint, so it does **not** migrate itself; run alembic by hand after an
rsync that adds a revision.

`023` was the head when this document was first written. `024`–`052` have
been added since (the table below stops at `035`; `alembic history` is
authoritative for `036`–`052`, which add jurisdiction/tax, FX, settlements,
sandbox redemptions, the Mode A opening-item tables and the login throttle):

| Revision | What it adds |
|---|---|
| `024_chat_memory_turns` | `chat_memory_turns`, the Postgres memory backend |
| `025_approval_policy` | `approval_settings` (the singleton policy row) plus `approval_mode` and `solo_approver` on `approval_requests` |
| `026_counterparty_required` | `transactions.counterparty_required` |
| `027_document_link` | `documents.transaction_id` |
| `028_document_reference` | `transactions.document_reference` |
| `029_entity_seller_identity` | seller address, company number, email, phone on `entities` |
| `030_document_invoice_link` | `documents.invoice_id` (the archived sent copy) |
| `031_invoice_transaction_link` | `invoices.transaction_id` |
| `032_approve_stranded_solo_approvals` | decides the solo requests the old code left pending |
| `033_invoice_line_revenue_account` | `invoice_lines.revenue_account_code` per line |
| `034_invoice_entity_scope` | `invoices.entity_id` (+ backfill where one active entity) |
| `035_bug_reports` | `bug_reports`: the report row, its triage verdict, screenshot and issue link |

`/etc/ledger-chat/api.env` is `0600 root:root`, and the shell user cannot read
it, so source it under `sudo` — the alembic environment needs `DATABASE_URL`
from it:

```bash
ssh thebrick 'sudo -n bash -c "
  set -a
  . /etc/ledger-chat/api.env
  set +a
  cd /home/johnpellew/aa-run/api
  .venv/bin/python -m alembic current
  .venv/bin/python -m alembic upgrade head
  .venv/bin/python -m alembic current
"'
```

`psql` is **not** installed on the host, so do not plan to inspect the schema
with it; run alembic (as above) or ask the API. The health path is `/health`
on the API (port 8000) and `/health` on the gateway (port 3200) — there is no
`/api/v1/health`.

## The chat-memory store (AGMT, one per account)

`MEMORY_BACKEND=agmt` with `AGMT_URL=http://127.0.0.1:9120`, set in
`start-api.sh`. Account `ab0d01e1-eef2-4543-a465-401c507c7574` (john@kolega.ai)
owns:

```
/home/johnpellew/aa-agmt/accounts/<account-uuid>/
├── agmt.env        # AGMT_PORT=9120  (systemd reads it; no secrets, loopback bind)
└── store/          # records.json, texts.bin, idx.bin, norms.bin, val.bin, meta.json
```

`aa-agmt@.service` is a template: the instance name is the account id, the
store path comes from `%i`, the port from the account's `agmt.env`. To add an
account, give it a directory, an `agmt.env` with a free port, and
`systemctl enable --now aa-agmt@<uuid>`.

**Isolation, measured on the live store** (2026-11-28):

- a real `/api/v1/chat/message` turn wrote 2 rows (`[user]`, `[assistant]`) into
  `collection=ledger-chat:<session>` under the account's identity;
- `GET /api/list?identity=<other-uuid>` on that collection returned **0 rows**;
- a row written straight to the store as a second identity stayed invisible to
  the account (2 vs 1 rows, each seeing only its own);
- the store survived a service restart (rows still 3), and a chat turn still
  answered **200 with a reply while the store was stopped** — a dead memory
  backend degrades memory, not chat.

`AGMT_SHARED_ID` must stay **empty**. Setting it makes every turn readable by
anyone declaring the same shared scope, which is right for a team of
bookkeepers sharing one business and wrong for customers.

**The limit, stated plainly.** `AGMT_URL` is one URL per API process, so
"per-account" today means "this deployment serves one account". A second
account's turns would land in *this* store, identity-scoped but in the wrong
directory — one file holding two customers. That forces the next step when
account #2 arrives: per-account URL routing in `AgmtMemory.base_url()`, or one
API process per account. Measured cost of the second option: **416 MB RSS**
per store process (3 rows), 56 KB on disk.

## Deploying

```bash
rsync -azR --exclude=.venv --exclude=.env --exclude='*.pem' \
  <files> thebrick:/home/johnpellew/aa-run/
ssh thebrick 'sudo -n bash -c ". /etc/ledger-chat/api.env; cd /home/johnpellew/aa-run/api && .venv/bin/python -m alembic upgrade head"'   # when a revision is new
ssh thebrick 'sudo -n systemctl restart aa-api'   # add aa-ui when chat-ui/ changed
```

**`--exclude=.venv` is not optional.** `chat-ui/.venv` on this Mac is a macOS
venv whose `bin/python` is a symlink to a `/Users/...` path. One rsync of the
`chat-ui/` tree replaced the server's Linux venv with it, and `aa-ui` then
failed every start with `status=127` while the previously running process kept
answering — the failure only appeared at the next restart. Rebuild on the
server when it happens:

```bash
cd /home/johnpellew/aa-run/chat-ui && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

## Verifying a deployment

```bash
ssh thebrick '
  systemctl is-active aa-api aa-ui
  curl -s -o /dev/null -w "api %{http_code}\n" http://127.0.0.1:8000/health
  curl -s http://127.0.0.1:3000/api/health
  curl -s http://127.0.0.1:9120/health'
```

Then one real turn — the config endpoints prove configuration, not transport:

```bash
# login, then POST /api/v1/chat/message {session_id, message}
# expect: an answer, /api/v1/chat/llm-config -> key_source "katra-vault",
#         and the turn visible in the account's AGMT collection.
```

Rendering check (the report emails and the UI): drive Chrome with Playwright and
**look at the PNG** — `google-chrome --screenshot` returned no file on this box,
while `playwright` with `executable_path="/usr/bin/google-chrome"` did, and gave
the console errors alongside.

## The UI over TLS (why the PDF download warned)

The UI binds `0.0.0.0:3000`, which is plain HTTP. tailscale's `:443` and
`:9443` belong to other apps, so the ledger is published on a free port:

```bash
sudo tailscale serve --bg --https=4443 http://127.0.0.1:3000
# → https://thebrick.tail7c7eef.ts.net:4443  (Let's Encrypt cert for the ts.net name)
```

This is not only about the padlock. **Chrome warns "insecure download" on the
invoice PDF when the page is plain HTTP**, because the download is a blob that
inherits an http origin — there is no separate PDF URL to fix, so TLS on the
page is the fix. `tailscale serve status` audits the mapping; it lives in
tailscaled state and survives restarts.

`AA_BUILD` names the commit the page serves. It is **not** the checkout HEAD
(`~/aa-run` stays on an old commit forever): the deploy writes the sha to
`~/aa-run/BUILD` and `start-ui.sh` reads it. `server.py` injects it into the
page by replacing the `"__AA_BUILD__"` literal.

## The bug reporter and the fix worker (F62)

The reporter is `POST /api/v1/bug-reports`. `api.env` carries its wiring:

| Variable | Value |
|---|---|
| `JEV_VAULT_URL` / `_SECRET_ID` / `_SERVICE` / `_KEY_FILE` | the triage gate through the capability broker (`JEV API`) |
| `GITHUB_VAULT_*` | issue creation through the same broker, service `GITHUB` |
| `AGENTMAIL_INBOX` | `support@ledger-chat.com`, the address the copy is mailed from and to |
| `BUG_REPORT_GITHUB_REPO` / `BUG_REPORT_EMAIL` | target repo and recipient |
| `BUG_REPORT_REPORTER_SECRET` | HMAC key for the reporter fingerprint on the PUBLIC issue. Unset, the fingerprint is omitted: an unsalted digest of an email address is reversible, so it is never published. Generate with `openssl rand -hex 32`. |

**`JEV_VAULT_SERVICE="JEV API"` must keep its quotes.** systemd's
EnvironmentFile parses the space fine either way, but `set -a; . api.env` in a
probe script does not — it ran the word `API` as a command and silently
dropped the rest of the file.

The formance-mcp gateway (and any streamable-http bind) is authenticated by
`MCP_AUTH_TOKEN`, optionally replaced by the per-client registry
`MCP_AUTH_TOKENS=name:token:scope,...` (scopes `read`/`write`/`owner`; a
malformed entry fails startup). `run_script` is **owner-only**: `write` may
post a validated transaction but raw Numscript bypasses posting validation,
so only a token deliberately given `owner` scope may run a script.

The worker has its own env file and **its own clone**:

| Path | What |
|---|---|
| `/etc/ledger-chat/bugfix.env` | `0640 root:johnpellew`; `GITHUB_VAULT_*`, `BUGFIX_*`, `BUGFIX_TEST_PYTHON` |
| `/home/johnpellew/aa-work/agentic-accounting-v3` | the clone it fixes in — **never `~/aa-run`**, whose untracked launchers a `reset --hard` would destroy. `core.sshCommand` names the deploy key |
| `/home/johnpellew/aa-work/test-venv` | the interpreter the goal names for `pytest` |
| `/home/johnpellew/.bugfix-briefs/` | one evidence file per attempt |

The agent runs with `--permission-mode auto` inside that clone and gets **no
credentials**: the worker pushes the branch and opens the PR. There is no merge
call in the script. A pull request is the terminal state — the issue is then
labelled `needs-human`, which means "waiting on a person".

## Traps

- **Vault mode is a single env var.** Without `LLM_VAULT_URL` the app calls
  DeepSeek directly with no key and surfaces a 401. It is not a secret; it
  belongs with the vault block anyway.
- **The owner fallback has no credential in the source.** `chat-ui/server.py`
  used to default to `john@kolega.ai` / `TestAccounting123!`; it now refuses
  the owner service-account fallback unless `OWNER_EMAIL` and `OWNER_PASSWORD`
  are both set in `ui.env` *and* the password is not the retired default
  (`SEC-F14`). A refusal is logged at ERROR the first time a session-less
  caller needs the fallback; logged-in browsers never use it. The standard
  `docker-compose.yml` now passes both variables through to the chat-ui
  service, so a lab deployment gets the fallback only if its `.env` sets them.
- **`aa-run` is a checkout**: `git status` there is not the source of truth for
  what runs — the launchers and the databases are outside git.
- **AGMT binds loopback for customers** and the tailnet for the agent's own
  store. If a customer store ever binds off-host, `AGMT_TOKEN` must be set in
  both its `agmt.env` and `/etc/ledger-chat/api.env`.

## Deploy log

| Date | Build | Targets | Notes |
|---|---|---|---|
| 2026-12-06 | `9c8135a` | `~/aa-run`, `~/aa-run-mode-a` | Full `git archive origin/main` rsync into both trees (no `--delete`); both APIs and the UI/gateway units restarted. The DB was already at `051`, so `alembic upgrade head` was a no-op. Security: deployment settings now require an owner/admin resolved against the API, and the runtime API URL override is disabled unless `API_BASE_URL_ALLOWED_ORIGINS` names the target. Verified live: a forged cookie gets 401 on `POST /api/settings` and `GET/POST /api/llm-config`, and `api_base_url` is unchanged. Backup: `/home/johnpellew/aa-backups/pre-9c8135a-20261206T205848Z` (`code.tgz` + `db.dump`). |
| 2026-12-06 | `c88392d` | `~/aa-run`, `~/aa-run-mode-a` | Login throttle (migration `052`), SEC-F14 owner-credential removal, and the applicable cloud-main security ports (SEC-F1/F3/F4/F5/F6, SEC-DEP-1, SEC-F8–F10). Installed `pyjwt` + `defusedxml` in the shared venv and removed `python-jose`. **The live `ui.env` owner password was the retired published default and authenticated with 200; it was rotated** — new plaintext only in `/etc/ledger-chat/owner-password.txt` (0600 root), `ui.env` backed up to `/etc/ledger-chat/backup-2026-12-06/ui.env.pre-rotate`, UIs restarted. New password login 200, retired default 401, throttle 429 after 10 attempts with `Retry-After: 900`. Backup: `/home/johnpellew/aa-backups/pre-c88392d-20261206T211549Z`. **Tokens issued before the rotation remain valid until expiry (12h): rotate the JWT keys if the deployment was reachable by untrusted users.** |
