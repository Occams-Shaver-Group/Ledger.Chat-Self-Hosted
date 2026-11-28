# Rotating the live credentials (owner action)

The 2026-11-28 review made the repository fail closed — `docker-compose.yml`
now refuses to start without every secret, and `.env.example` documents
them all (findings 12/32). Two things remain, and both need the owner
because they touch live data:

1. The live Postgres cluster still uses the old default password
   (`accounting`), because its volume was initialised with it.
2. The Katra service keys inside the compose stack were seeded from
   literals and should be regenerated if that stack is ever used.

The data services are now bound to **127.0.0.1 only** (verified with
`ss -ltn` on 2026-11-28), so neither is reachable from the LAN/tailnet
until this rotation happens. Do the rotation to close the finding
properly.

## 1. Postgres password

Back up first — `pg_dumpall` inside the container, no host tooling needed:

```bash
ssh thebrick 'docker exec accounting-postgres pg_dumpall -U accounting' \
  > ~/backups/accounting-$(date +%F).sql
```

Then, with a generated password (`NEW=$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')`):

```bash
ssh thebrick "
  docker exec accounting-postgres psql -U accounting -d postgres \
    -c \"ALTER ROLE accounting WITH PASSWORD '\\$NEW'\";
  docker exec accounting-formance-pg psql -U accounting -d postgres \
    -c \"ALTER ROLE accounting WITH PASSWORD '\\$NEW'\";
  sed -i.bak 's/^DB_PASSWORD=.*/DB_PASSWORD='\\$NEW'/' ~/aa-run/.env
"
```

Then update the systemd API environment (it does not read `.env`):

```bash
ssh thebrick "
  sed -i.bak 's|postgresql+asyncpg://accounting:accounting@|postgresql+asyncpg://accounting:'\\$NEW'@|' \
    ~/aa-run/start-api.sh
  sudo -n systemctl restart aa-api
  sleep 6 && systemctl is-active aa-api && curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/health
"
```

Verify the books are still readable before walking away:

```bash
ssh thebrick "cd ~/aa-run/api && DATABASE_URL=postgresql+asyncpg://accounting:\$NEW@127.0.0.1:5432/accounting .venv/bin/python -c \"
import asyncio
from sqlalchemy import text
from src.config.database import get_session_factory
async def m():
    f=get_session_factory()
    async with f() as db:
        print('transactions:', (await db.execute(text('select count(*) from transactions'))).scalar())
asyncio.run(m())\""
```

Formance stores its own copy of the credential in its container env; if
you rotate the shared role, recreate it too:
`cd ~/aa-run && docker compose up -d --no-deps formance-ledger`.

## 2. Katra service keys (only if that compose stack is used)

```bash
ssh thebrick "cd ~/aa-run && \
  sed -i 's/^KATRA_API_KEY=.*/KATRA_API_KEY='\$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')'/' .env && \
  sed -i 's/^MCP_API_KEY=.*/MCP_API_KEY='\$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')'/' .env && \
  docker compose up -d --no-deps accounting-katra-server"
```

The API reads `KATRA_ADMIN_KEY` (or `KATRA_API_KEY`) from its own
environment — update `start-api.sh` with the same value or the memory
tool reports "not configured".

## Undo

`~/aa-run/.env`, `~/aa-run/start-api.sh.bak` and
`~/aa-run/docker-compose.yml.bak-pre-credentials` are the three files this
tranche touched on the host; every one has a `.bak` beside it.
