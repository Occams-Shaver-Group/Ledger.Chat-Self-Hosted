#!/usr/bin/env bash
# Resize the live sandbox VM for a known burst, then put it back.
#
#   ./deploy/gcp/resize-sandbox.sh 4      # before a campaign
#   ./deploy/gcp/resize-sandbox.sh 2      # back to the cheap default
#   ./deploy/gcp/resize-sandbox.sh        # report the current size
#
# GCE has no vertical autoscaler. This stops the VM, changes the machine
# type and starts it again: expect about two to three minutes of downtime.
# The boot disk, the static IP and everything on disk survive, and Docker's
# restart policy brings the compose stack back unattended. Sessions held
# during the outage are lost (the cookie survives, the app reloads).
#
# Default size is e2-standard-2 (2 vCPU / 8 GB). The stack idles at about
# 1.3 GB, so that is plenty for tens of concurrent conversations; resize to 4
# only when you know load is coming.
set -euo pipefail

PROJECT="${GCP_PROJECT:-ledgerchat-516206}"
ZONE="${GCP_ZONE:-europe-west2-a}"
VM="${VM_NAME:-ledgerchat-sandbox}"
HOST="${SANDBOX_HOST:-sandbox.ledger-chat.com}"
DEFAULT_SIZE="e2-standard-2"
ALLOWED="e2-standard-2 e2-standard-4 e2-standard-8"

export CLOUDSDK_PYTHON="${CLOUDSDK_PYTHON:-/Users/johnpellew/agentic-accounting-v3/api/.venv/bin/python}"
export CLOUDSDK_CONFIG="${CLOUDSDK_CONFIG:-$HOME/.config/gcloud-sandbox}"
GCLOUD="${GCLOUD:-/Users/johnpellew/google-cloud-sdk/bin/gcloud}"

step() { printf 'resize-sandbox: %s\n' "$*"; }

if [ -n "${LEDGERCHAT_DEPLOY_KEY:-}" ]; then
  "$GCLOUD" auth activate-service-account --key-file="$LEDGERCHAT_DEPLOY_KEY" --quiet
fi

current() {
  "$GCLOUD" compute instances describe "$VM" --zone="$ZONE" --project="$PROJECT" \
    --format='value(machineType.basename())'
}

SIZE="${1:-}"
case "$SIZE" in
  ''|*[!0-9]*) ;;
  *) SIZE="e2-standard-$SIZE" ;;
esac
if [ -z "$SIZE" ]; then
  step "$VM is $(current) (default $DEFAULT_SIZE)"
  exit 0
fi

case " $ALLOWED " in
  *" $SIZE "*) ;;
  *) step "unknown size $SIZE; allowed: $ALLOWED"; exit 2 ;;
esac

NOW="$(current)"
if [ "$NOW" = "$SIZE" ]; then
  step "$VM is already $SIZE; nothing to do"
  exit 0
fi

IP="$("$GCLOUD" compute instances describe "$VM" --zone="$ZONE" --project="$PROJECT" \
  --format='value(networkInterfaces[0].accessConfigs[0].natIP)')"

step "resizing $VM $NOW -> $SIZE in $ZONE (about 2-3 minutes of downtime)"
if [ "${YES:-0}" != "1" ]; then
  printf 'Type RESIZE to continue: '
  read -r answer
  [ "$answer" = "RESIZE" ] || { step "aborted"; exit 1; }
fi

step "stopping"
"$GCLOUD" compute instances stop "$VM" --zone="$ZONE" --project="$PROJECT" --quiet

step "setting machine type"
"$GCLOUD" compute instances set-machine-type "$VM" --zone="$ZONE" \
  --project="$PROJECT" --machine-type="$SIZE" --quiet

step "starting"
"$GCLOUD" compute instances start "$VM" --zone="$ZONE" --project="$PROJECT" --quiet

step "waiting for $HOST to answer"
for _ in $(seq 1 60); do
  code="$(curl -s -o /dev/null -w '%{http_code}' -m 5 \
    --resolve "$HOST:443:$IP" "https://$HOST/api/health" || true)"
  if [ "$code" = "200" ]; then
    step "$VM is $SIZE and serving (https://$HOST/api/health 200)"
    exit 0
  fi
  sleep 5
done

step "VM is up but $HOST did not answer 200 within 5 minutes; check 'docker compose ps' on the VM"
exit 1
