#!/usr/bin/env bash
# Deposit the sandbox's GitHub token into Secret Manager and apply it to the
# running API. The token is read with no echo and never enters argv, shell
# history or the repository.
#
#   ./deploy/sandbox/set-github-token.sh
#
# The token must be a fine-grained PAT with Issues: write on
# Occams-Shaver-Group/Ledger.Chat-Self-Hosted (and Metadata: read).
# Overrides: GCP_PROJECT, GITHUB_SECRET_NAME, SANDBOX_IP, SSH_USER, SSH_KEY,
#            GCLOUD, CLOUDSDK_CONFIG, CLOUDSDK_PYTHON.
set -euo pipefail

PROJECT="${GCP_PROJECT:-ledgerchat-516206}"
SECRET="${GITHUB_SECRET_NAME:-sandbox-github-token}"
VM_IP="${SANDBOX_IP:-34.89.26.12}"
SSH_USER="${SSH_USER:-johnpellew}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519_laptop}"

GCLOUD="${GCLOUD:-$HOME/google-cloud-sdk/bin/gcloud}"
export CLOUDSDK_CONFIG="${CLOUDSDK_CONFIG:-$HOME/.config/gcloud-sandbox}"
export CLOUDSDK_PYTHON="${CLOUDSDK_PYTHON:-$HOME/agentic-accounting-v3/api/.venv/bin/python}"

printf 'GitHub fine-grained PAT (Issues: write; hidden, then Enter): '
read -r -s KEY; echo
if [ -z "$KEY" ]; then
  echo "No token entered - nothing stored."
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

# The VM's service account reads this one secret; it has no project-wide
# Secret Manager list permission.
"$GCLOUD" secrets add-iam-policy-binding "$SECRET" \
  --project="$PROJECT" \
  --member="serviceAccount:sandbox-vm@${PROJECT}.iam.gserviceaccount.com" \
  --role="roles/secretmanager.secretAccessor" >/dev/null

echo "Applying on $VM_IP (the token is re-read from Secret Manager there)..."
ssh -i "$SSH_KEY" -o IdentitiesOnly=yes "$SSH_USER@$VM_IP" 'sudo -n bash -s' <<'APPLY'
set -euo pipefail
PROJECT=ledgerchat-516206
SECRET=sandbox-github-token
ENV_FILE=/etc/ledger-sandbox/compose.env

TOKEN="$(gcloud secrets versions access latest --project="$PROJECT" --secret="$SECRET")"
if [ -z "$TOKEN" ]; then
  echo "Secret $SECRET is empty; nothing applied."
  exit 1
fi

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
grep -v '^BUG_REPORT_GITHUB_TOKEN=' "$ENV_FILE" > "$tmp" || true
printf 'BUG_REPORT_GITHUB_TOKEN=%s\n' "$TOKEN" >> "$tmp"
chmod 600 "$tmp"
mv "$tmp" "$ENV_FILE"
unset TOKEN

cd /srv/ledger-sandbox
export COMPOSE_FILE=docker-compose.yml:deploy/sandbox/docker-compose.sandbox.yml
docker compose --profile ui --env-file "$ENV_FILE" up -d accounting-api

configured="$(docker exec accounting-api python -c \
  'from src.services.bug_report_service import github_configured; print("true" if github_configured() else "false")')"
echo "github_configured=$configured"
if [ "$configured" != "true" ]; then
  echo "WARNING: the API still reports GitHub unconfigured - rebuild the API image with the direct-token code."
  exit 1
fi

echo "GitHub read-only probe:"
docker exec accounting-api python -c '
import os
import httpx

r = httpx.get(
    "https://api.github.com/user",
    headers={"Authorization": "Bearer " + os.environ["BUG_REPORT_GITHUB_TOKEN"]},
    timeout=10.0,
)
print("github_status=%s" % r.status_code)
raise SystemExit(0 if r.status_code == 200 else 1)
'

echo "Re-filing held reports:"
docker exec accounting-api python -m scripts.refile_held_bug_reports
APPLY
