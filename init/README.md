# `init/` — Postgres first-boot hook

This directory is mounted at `/docker-entrypoint-initdb.d` inside the
`postgres` service. Postgres runs `*.sql` and `*.sh` files found here **once**,
when the data volume is created, and never again.

Nothing runs by default: the repository ships no seed SQL, because the schema
is created by Alembic (`api/docker-entrypoint.sh` runs `alembic upgrade head`
before the API starts). Put a file here only if you need something that must
happen before the first migration — and remember it will not re-run on an
existing volume.
