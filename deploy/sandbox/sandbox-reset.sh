#!/usr/bin/env bash
# F3 — nightly reset of the public Ledger.Chat sandbox.
#
#   deploy/sandbox/sandbox-reset.sh            wipe, rebuild, seed, smoke-test
#   deploy/sandbox/sandbox-reset.sh --dry-run  print the plan; touch nothing
#
# Run it on the sandbox VM (systemd timer ledger-sandbox-reset.timer, 03:00
# UTC). `set -eEuo pipefail` plus the ERR trap make every failure non-zero and
# leave a one-line reason in journald: a failed reset must never look like a
# quiet one, and it must never silently retry a wipe.
#
# Environment (all optional, defaults below):
#   LEDGER_SANDBOX_DIR         compose project directory   /srv/ledger-sandbox
#   LEDGER_SANDBOX_LOG_DIR     analytics snapshot directory /var/log/ledger-sandbox
#   LEDGER_SANDBOX_HEALTH_TIMEOUT  seconds to wait for the API  180
#   API_PORT / UI_PORT / FORNANCE_PORT  published loopback ports (from .env)
#
# The stack is started with deploy/sandbox/docker-compose.sandbox.yml through
# COMPOSE_FILE, so the plain `docker compose --profile ui ...` commands in the
# contract use the sandbox override.
set -eEuo pipefail

readonly SCRIPT_NAME="ledger-sandbox-reset"
readonly REPO_DIR="${LEDGER_SANDBOX_DIR:-/srv/ledger-sandbox}"
readonly LOG_DIR="${LEDGER_SANDBOX_LOG_DIR:-/var/log/ledger-sandbox}"
readonly HEALTH_TIMEOUT_SECONDS="${LEDGER_SANDBOX_HEALTH_TIMEOUT:-180}"
readonly COMPOSE_OVERRIDE="deploy/sandbox/docker-compose.sandbox.yml"

step() {
  printf '%s: %s\n' "$SCRIPT_NAME" "$*"
}

usage() {
  printf 'usage: %s [--dry-run]\n' "$0"
}

MODE="reset"
case "${1:-}" in
  --dry-run) MODE="dry-run" ;;
  "") ;;
  -h | --help)
    usage
    exit 0
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac

# ---------------------------------------------------------------------------
# Dry run — print every step and exit without touching Docker or the disk.
# ---------------------------------------------------------------------------
if [ "$MODE" = "dry-run" ]; then
  cat <<EOF
${SCRIPT_NAME} — DRY RUN, no Docker command will be executed.

  1. cd ${REPO_DIR}
     export COMPOSE_FILE=docker-compose.yml:${COMPOSE_OVERRIDE}
  2. Export the analytics snapshot (no emails, no tokens) to
     ${LOG_DIR}/analytics-<UTC>.csv:
       docker compose exec -T postgres psql -U "\$POSTGRES_USER" -d "\$POSTGRES_DB"
         COPY (redemptions by day + bug reports by status) TO STDOUT WITH CSV HEADER
  3. docker compose --profile ui down -v
  4. docker compose --profile ui up -d --build
  5. wait for GET http://127.0.0.1:\${API_PORT:-8000}/health
     and GET http://127.0.0.1:\${FORNANCE_PORT:-3068}/_info
  6. docker compose exec -T accounting-api python -m scripts.sandbox_seed
  7. smoke test:
       GET http://127.0.0.1:\${UI_PORT:-3002}/api/health (backend connected)
       POST /api/v1/auth/login as SANDBOX_OWNER_EMAIL
       GET /api/v1/entities/ — exactly DEMO — US Inc., DEMO — UK Ltd, DEMO — EU GmbH
       GET /api/v1/reports/formance/trial-balance for each — identity_ok,
       total debits == credits, and cross_check.ok (Formance == Postgres)
  8. log one result line; a failure exits non-zero and leaves the reason above.
EOF
  exit 0
fi

# ---------------------------------------------------------------------------
# Real reset
# ---------------------------------------------------------------------------
AUTH_CONFIG=""
on_error() {
  local status=$?
  # Deliberately not ${BASH_COMMAND}: an ERR inside the login step must never
  # put the expanded request (and the owner password) into journald.
  if [ -n "$AUTH_CONFIG" ]; then
    rm -f "$AUTH_CONFIG"
  fi
  step "FAILED (exit ${status}) at line ${BASH_LINENO[0]}"
  exit "$status"
}
trap on_error ERR

for tool in docker curl python3; do
  command -v "$tool" >/dev/null 2>&1 || {
    step "$tool is required but not on PATH"
    exit 1
  }
done

cd "$REPO_DIR"

export COMPOSE_FILE="docker-compose.yml:${COMPOSE_OVERRIDE}"
API_URL="http://127.0.0.1:${API_PORT:-8000}"
UI_HEALTH_URL="http://127.0.0.1:${UI_PORT:-3002}/api/health"
FORNANCE_INFO_URL="http://127.0.0.1:${FORNANCE_PORT:-3068}/_info"

step "starting reset in ${REPO_DIR}"

# ---------------------------------------------------------------------------
# 1. Analytics snapshot BEFORE the wipe (no emails, no tokens).
# ---------------------------------------------------------------------------
export_analytics() {
  mkdir -p "$LOG_DIR"
  local stamp file partial
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  file="${LOG_DIR}/analytics-${stamp}.csv"
  partial="${file}.tmp"

  # psql's command tag ("COPY 12") can share stdout with the CSV; drop that
  # one line so the snapshot is pure CSV. No data row can look like it.
  docker compose exec -T postgres sh -c \
    'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1' \
    <<'SQL' | sed '/^COPY [0-9][0-9]*$/d' >"$partial"
COPY (
  SELECT 'redemptions_by_day' AS metric,
         date_trunc('day', redeemed_at)::date::text AS key,
         count(*)::bigint AS count
    FROM sandbox_redemptions
   GROUP BY 1, 2
  UNION ALL
  SELECT 'bug_reports_by_status' AS metric,
         status AS key,
         count(*)::bigint AS count
    FROM bug_reports
   GROUP BY 1, 2
   ORDER BY 1, 2
) TO STDOUT WITH CSV HEADER;
SQL

  mv "$partial" "$file"
  step "analytics snapshot: ${file}"
}

# ---------------------------------------------------------------------------
# 2-3. Wipe both stores and rebuild the stack.
# ---------------------------------------------------------------------------
compose_down() {
  docker compose --profile ui down -v
}

compose_up() {
  local attempt
  # The first boot after `down -v` is the fragile one: the API runs its
  # migrations there. Retry the whole bring-up instead of aborting with the
  # stack half-started — Compose creates dependents before the API is healthy
  # and skips them when that gate fails, which leaves formance/gateway in
  # "Created" and every Formance report returning 500.
  for attempt in 1 2 3; do
    if docker compose --profile ui up -d --build; then
      # A cheap second pass starts anything the first pass skipped.
      docker compose --profile ui up -d
      return 0
    fi
    step "compose up failed (attempt ${attempt}/3); retrying in 15s"
    sleep 15
  done
  return 1
}

wait_for_url() {
  local name="$1" url="$2" deadline
  deadline=$((SECONDS + HEALTH_TIMEOUT_SECONDS))
  until curl -fsS -o /dev/null --max-time 5 "$url"; do
    if ((SECONDS >= deadline)); then
      step "FAILED: ${name} did not answer at ${url} within ${HEALTH_TIMEOUT_SECONDS}s"
      return 1
    fi
    sleep 3
  done
  step "${name} is up"
}

# The ports the base compose publishes are configurable (${API_PORT:-8000}
# etc.), so ask Docker what it actually bound instead of assuming the default.
published_port() {
  local service="$1" target="$2" fallback="$3" line
  line="$(docker compose port "$service" "$target" 2>/dev/null | tail -n 1)" || true
  if [[ "$line" =~ :([0-9]+)$ ]]; then
    printf '%s' "${BASH_REMATCH[1]}"
  else
    printf '%s' "$fallback"
  fi
}

bind_published_ports() {
  API_URL="http://127.0.0.1:$(published_port accounting-api 8000 "${API_PORT:-8000}")"
  UI_HEALTH_URL="http://127.0.0.1:$(published_port chat-ui 3000 "${UI_PORT:-3002}")/api/health"
  FORNANCE_INFO_URL="http://127.0.0.1:$(published_port formance-ledger 3068 "${FORNANCE_PORT:-3068}")/_info"
}

wait_for_stack() {
  wait_for_url "accounting API" "${API_URL}/health"
  wait_for_url "Formance ledger" "${FORNANCE_INFO_URL}"
}

# ---------------------------------------------------------------------------
# 4-5. Seed inside the API image.
# ---------------------------------------------------------------------------
seed() {
  docker compose exec -T accounting-api python -m scripts.sandbox_seed
}

# ---------------------------------------------------------------------------
# 6. Smoke test: UI health, owner login, exactly three companies, balanced.
# ---------------------------------------------------------------------------
smoke_test() {
  local ui_health login_body token entities names expected ids today
  local entity_id balanced

  ui_health="$(curl -fsS --max-time 10 "$UI_HEALTH_URL")"
  printf '%s' "$ui_health" | python3 -c '
import json, sys
body = json.load(sys.stdin)
if body.get("status") != "ok":
    raise SystemExit("chat-ui health status is not ok")
if body.get("backend") != "connected":
    raise SystemExit("chat-ui cannot reach the accounting API")
'

  login_body="$(
    SANDBOX_OWNER_EMAIL="$(docker compose exec -T accounting-api printenv SANDBOX_OWNER_EMAIL)" \
      SANDBOX_OWNER_PASSWORD="$(docker compose exec -T accounting-api printenv SANDBOX_OWNER_PASSWORD)" \
      python3 -c '
import json, os
print(json.dumps({
    "email": os.environ["SANDBOX_OWNER_EMAIL"],
    "password": os.environ["SANDBOX_OWNER_PASSWORD"],
}))
'
  )"
  # The body goes over stdin (`--data @-`), not argv: the owner password must
  # not be readable from the process list while the login runs.
  token="$(
    printf '%s' "$login_body" |
      curl -fsS --max-time 15 -X POST "${API_URL}/api/v1/auth/login" \
        -H 'Content-Type: application/json' --data @- |
      python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])'
  )"

  # A 0600 config file keeps the JWT out of curl's argv and the process list.
  AUTH_CONFIG="$(mktemp)"
  chmod 600 "$AUTH_CONFIG"
  printf 'header = "Authorization: Bearer %s"\n' "$token" >"$AUTH_CONFIG"

  entities="$(
    curl -fsS --max-time 15 -K "$AUTH_CONFIG" "${API_URL}/api/v1/entities/"
  )"
  names="$(
    printf '%s' "$entities" |
      python3 -c 'import json, sys; print("\n".join(sorted(e["name"] for e in json.load(sys.stdin))))'
  )"
  expected="$(
    printf '%s\n' "DEMO — EU GmbH" "DEMO — UK Ltd" "DEMO — US Inc." | LC_ALL=C sort
  )"
  if [ "$names" != "$expected" ]; then
    step "FAILED: company names do not match the three DEMO companies"
    printf 'expected:\n%s\ngot:\n%s\n' "$expected" "$names" >&2
    return 1
  fi
  step "smoke: exactly the three DEMO companies are present"

  ids="$(
    printf '%s' "$entities" |
      python3 -c 'import json, sys; print("\n".join(e["id"] for e in json.load(sys.stdin)))'
  )"
  today="$(date -u +%F)"
  while IFS= read -r entity_id; do
    [ -n "$entity_id" ] || continue
    # The ledger-derived trial balance (a GET, with the Postgres cross-check):
    # identity_ok proves debits == credits in Formance, and cross_check.ok
    # proves the mirror agrees with Postgres.
    if ! balanced="$(
      curl -fsS --max-time 30 -G "${API_URL}/api/v1/reports/formance/trial-balance" \
        -K "$AUTH_CONFIG" \
        --data-urlencode "entity_id=${entity_id}" \
        --data-urlencode "as_at=${today}" |
        python3 -c '
import json, sys

body = json.load(sys.stdin)
report = body["report"]
if report.get("report") != "trial_balance":
    raise SystemExit("unexpected report payload")
if not report.get("identity_ok"):
    raise SystemExit("trial balance identity_ok is false")
if report["total_debits"] != report["total_credits"]:
    raise SystemExit("trial balance totals differ")
if body["identities"]["identity_ok"] is not True:
    raise SystemExit("identities.identity_ok is not true")
if body["cross_check"]["ok"] is not True:
    raise SystemExit("the Formance trial balance does not reconcile to Postgres")
print("yes")
'
    )"; then
      step "FAILED: the trial balance for ${entity_id} is not balanced or does not reconcile"
      return 1
    fi
    if [ "$balanced" != "yes" ]; then
      step "FAILED: the trial balance for ${entity_id} returned no verdict"
      return 1
    fi
  done <<<"$ids"
  rm -f "$AUTH_CONFIG"
  AUTH_CONFIG=""
  step "smoke: every trial balance is balanced and reconciles to Postgres"
}

# ---------------------------------------------------------------------------
# 7. The reset itself.
# ---------------------------------------------------------------------------
export_analytics
compose_down
compose_up
bind_published_ports
wait_for_stack
seed
smoke_test

step "OK $(date -u +%Y-%m-%dT%H:%M:%SZ) — three companies seeded, every trial balance balanced"
