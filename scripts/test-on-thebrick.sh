#!/usr/bin/env bash
# Run the api test suite ON THEBRICK — the host that actually has the
# environment-gated dependencies: a real Postgres, a real Formance ledger,
# tesseract, pdftotext and a working RS256 crypto stack.
#
# Locally those tests skip (13 of them before the 2026-11-28 audit); this
# script is how you prove they still pass instead of trusting the skip.
#
#   ./scripts/test-on-thebrick.sh                 # whole suite
#   ./scripts/test-on-thebrick.sh tests/live -q   # one path
#
# It never touches production data: the tests use their own SQLite/mocked
# sessions, except the live suites, which create throwaway ledgers.
set -euo pipefail

HOST="${HOST:-thebrick}"
REMOTE="${REMOTE:-/home/johnpellew/aa-run}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGETS="${*:-tests}"

echo "==> syncing tests to $HOST:$REMOTE/api"
# -R with a RELATIVE source keeps the api/tests layout on the remote; an
# absolute source would mirror the whole local path (and silently leave the
# remote tests stale).
(cd "$REPO" && rsync -azR api/tests "$HOST:$REMOTE/")

echo "==> running: pytest $TARGETS"
ssh "$HOST" "cd $REMOTE/api && \
  if [ ! -x /tmp/aa-test-venv/bin/python ]; then \
    .venv/bin/python -m venv /tmp/aa-test-venv && \
    echo '$REMOTE/api/.venv/lib/python3.12/site-packages' \
      > /tmp/aa-test-venv/lib/python3.12/site-packages/aa-run-api.pth; \
  fi && \
  /tmp/aa-test-venv/bin/python -m pip install -q pytest pytest-asyncio aiosqlite && \
  FORNANCE_LEDGER_URL=http://127.0.0.1:3068 \
  TEST_SCHEMA_DATABASE_URL=postgresql+asyncpg://accounting:accounting@127.0.0.1:5432/accounting \
  PYTHONPATH=\$PWD /tmp/aa-test-venv/bin/python -m pytest $TARGETS -q -rs -p no:cacheprovider"
