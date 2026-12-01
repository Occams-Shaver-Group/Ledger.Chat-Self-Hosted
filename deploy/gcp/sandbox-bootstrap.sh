#!/usr/bin/env bash
# F5 — run on the sandbox VM as root after the code tree is unpacked.
#
#   sudo bash /srv/ledger-sandbox/deploy/gcp/sandbox-bootstrap.sh
#
# Fetches the sandbox secrets from Secret Manager, writes the root-only
# compose env, installs the Caddyfile and the reset units, builds and starts
# the stack, runs the three-company seed, and smoke-tests the UI/API.
# Idempotent for a rebuild; a failed step exits non-zero.
set -euo pipefail
umask 077

PROJECT="${GCP_PROJECT:-ledgerchat-516206}"
REPO_DIR="${LEDGER_SANDBOX_DIR:-/srv/ledger-sandbox}"
ENV_DIR="/etc/ledger-sandbox"
ENV_FILE="${ENV_DIR}/compose.env"
OWNER_EMAIL="${SANDBOX_OWNER_EMAIL:-sandbox-owner@ledger-chat.com}"

step() { printf 'sandbox-bootstrap: %s\n' "$*"; }

secret() {
  # secretAccessor grants versions.access, not secrets.describe; the access
  # call is the only read this bootstrap needs and is the least privilege.
  gcloud secrets versions access latest --project="$PROJECT" --secret="$1"
}

step "reading secrets"
DB_PASSWORD="$(secret sandbox-db-password)"
MINIO_PASSWORD="$(secret sandbox-minio-password)"
JWT_PRIVATE_RAW="$(secret sandbox-jwt-private)"
JWT_PUBLIC_RAW="$(secret sandbox-jwt-public)"
MCP_TOKEN="$(secret sandbox-mcp-token)"
KATRA_MONGO_PASS="$(secret sandbox-katra-mongo-pass)"
KATRA_MINIO_USER="$(secret sandbox-katra-minio-user)"
KATRA_MINIO_PASS="$(secret sandbox-katra-minio-pass)"
KATRA_API_KEY="$(secret sandbox-katra-api-key)"
MCP_API_KEY="$(secret sandbox-mcp-api-key)"
SANDBOX_LINK_SECRET="$(secret sandbox-link-secret)"
SANDBOX_REDEEM_SECRET="$(secret sandbox-redeem-secret)"
OWNER_PASSWORD="$(secret sandbox-owner-password)"
LLM_API_KEY="$(secret sandbox-llm-api-key)"
# Optional: the JEV triage key. The VM cannot reach thebrick's tailnet
# capability broker, so a direct provider key is used when this exists. A
# missing secret is not fatal: triage then fails closed (reports held).
JEV_API_KEY="$(secret sandbox-jev-api-key 2>/dev/null || true)"
# Optional: the sandbox's own GitHub issue-filing token. The VM cannot reach
# thebrick's tailnet broker; a missing secret is not fatal (reports stay held).
BUG_REPORT_GITHUB_TOKEN="$(secret sandbox-github-token 2>/dev/null || true)"

# The app expands literal \n in a one-line env value; keep the PEMs on one
# line so Compose's env parser cannot truncate them.
JWT_PRIVATE="$(printf '%s' "$JWT_PRIVATE_RAW" | python3 -c 'import sys; print(sys.stdin.read().replace("\\", "\\\\").replace("\n", "\\n"))')"
JWT_PUBLIC="$(printf '%s' "$JWT_PUBLIC_RAW" | python3 -c 'import sys; print(sys.stdin.read().replace("\\", "\\\\").replace("\n", "\\n"))')"

install -d -m 0700 "$ENV_DIR"
cat >"$ENV_FILE" <<EOF
DB_USER=accounting
DB_PASSWORD=${DB_PASSWORD}
DB_NAME=accounting
MINIO_USER=sandbox-minio
MINIO_PASSWORD=${MINIO_PASSWORD}
MINIO_PORT=9000
MINIO_CONSOLE_PORT=9001
KATRA_MONGO_PASS=${KATRA_MONGO_PASS}
KATRA_MINIO_USER=${KATRA_MINIO_USER}
KATRA_MINIO_PASS=${KATRA_MINIO_PASS}
KATRA_API_KEY=${KATRA_API_KEY}
MCP_API_KEY=${MCP_API_KEY}
MCP_AUTH_TOKEN=${MCP_TOKEN}
JWT_PRIVATE_KEY=${JWT_PRIVATE}
JWT_PUBLIC_KEY=${JWT_PUBLIC}
OWNER_EMAIL=${OWNER_EMAIL}
OWNER_PASSWORD=${OWNER_PASSWORD}
SANDBOX_OWNER_EMAIL=${OWNER_EMAIL}
SANDBOX_OWNER_PASSWORD=${OWNER_PASSWORD}
SANDBOX_LINK_SECRET=${SANDBOX_LINK_SECRET}
SANDBOX_REDEEM_SECRET=${SANDBOX_REDEEM_SECRET}
LLM_API_KEY=${LLM_API_KEY}
LLM_API_URL=https://api.deepseek.com/v1/chat/completions
LLM_MODEL=deepseek-flash
LLM_TIMEOUT=60
JEV_API_KEY=${JEV_API_KEY}
BUG_REPORT_GITHUB_TOKEN=${BUG_REPORT_GITHUB_TOKEN}
DISABLE_EXTERNAL_EGRESS=${DISABLE_EXTERNAL_EGRESS:-false}
SCHEDULER_ENABLED=0
KATRA_ENABLED=false
MEMORY_BACKEND=postgres
EOF
chmod 600 "$ENV_FILE"

# Compose auto-reads .env; the reset service runs from this directory and
# does not have to know the root-only path.
ln -sfn "$ENV_FILE" "${REPO_DIR}/.env"

step "installing Caddyfile and reset units"
install -m 0644 "${REPO_DIR}/deploy/gcp/Caddyfile" /etc/caddy/Caddyfile
install -m 0644 "${REPO_DIR}/deploy/sandbox/ledger-sandbox-reset.service" /etc/systemd/system/
install -m 0644 "${REPO_DIR}/deploy/sandbox/ledger-sandbox-reset.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable ledger-sandbox-reset.timer
install -d -m 0755 /var/log/ledger-sandbox /var/log/caddy

step "building and starting the stack"
cd "$REPO_DIR"
# A previous macOS tar could have left AppleDouble ._*.py files beside the
# Alembic revisions; they are not Python and must not reach the image.
find "$REPO_DIR" -name '._*' -delete
find "$REPO_DIR" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "$REPO_DIR" -name '*.pyc' -delete
dc() {
  docker compose \
    --env-file "$ENV_FILE" \
    -f docker-compose.yml \
    -f deploy/sandbox/docker-compose.sandbox.yml \
    --profile ui "$@"
}
dc up -d --build

step "waiting for the API"
for _ in $(seq 1 120); do
  if curl -fsS --max-time 3 http://127.0.0.1:8000/health >/dev/null 2>&1; then
    break
  fi
  sleep 5
done
curl -fsS --max-time 5 http://127.0.0.1:8000/health >/dev/null

step "seeding the three demo companies"
dc exec -T accounting-api python -m scripts.sandbox_seed

step "smoke-testing the UI"
for _ in $(seq 1 60); do
  if curl -fsS --max-time 3 http://127.0.0.1:3002/api/health >/dev/null 2>&1; then
    break
  fi
  sleep 3
done
curl -fsS --max-time 5 http://127.0.0.1:3002/api/health >/dev/null

step "reloading Caddy"
systemctl reload caddy

step "complete; the UI is on 127.0.0.1:3002, Caddy publishes sandbox.ledger-chat.com"
