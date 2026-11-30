# CONTRACT F5 — Google Cloud deployment

Feature workspace: `docs/loop/sandbox/`. Depends on F1-F4.

## Goal

A single GCP VM at `sandbox.ledger-chat.com` runs the sandbox compose stack
behind Caddy with TLS, a dedicated service account, Secret Manager
credentials, Cloud Logging, an uptime check and the nightly reset timer.

## Boundaries — must NOT touch

- The live website VM `ledgerchat-web` (34.39.125.50) or its disk.
- The normal self-hosted compose path; the sandbox override is separate.
- The product's production JWT keys, database, MinIO or Katra instance.
- Any real customer data or the site's `data/` directory.

## Infrastructure

Project `ledgerchat-516206` (number `171883093157`), region `europe-west2`,
zone `europe-west2-a`.

| Resource | Value |
|---|---|
| VM | `ledgerchat-sandbox`, `e2-standard-4`, Debian 12, 100 GB `pd-balanced`, Shielded VM, deletion protection |
| Address | `ledgerchat-sandbox-ip`, regional static |
| Firewall | existing `allow-http-https` on tags `http-server,https-server`; SSH stays key-only |
| Service account | `sandbox-vm@ledgerchat-516206.iam.gserviceaccount.com` with `secretmanager.secretAccessor`, `logging.logWriter`, `monitoring.metricWriter` |
| TLS | Caddy on the host, Let's Encrypt for `sandbox.ledger-chat.com` |
| DNS | GoDaddy `A sandbox` -> the static IP, TTL 600 |
| Logs | Docker `gcplogs` driver -> Cloud Logging; Ops Agent for host metrics/journald |
| Monitoring | uptime check on `https://sandbox.ledger-chat.com/api/health`; alert policy for 2 consecutive failures and disk > 80% |

## Secrets (Secret Manager)

`sandbox-db-password`, `sandbox-minio-password`, `sandbox-jwt-private`,
`sandbox-jwt-public`, `sandbox-mcp-token`, `sandbox-katra-mongo-pass`,
`sandbox-katra-minio-user`, `sandbox-katra-minio-pass`,
`sandbox-katra-api-key`, `sandbox-mcp-api-key`, `sandbox-link-secret`,
`sandbox-redeem-secret`, `sandbox-owner-password`, `sandbox-llm-api-key`.

- The JWT keypair is new and unique to the sandbox.
- `sandbox-link-secret` is shared only with the website's `SANDBOX_LINK_SECRET`.
- `sandbox-llm-api-key` is an external provider key. The live API uses a
  tailnet-only Katra vault, unreachable from GCP; if the operator does not
  supply a key the deploy creates `REPLACE_ME` and chat returns a provider
  error until the secret is updated. Everything else works.

## Deployment

- `deploy/gcp/sandbox-startup.sh` — first boot: Docker (official repo),
  Compose v2, Caddy, Ops Agent, directories, log rotation.
- `deploy/gcp/sandbox-bootstrap.sh` — fetch secrets, write
  `/etc/ledger-sandbox/compose.env` (0600), `.env` symlink, Caddyfile, reset
  units; `docker compose ... up -d --build`; seed; smoke.
- `deploy/gcp/deploy-sandbox.sh` — idempotent provisioning from the Mac:
  SA, secrets, static IP, VM, tar/scp, bootstrap.
- `deploy/gcp/Caddyfile` — TLS, security headers, access log.
- `api/Dockerfile.sandbox` — no Playwright/Chromium; WeasyPrint deps only.
- The sandbox compose override uses `gcplogs`, `restart`, memory limits and
  `volumes: !reset []`.

## Success criteria

1. `gcloud compute instances describe ledgerchat-sandbox` shows RUNNING, the
   static IP, the `sandbox-vm` SA and the three tags.
2. `docker compose config` on the VM resolves all required variables and the
   API bind mount is gone.
3. All containers are healthy; `curl http://127.0.0.1:8000/health` and
   `curl http://127.0.0.1:3002/api/health` are 200.
4. The seed created exactly the three DEMO companies; each trial balance is
   balanced.
5. `https://sandbox.ledger-chat.com/api/health` returns 200 with a valid
   Let's Encrypt certificate; `/sandbox` serves the landing page.
6. A link minted with the website secret opens the confirmation page, POSTs,
   sets the `aa_session` cookie and lands on `/`.
7. The website sends the fragment link (after `SANDBOX_URL` and
   `SANDBOX_LINK_SECRET` are set in `/etc/ledger-chat-web/mail.env` and the
   unit is restarted).
8. Cloud Logging receives API/UI logs; an uptime check exists; the reset
   timer is enabled for 03:00 UTC.
9. The website VM's disk, data and service are untouched except the F4 code
   deploy and the two sandbox env lines.
10. No secret is printed in logs, shell history or the repo.

## Test commands

```sh
bash -n deploy/gcp/*.sh
docker compose -f docker-compose.yml -f deploy/sandbox/docker-compose.sandbox.yml --profile ui --env-file deploy/sandbox/.env.sandbox.example config >/dev/null
gcloud compute instances describe ledgerchat-sandbox --zone=europe-west2-a --format='value(status,networkInterfaces[0].accessConfigs[0].natIP)'
curl -fsS https://sandbox.ledger-chat.com/api/health
```
