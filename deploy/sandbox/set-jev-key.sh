#!/usr/bin/env bash
# Deposit the JEV provider key into the sandbox's Secret Manager and apply it
# to the running API. The key is read with no echo and never enters argv,
# shell history or the repository.
#
#   ./deploy/sandbox/set-jev-key.sh
#
# Overrides: GCP_PROJECT, JEV_SECRET_NAME, SANDBOX_IP, SSH_USER, SSH_KEY,
#            GCLOUD, CLOUDSDK_CONFIG, CLOUDSDK_PYTHON.
set -euo pipefail

PROJECT="${GCP_PROJECT:-ledgerchat-516206}"
SECRET="${JEV_SECRET_NAME:-sandbox-jev-api-key}"
VM_IP="${SANDBOX_IP:-34.89.26.12}"
SSH_USER="${SSH_USER:-johnpellew}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519_laptop}"

GCLOUD="${GCLOUD:-$HOME/google-cloud-sdk/bin/gcloud}"
export CLOUDSDK_CONFIG="${CLOUDSDK_CONFIG:-$HOME/.config/gcloud-sandbox}"
export CLOUDSDK_PYTHON="${CLOUDSDK_PYTHON:-$HOME/agentic-accounting-v3/api/.venv/bin/python}"

printf 'JEV API key (hidden, then Enter): '
read -r -s KEY; echo
if [ -z "$KEY" ]; then
  echo "No key entered - nothing stored."
  exit 1
fi

if "$GCLOUD" secrets describe "$SECRET" --project="$PROJECT" >/dev/null 2>&1; then
  printf '%s' "$KEY" | "$GCLOUD" secrets versions add "$SECRET" \
    --project="$PROJECT" --data-file=- >/dev/null
  echo "Stored a new version of $SECRET in $PROJECT."
else
  printf '%s' "$KEY" | "$GCLOUD" secrets create "$SECRET" \
    --project="$PROJECT" --replication-policy=automatic --data-file=- >/dev/null
  echo "Created $SECRET in $PROJECT."
fi
unset KEY

echo "Applying on $VM_IP (the key is re-read from Secret Manager there)..."
ssh -i "$SSH_KEY" -o IdentitiesOnly=yes "$SSH_USER@$VM_IP" 'sudo -n bash -s' <<'APPLY'
set -euo pipefail
PROJECT=ledgerchat-516206
SECRET=sandbox-jev-api-key
ENV_FILE=/etc/ledger-sandbox/compose.env

KEY="$(gcloud secrets versions access latest --project="$PROJECT" --secret="$SECRET")"
if [ -z "$KEY" ]; then
  echo "Secret $SECRET is empty; nothing applied."
  exit 1
fi

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
grep -v '^JEV_API_KEY=' "$ENV_FILE" > "$tmp" || true
printf 'JEV_API_KEY=%s\n' "$KEY" >> "$tmp"
chmod 600 "$tmp"
mv "$tmp" "$ENV_FILE"
unset KEY

cd /srv/ledger-sandbox
export COMPOSE_FILE=docker-compose.yml:deploy/sandbox/docker-compose.sandbox.yml
docker compose --profile ui --env-file "$ENV_FILE" up -d accounting-api

configured="$(docker exec accounting-api python -c \
  'from src.services.triage_service import configured; print("true" if configured() else "false")')"
echo "jev_configured=$configured"
if [ "$configured" != "true" ]; then
  echo "WARNING: JEV still reports unconfigured - rebuild the API image with the direct-key code."
  exit 1
fi

echo "Triage probe (one small JEV call):"
docker exec accounting-api python -c '
import asyncio
import sys

from src.services.triage_service import triage

v = asyncio.run(triage("The Save button does nothing after I edit an invoice."))
print("decision=%s score=%s layer=%s" % (v.decision, v.score, v.layer))
print("note=%s" % v.note)
# A scored verdict proves the key works; an unscored one means the key or the
# provider is broken, and the script must not report success.
sys.exit(0 if v.score is not None else 1)
'
APPLY
