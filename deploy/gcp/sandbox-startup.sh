#!/usr/bin/env bash
# F5 — first boot of the Ledger.Chat sandbox VM.
#
# Installs Docker (official repo, for the Compose plugin), Caddy and the
# Google Cloud Ops Agent, creates the two directories the deploy writes into,
# and leaves the machine ready for sandbox-bootstrap.sh. Idempotent: a reboot
# or a re-run is safe.
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y --no-install-recommends \
  ca-certificates curl gnupg lsb-release jq unzip \
  caddy cron

# Docker's own repository: Debian 12 ships docker.io but not the Compose v2
# plugin the repo's compose files need.
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg \
  -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian %s stable\n' \
  "$(dpkg --print-architecture)" "${VERSION_CODENAME}" \
  > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y --no-install-recommends \
  docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

systemctl enable --now docker
systemctl enable --now caddy

# The Ops Agent gives Cloud Logging/Monitoring the host metrics and journald
# lines; container logs use the gcplogs driver from the compose override.
if ! dpkg -s google-cloud-ops-agent >/dev/null 2>&1; then
  if curl -fsSL https://dl.google.com/cloudagents/add-google-cloud-ops-agent-repo.sh \
      -o /tmp/add-ops-agent.sh; then
    bash /tmp/add-ops-agent.sh && apt-get install -y google-cloud-ops-agent || true
    rm -f /tmp/add-ops-agent.sh
  fi
fi
systemctl enable --now google-cloud-ops-agent 2>/dev/null || true

install -d -m 0755 /srv/ledger-sandbox
install -d -m 0700 /etc/ledger-sandbox
install -d -m 0755 /var/log/ledger-sandbox /var/log/caddy
if id johnpellew >/dev/null 2>&1; then
  chown -R johnpellew:johnpellew /srv/ledger-sandbox
fi

# Docker log rotation: gcplogs still writes a small local buffer.
mkdir -p /etc/docker
cat >/etc/docker/daemon.json <<'JSON'
{
  "log-driver": "json-file",
  "log-opts": {"max-size": "10m", "max-file": "3"},
  "live-restore": true
}
JSON
systemctl restart docker

echo "sandbox VM bootstrap complete" >/var/log/ledger-sandbox/startup.log
