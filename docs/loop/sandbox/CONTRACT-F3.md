# CONTRACT F3 — three demo companies, seed, nightly reset

Feature workspace: `docs/loop/sandbox/`. Depends on F1/F2.

## Goal

A fresh sandbox contains three credible, balanced demo companies — US, UK and
EU — with charts of accounts, bank accounts, opening capital, a few posted
journals and at least one unposted draft per company. A single reset command
returns the sandbox to that state.

## Boundaries — must NOT touch

- The signed-link flow (F1) or the guard decision table (F2).
- The website repository (F4) or GCP infrastructure (F5).
- Normal self-hosted compose behaviour; the sandbox gets an override file.
- Production data or the live website VM.

## Company specifications

Use these exact names so the top bar reads clearly and the data is obviously
fictional:

| Key | Name | Jurisdiction | Legal type | Framework | Currency | Tax | Fiscal year | COA template (resolved) | Bank |
|---|---|---|---|---|---|---|---|---|---|
| us | `DEMO — US Inc.` | US | `c_corp` | `us-gaap` | USD | `sales_tax`, register `CA` | `01-01` | `us_c_corp_accrual` | `Demo US Bank` |
| uk | `DEMO — UK Ltd` | GB | `limited_company` | `uk-gaap` | GBP | `vat`, number `GB999999999` | `04-06` | `uk_limited_company_vat` | `Demo UK Bank` |
| eu | `DEMO — EU GmbH` | DE | `eu_limited` | `ifrs` | EUR | `vat`, ID `DE999999999` | `01-01` | `eu_generic_ifrs` | `Demo EU Bank` |

Addresses are fictional: `1 Demo Street`, city `Demo City`, postcode
`00000`, country from the jurisdiction, email `demo@ledger-chat.com`, phone
`+00 0000 0000`. Company numbers are `DEMO-US`, `DEMO-UK`, `DEMO-EU`.
No real person, address, VAT number, bank account or company number.

## Seed script

`api/scripts/sandbox_seed.py` (inside the API image, so
`docker compose exec -T accounting-api python -m scripts.sandbox_seed` works).

Configuration:

| var | required | meaning |
|---|---|---|
| `API_BASE_URL` | no (`http://127.0.0.1:8000`) | API inside the compose network |
| `SANDBOX_OWNER_EMAIL` | yes | seed owner login |
| `SANDBOX_OWNER_PASSWORD` | yes | seed owner password |
| `SANDBOX_REDEEM_SECRET` | yes | `X-Sandbox-Seed-Secret` bypass for the guard |
| `SANDBOX_SEED_DATE` | no | `YYYY-MM-DD` override for deterministic tests |

Behaviour:

1. Poll `GET /health` until ready (60 s), then poll
   `FORNANCE_LEDGER_URL/_info` if set (60 s).
2. Ensure the owner exists and obtain its JWT: `POST /api/v1/auth/login`
   first; on 401, `POST /api/v1/auth/register` with the seed header and log in
   again. (Register answers 403, not 409, when the deployment already has
   users and the request carries no token — its admin check runs first — so
   login must come first.) A non-owner login is a hard error.
3. For each company, `GET /api/v1/entities/` and match by exact name. If
   absent, `POST /api/v1/entities/` with the fields above and:
   `setup: {tax_registrations: [...] (US only), bank_accounts: [{name, opening_balance: 0}]}`.
   If present but `setup_state != "complete"`, call
   `POST /api/v1/entities/{id}/setup` with the same setup. (The entity
   response does not expose `setup_state`: the seed probes the setup route,
   which resumes a partial setup and refuses a complete one with 409 "already
   set up" — treated as complete.) The setup route now applies
   `tax_registrations` too; without that, a resumed US company would never
   register its state.
4. Fetch `GET /api/v1/coa/?entity_id={id}`; map account `code` → `id`.
   Required codes: bank `1000`, revenue `4000`, expense `6400`, equity `3000`
   (fallback `3010`), and the company's own tax account: US `2200` (Sales Tax
   Payable), UK/EU `2210` (Output VAT). The US template's `2210` is Customer
   Deposits, so it must not be used for sales tax. If a required code is
   missing, fail with a message naming the entity and code; do not guess.
5. Create these journals with `POST /api/v1/transactions/?entity_id={id}`.
   Use deterministic idempotency keys:
   `uuid5(NAMESPACE_URL, f"ledger.chat/sandbox/{entity_id}/{slug}")`.
   Dates are relative to the seed date:
   - `opening-capital`, day -60: DR bank 1,500,000; CR equity 1,500,000.
   - `sale-1`, day -30: DR bank net+tax; CR revenue net 100,000; CR VAT/tax
     output `round(net * rate)`.
     Rates: US 8%, UK 20%, EU 19%.
   - `expense-1`, day -12: DR expense 30,000; CR bank 30,000.
   - `sale-2`, day -3: DR bank net+tax; CR revenue net 75,000; CR VAT/tax
     output `round(net * rate)`.
   Then post each with `POST /api/v1/transactions/{id}/post?entity_id={id}`.
   If the response is 409 `detail.type == "approval_required"`, approve the
   named approval with `POST /api/v1/approvals/{approval_id}/approve` and
   retry the post once. A 409 on create — the route's only 409, whose detail
   is `Idempotency key '<uuid>' already used by transaction '<id>'` — means
   the journal already exists: look it up by idempotency key via
   `GET /api/v1/transactions/` and post it only if still `draft`.
6. Create one **unposted** draft per company: `pending-1`, day -1, description
   `Pending approval — website project`, DR bank 90,000; CR revenue
   `round(90,000 / (1 + rate))`; CR VAT/tax output the remainder. Do not post
   it. This gives the visitor a draft to approve or reject.
7. Print one JSON summary line: `{"companies": [...], "journals_created": N,
   "drafts_left": 3, "status": "ok"}`. Exit non-zero on any failure.

Use `httpx.AsyncClient` with the seed header on every **API** request, but not
on the `/health` or Formance `/_info` probes: the bypass secret must never
reach another service. Never log the owner password or the JWT. The seed is
idempotent: running it twice must not duplicate a company or a journal.

## Reset

`deploy/sandbox/sandbox-reset.sh` (host script, also copied to the VM):

```sh
set -euo pipefail
cd /srv/ledger-sandbox
# 1. export a small analytics snapshot before the wipe (redemptions by day,
#    bug report count/status; no emails, no tokens) to
#    /var/log/ledger-sandbox/analytics-<UTC>.csv
# 2. docker compose --profile ui down -v
# 3. docker compose --profile ui up -d --build
# 4. wait for GET http://127.0.0.1:8000/health and the Formance _info
# 5. docker compose exec -T accounting-api python -m scripts.sandbox_seed
# 6. smoke: GET http://127.0.0.1:3002/api/health, GET /api/v1/entities/ as
#    the owner, assert exactly the three DEMO names; GET the trial balance
#    for each and assert it is balanced
# 7. log a one-line result; exit non-zero on failure
```

Install a systemd timer `ledger-sandbox-reset.timer` at 03:00 UTC daily with
`Persistent=true`; the service runs the script and logs to journald. A failed
reset must leave the log and a non-zero exit; do not silently retry a wipe.

## Compose override

`deploy/sandbox/docker-compose.sandbox.yml` overrides the base compose:

- `accounting-api`: `SANDBOX_MODE=1`, `ACCESS_TOKEN_TTL=28800`,
  `SCHEDULER_ENABLED=0`, `KATRA_ENABLED=false`, `MEMORY_BACKEND=postgres`,
  `BUG_REPORT_GITHUB_REPO=Occams-Shaver-Group/Ledger.Chat-Self-Hosted`,
  `BUG_REPORT_LABELS=bug,auto-fix,sandbox`, `BUG_REPORT_EMAIL=support@ledger-chat.com`,
  `FORNANCE_LEDGER_URL=http://formance-ledger:3068`, `LOG_LEVEL=info`.
  Remove the dev `./api:/app` bind mount (`volumes: !reset []`) so the image,
  not the checkout, is what runs.
- `chat-ui`: `SANDBOX_MODE=1`, `SANDBOX_SITE_URL=https://ledger-chat.com`,
  `SANDBOX_RESET_TIME=03:00 UTC` (F2's implemented variable; this contract
  first named it `SANDBOX_RESET_LABEL`), `COOKIE_SECURE=1`.
- Both: `restart: unless-stopped`, log rotation (`max-size: 10m`,
  `max-file: "3"`), memory limits (API 2g, UI 512m).
- Do not publish new ports; the UI stays `127.0.0.1:3002`, the API 8000.

`.env.sandbox.example` documents every required value (no real secrets).

## Success criteria

1. On a fresh database, the seed creates exactly three companies with the
   names, jurisdictions, currencies and COA templates above; each has a bank
   account and a complete COA.
2. Each company has **four** posted journals and one draft (the four in step 5
   plus `pending-1`); every trial balance is balanced; the P&L shows revenue
   and an expense; the bank account is non-zero. Step 5 lists four posts; this
   criterion is the one that was wrong, not the seed.
3. Running the seed twice adds no company and no journal (idempotent).
4. The reset script (dry-run mode at least) validates, shells clean under
   `bash -n`, and `docker compose config` accepts the override with a sample
   env.
5. The seed never logs the owner password or JWT; no real PII or real bank
   details are stored.
6. All API/chat-ui tests remain green; new tests cover the company specs,
   idempotency keys, amount arithmetic (VAT/tax rounding) and the seed's
   request sequence with a mocked HTTP transport.
7. `docker compose config` with the example env resolves the Katra-profile
   variables (the known interpolation trap) and does not expose secrets.

## Test commands

```sh
cd api && .venv/bin/python -m pytest tests/unit/test_sandbox_seed.py -q
cd api && .venv/bin/python -m pytest tests -q
cd chat-ui && .venv/bin/python -m pytest tests -q
bash -n deploy/sandbox/sandbox-reset.sh
docker compose -f docker-compose.yml -f deploy/sandbox/docker-compose.sandbox.yml --profile ui config >/dev/null
```
