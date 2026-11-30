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
