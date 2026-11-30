# Deploying F64 — the record

Deployed **2026-11-30 08:45–08:50 UTC** by following the F63 runbook
(`docs/loop/f63/DEPLOY-F63.md`) with the F64 additions below.

| | |
|---|---|
| Commit | `4667e7a` — `feat(F64-2d): …` (all of F64-1/2a–2d/3a–3c-2) |
| Before | production schema **038**, API from `1a2956fd` (F42) plus the F63 working tree |
| After | schema **046**, `aa-api` and `aa-ui` restarted, `~/aa-run/BUILD` = `4667e7a` |
| Backups | `~/backups/accounting-pre-f64-20261130-084535.dump` (1.8 MB), `~/backups/aa-run-pre-f64-20261130-084616.tgz` (61 MB, venvs excluded) |

## Steps that ran

1. Backups above (`pg_dump -Fc`; tree tar).
2. Staged `git archive origin/main` from `~/aa-work/agentic-accounting-v3`
   into `/tmp/aa-deploy`.
3. Stopped `aa-api` and `aa-ui`.
4. `rsync -rc --exclude .venv --exclude __pycache__ --exclude .git` into
   `~/aa-run/` **without `--delete`**: `start-api.sh`, `start-ui.sh`, `BUILD`,
   logs and `documents/` survive.
5. Installed the one new dependency into the live venv:
   `~/aa-run/api/.venv/bin/pip3 install "saxonche>=12"` → SaxonC 13.1.1
   (`lxml` 6.1.3 and `pypdf` 6.20.0 were already present).
6. `alembic upgrade head` with `DATABASE_URL` from `/etc/ledger-chat/api.env`:
   **038 → 039 → 040 → 041 → 042 → 043 → 044 → 045 → 046**. All additive
   (contacts scope, e-invoice fields, FX columns, entity name reuse, the three
   settlement/revaluation tables).
7. Started `aa-api` (health 200) and `aa-ui` (root 200); updated `BUILD`.

## Smoke checks

| Check | Result |
|---|---|
| `/health` (API, 127.0.0.1:8000) | **200** |
| UI root (127.0.0.1:3000) | **200** |
| `GET /api/v1/entities` without a token | **401** (guard intact) |
| OpenAPI contains `/e-invoice`, `factur-x`, `bill-revaluations` | yes |
| `alembic_version` | **046** |
| Contacts scoped by migration 039 | 16/16 have `entity_id` |
| Live rows | 2 entities, 3 invoices (all drafts), 21 transactions |

The live invoices are drafts, so the e-invoice/factur-x routes correctly
refuse them (`e_invoice_not_issued`). Validation on the live book was proven
on a data clone before the deploy: all three invoices pass XSD + Schematron in
both syntaxes once issued.

## Rollback

- **Code only**: restore `~/backups/aa-run-pre-f64-20261130-084616.tgz` over
  `~/aa-run` (venvs excluded), restart both services. The old code is
  forward-compatible with 046 for reads, but do not rely on that: the dump is
  the source of truth.
- **Data**: `pg_restore --clean --if-exists` the dump into `accounting`, then
  restore the tree and restart. No F64 migration has a destructive downgrade
  path worth using.

## Known follow-ups

- Live buyers lack postal addresses, so the e-invoice Python gate refuses
  their invoices (`the buyer has no address line`). That is data, not code.
- Entity countries store `United Kingdom`; generation normalises to `GB`, the
  stored value is untouched.
- Buyer addresses/IBANs and the `payment_means_code` path: an invoice with a
  credit-transfer means code and no account identifier fails CII-SR-470 /
  BR-61; no live invoice carries a means code yet.
- Deploy weight: the image/venv now carries `saxonche` (~105 MB) and the
  vendored validation artefacts (~4.8 MB).

## Addendum 2026-11-30 09:46–09:52 UTC — F62-2e, the read-back path

Code-only. Commit `0baff54` (on top of the F64 docs commit `47e4fad`), no
migration; schema stays **046**.

| | |
|---|---|
| What | `GET /api/v1/bug-reports/{id}` and `/{id}/screenshot`; the worker reads the stored row and takes issues **oldest first** |
| Backups | `~/backups/aa-run-pre-f62-2e-20261130-094559.tgz` (140 MB) |
| Env | `BUGFIX_WORKER_TOKEN` appended to `/etc/ledger-chat/api.env`; `BUGFIX_API_URL` + `BUGFIX_API_TOKEN` (same 64-hex value) to `/etc/ledger-chat/bugfix.env`; `aa-api` restarted |
| Deploy | `git archive origin/main` from `~/aa-work` → rsync into `~/aa-run` (no `--delete`); `BUILD` = `0baff54` |

Smoke checks (live, report #12 `aaca8187-…`):

| Check | Result |
|---|---|
| `GET /api/v1/bug-reports/{id}` with `X-Bugfix-Worker-Token` | **200** — issue 12, 2 failed requests, `screenshot_present: true` |
| `GET …/screenshot` with the token | **200**, `image/png`, **568,083 bytes**, PNG 2395×1516 RGBA |
| same GET without a token | **401** |
| `POST /api/v1/bug-reports` without a JWT | **401** (the service token cannot submit) |
| worker `--dry-run` (new code, brief dir in `/tmp`) | picked **#11 before #12**; read the stored report; wrote `screenshot.png` (412,784 bytes) beside the brief |

The first mount answered the worker with 401: `index.py` included the router
with a blanket `get_current_user`, which ran before the route's own dependency.
The router is now included without it — the POST declares its own auth — and a
regression test removes the test override to prove the token alone reaches the
route.

Rollback: restore the tar over `~/aa-run` and remove the two env additions;
restart `aa-api`. No data change.

### Capture hardening (2026-11-30 12:34 UTC) — commit `9a3aad2`

Code-only; no migration. `aa-api` and `aa-ui` restarted, `BUILD` = `9a3aad2`,
`~/aa-work` reset to `origin/main` so the next worker tick runs the new script.

- The bug button now wraps **XMLHttpRequest** as well as fetch; a failed
  request keeps a whitespace-collapsed, redacted ≤200-char copy of the error
  text (JSON/text only, ≤100 KB), read via `resp.clone()` so the caller's body
  is untouched.
- The capture buffer is mirrored to `sessionStorage` (redacted lines only) and
  cleared only when a report is filed — reloading the broken view no longer
  erases the evidence.
- The detail is rendered into the issue excerpt (server-side `redact()` again,
  600-char line) and into the worker's brief.

| Check | Result |
|---|---|
| Playwright replay, real page (local server, identical bytes) | PDF 422 recorded with detail and `Bearer <redacted-jwt>`; XHR 500 recorded with detail; both survive `reload()`; `clearBugCapture()` empties memory + storage |
| api | **2783 passed / 52 skipped** |
| chat-ui | **159 passed** |
| live hashes vs HEAD | `chat-ui/index.html` `5f853335…`, `bug_report_service.py` `7e165fe7…` — identical |
| live | api `/health` 200, ui `/` 200, `APP_BUILD` = `9a3aad2` |
