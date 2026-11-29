# Deploying F63 — the runbook

Production: `ledger.chat` on thebrick. API and UI run as **systemd services**,
not containers:

| | |
|---|---|
| `aa-api.service` | `~/aa-run/start-api.sh` → uvicorn `src.index:app` on :8000 |
| `aa-ui.service` | `~/aa-run/start-ui.sh` → uvicorn `server:app` on :3000 |
| `accounting-postgres` | container, `127.0.0.1:5432`, db `accounting` |
| config | `/etc/ledger-chat/{api,ui}.env` (root 0600), JWT keys via `LoadCredential=` |
| build marker | `~/aa-run/BUILD` (read by `start-ui.sh` into `AA_BUILD`) |

At deploy time the live tree was at `1a2956fd` (F42) **with 12k lines of
uncommitted changes** — the deployed code is the working tree, rsynced over the
checkout without committing. It differs from origin/main in 186 files (F63 plus
older drift), and **no live-only file was newer than origin/main**: there were no
hotfixes to preserve. `start-api.sh` / `start-ui.sh` / `BUILD` / logs are
untracked live-only files and must survive (rsync **without** `--delete`).

## The steps

1. **Backups** — `pg_dump -Fc` of `accounting` and a tar of `~/aa-run` (venvs
   excluded), both under `~/backups/` with a timestamp.
2. **Stage** — `git archive origin/main | tar -x -C /tmp/aa-deploy` from the live
   checkout, which already has the remote and all our commits.
3. **Stop** `aa-api` and `aa-ui`.
4. **Sync** `/tmp/aa-deploy/` → `~/aa-run/` with `rsync -rc --exclude .venv
   --exclude __pycache__ --exclude .git`, **no `--delete`**.
5. **Migrate** 035 → 038 with the live venv and the live database
   (`sudo -n systemctl stop/start`; the SSH user has passwordless sudo):
   `cd ~/aa-run/api && DATABASE_URL=... .venv/bin/python -m alembic upgrade head`.
   The migrations are additive: 036 adds three columns with server defaults and
   two tables, 037 drops a CHECK, 038 alters `invoice_lines` and backfills
   `vat_rate_bp` from the four legacy labels (and refuses rather than truncate
   anything it cannot express).
6. **Seed the 14 tax rates** — F63-2 ships the seed as a *service*, not a
   migration, so the deploy must run `seed_tax_jurisdictions` once
   (idempotent: `(14, 0)` on a fresh database, `(0, 14)` on a repeat).
7. **Start** `aa-api`, then `aa-ui`; wait for both to answer.
8. **Update** `~/aa-run/BUILD` to the deployed commit.
9. **Smoke checks** — schema is 038; the live entity gained
   `GB / vat / accrual`; the API's health route answers; the UI's root answers;
   `GET /api/v1/entities` is 401 without a token (the guard is still on); an
   invoice list for the entity is unchanged in count and totals.

## Rollback

- **Code only, schema migrated**: the old code runs against 036–038 (the new
  columns have server defaults; the dropped legal-type CHECK was narrower than
  the validator). Restore the tree from the backup tar and restart.
- **Anything wrong with the data or the migration**: restore the dump
  (`pg_restore --clean --if-exists` into `accounting`), restore the tree, start
  the old services. The dump was taken before the migration and is the source of
  truth.
- The 038 downgrade refuses when a line holds a rate the four-label CHECK cannot
  express (by design — it will not truncate 8.25%). A rollback therefore goes
  through the dump, not through `alembic downgrade`.

## Known follow-ups after this deploy

- `POST /api/v1/bank/accounts` still writes an unscoped GBP account row.
- Cash-basis report recognition needs payment allocation (the reports refuse
  rather than fake it).
- The live entity is UK; nobody has yet created a US or EU company through the
  new setup flow — that is the first real exercise of F63-3/4/4b/4c.


## The deploy that happened — 2026-11-29 20:49–20:52 UTC

Commit `5ed939d`. Backups: `~/backups/accounting-pre-f63-20261129-204954.dump`
and `~/backups/aa-run-pre-f63-20261129-204954.tgz`.

| Check | Result |
|---|---|
| alembic | 035 → 036 → 037 → 038, `current = 038 (head)` |
| seed | `(14, 0)` |
| `/health` (API) | 200 |
| UI root | 200; a live tailnet session hit `/api/session` and `/api/health` 200 |
| `GET /api/v1/entities` no token | **401** (guard intact) |
| `GET …/setup-options` no token | **200**, profiles `GB US DE FR IE NL`, US states `CA FL NY OH TX WA` |
| live entity | `Acme Trading Ltd` → GB / vat / accrual / GBP (036 backfilled it) |
| `invoice_lines` | 3 rows, **0** with NULL `vat_rate_bp` (038 backfilled all) |
| data, pre-dump vs live | invoices `3 / 1,920,000 / 320,000`, transactions `21 / 5,171,060`, postings `53 / 5,171,060` — **identical** |

The temporary comparison database was dropped; the pre-deploy dump remains as the
rollback source.
