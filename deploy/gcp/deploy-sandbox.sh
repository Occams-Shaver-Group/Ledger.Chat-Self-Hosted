#!/usr/bin/env bash
# F5 — provision and deploy the Ledger.Chat live sandbox.
#
# Run from the product repo on the Mac:
#
#   SANDBOX_LLM_API_KEY=... ./deploy/gcp/deploy-sandbox.sh
#
# The LLM key is read from the existing production deployment on thebrick
# when the variable is not set. Everything else is generated once and stored
# in Secret Manager; re-running does not rotate values.
set -euo pipefail

PROJECT="${GCP_PROJECT:-ledgerchat-516206}"
REGION="${GCP_REGION:-europe-west2}"
ZONE="${GCP_ZONE:-europe-west2-a}"
VM="${VM_NAME:-ledgerchat-sandbox}"
IP_NAME="${IP_NAME:-ledgerchat-sandbox-ip}"
SA_NAME="sandbox-vm"
SA_EMAIL="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519_laptop}"
SSH_USER="${SSH_USER:-johnpellew}"

export CLOUDSDK_PYTHON="${CLOUDSDK_PYTHON:-/Users/johnpellew/agentic-accounting-v3/api/.venv/bin/python}"
export CLOUDSDK_CONFIG="${CLOUDSDK_CONFIG:-$HOME/.config/gcloud-sandbox}"
GCLOUD="${GCLOUD:-/Users/johnpellew/google-cloud-sdk/bin/gcloud}"

step() { printf 'deploy-sandbox: %s\n' "$*"; }

if [ -n "${LEDGERCHAT_DEPLOY_KEY:-}" ]; then
  "$GCLOUD" auth activate-service-account --key-file="$LEDGERCHAT_DEPLOY_KEY" --quiet
fi
"$GCLOUD" config set project "$PROJECT" --quiet
"$GCLOUD" services enable compute.googleapis.com secretmanager.googleapis.com iam.googleapis.com logging.googleapis.com monitoring.googleapis.com --project="$PROJECT" >/dev/null

# ── service account ──────────────────────────────────────────────────────────
if ! "$GCLOUD" iam service-accounts describe "$SA_EMAIL" --project="$PROJECT" >/dev/null 2>&1; then
  step "creating service account $SA_EMAIL"
  "$GCLOUD" iam service-accounts create "$SA_NAME" \
    --project="$PROJECT" --display-name="Ledger.Chat sandbox VM"
fi
for role in roles/secretmanager.secretAccessor roles/logging.logWriter roles/monitoring.metricWriter; do
  "$GCLOUD" projects add-iam-policy-binding "$PROJECT" \
    --member="serviceAccount:${SA_EMAIL}" --role="$role" --quiet >/dev/null
done

# ── secrets ──────────────────────────────────────────────────────────────────
# Creates a secret only when absent; a second deploy never overwrites it.
make_secret() {
  local name="$1" value="$2"
  if ! "$GCLOUD" secrets describe "$name" --project="$PROJECT" >/dev/null 2>&1; then
    step "creating secret $name"
    printf '%s' "$value" | "$GCLOUD" secrets create "$name" \
      --project="$PROJECT" --replication-policy=automatic --data-file=- >/dev/null
  fi
}
rand() { openssl rand -hex 32; }

if [ -z "${SANDBOX_LLM_API_KEY:-}" ]; then
  step "reading the existing DeepSeek key from thebrick"
  SANDBOX_LLM_API_KEY="$(ssh thebrick 'sudo -n bash -c ". /etc/ledger-chat/api.env; printf %s \"\$LLM_API_KEY\""')"
fi
if [ -z "$SANDBOX_LLM_API_KEY" ]; then
  # The live deployment uses a Katra vault capability, not a plaintext key.
  # The sandbox VM cannot reach that tailnet-only broker, so it needs its own
  # provider key. Do not block the whole deploy on it: the accounting demo,
  # seed, auth and bug reporter work; chat returns a provider error until the
  # secret is replaced.
  step "WARNING: no LLM key found; creating sandbox-llm-api-key=REPLACE_ME"
  step "replace it with: gcloud secrets versions add sandbox-llm-api-key --data-file=-"
  SANDBOX_LLM_API_KEY="REPLACE_ME"
fi

make_secret sandbox-db-password "$(rand)"
make_secret sandbox-minio-password "$(rand)"
make_secret sandbox-mcp-token "$(rand)"
make_secret sandbox-katra-mongo-pass "$(rand)"
make_secret sandbox-katra-minio-user "sandbox-katra-$(rand | cut -c1-8)"
make_secret sandbox-katra-minio-pass "$(rand)"
make_secret sandbox-katra-api-key "$(rand)"
make_secret sandbox-mcp-api-key "$(rand)"
make_secret sandbox-link-secret "$(rand)"
make_secret sandbox-redeem-secret "$(rand)"
make_secret sandbox-owner-password "$(rand)"
make_secret sandbox-llm-api-key "$SANDBOX_LLM_API_KEY"

if ! "$GCLOUD" secrets describe sandbox-jwt-private --project="$PROJECT" >/dev/null 2>&1; then
  step "generating the sandbox JWT keypair"
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$tmp/private.pem" 2>/dev/null
  openssl rsa -pubout -in "$tmp/private.pem" -out "$tmp/public.pem" 2>/dev/null
  "$GCLOUD" secrets create sandbox-jwt-private --project="$PROJECT" \
    --replication-policy=automatic --data-file="$tmp/private.pem" >/dev/null
  "$GCLOUD" secrets create sandbox-jwt-public --project="$PROJECT" \
    --replication-policy=automatic --data-file="$tmp/public.pem" >/dev/null
  rm -rf "$tmp"
fi

# ── static address and firewall ──────────────────────────────────────────────
if ! "$GCLOUD" compute addresses describe "$IP_NAME" --region="$REGION" --project="$PROJECT" >/dev/null 2>&1; then
  step "reserving static address $IP_NAME"
  "$GCLOUD" compute addresses create "$IP_NAME" --region="$REGION" --project="$PROJECT"
fi
IP="$("$GCLOUD" compute addresses describe "$IP_NAME" --region="$REGION" --project="$PROJECT" --format='value(address)')"
step "static address: $IP"

# The website's allow-http-https rule already targets these tags. SSH stays
# on the existing key-only rule; the VM has no public service account key.
# ── VM ───────────────────────────────────────────────────────────────────────
if ! "$GCLOUD" compute instances describe "$VM" --zone="$ZONE" --project="$PROJECT" >/dev/null 2>&1; then
  step "creating VM $VM"
  PUBKEY="$(cat "${SSH_KEY}.pub")"
  "$GCLOUD" compute instances create "$VM" \
    --project="$PROJECT" --zone="$ZONE" \
    --machine-type=e2-standard-4 \
    --image-family=debian-12 --image-project=debian-cloud \
    --boot-disk-size=100GB --boot-disk-type=pd-balanced \
    --address="$IP" \
    --tags=http-server,https-server,sandbox \
    --service-account="$SA_EMAIL" --scopes=cloud-platform \
    --metadata="ssh-keys=${SSH_USER}:${PUBKEY}" \
    --metadata-from-file=startup-script="${REPO_DIR}/deploy/gcp/sandbox-startup.sh" \
    --shielded-secure-boot --shielded-vtpm --shielded-integrity-monitoring \
    --deletion-protection
else
  step "VM $VM already exists"
fi

# ── code and first boot ──────────────────────────────────────────────────────
step "waiting for SSH"
for _ in $(seq 1 60); do
  if ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o ConnectTimeout=5 \
      -o StrictHostKeyChecking=accept-new "${SSH_USER}@${IP}" true 2>/dev/null; then
    break
  fi
  sleep 5
done

step "packing the code"
tmp_tar="$(mktemp -t ledger-sandbox.XXXXXX.tgz)"
trap 'rm -f "$tmp_tar"' EXIT
# COPYFILE_DISABLE stops macOS tar from emitting AppleDouble ._* members;
# without it GNU tar on the VM extracts 163-byte ._*.py files that Alembic
# then tries to parse (and fails on their null bytes).
COPYFILE_DISABLE=1 tar czf "$tmp_tar" -C "$REPO_DIR" \
  --exclude=.git --exclude=.venv --exclude=node_modules \
  --exclude=__pycache__ --exclude=.pytest_cache --exclude=.mypy_cache \
  --exclude=.ruff_cache --exclude='._*' --exclude='*.pyc' \
  --exclude='*.pem' --exclude='.env' --exclude='data' .

step "copying the code to the VM"
scp -i "$SSH_KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new \
  "$tmp_tar" "${SSH_USER}@${IP}:/tmp/ledger-sandbox.tgz"
ssh -i "$SSH_KEY" -o IdentitiesOnly=yes "${SSH_USER}@${IP}" \
  "sudo tar xzf /tmp/ledger-sandbox.tgz -C /srv/ledger-sandbox && rm -f /tmp/ledger-sandbox.tgz"

step "running the bootstrap (build + seed)"
ssh -i "$SSH_KEY" -o IdentitiesOnly=yes "${SSH_USER}@${IP}" \
  "sudo bash /srv/ledger-sandbox/deploy/gcp/sandbox-bootstrap.sh"

step "complete. Point A sandbox.ledger-chat.com at $IP, then:"
step "  curl -fsS https://sandbox.ledger-chat.com/api/health"
