# Sandbox on Google Cloud

The public demo runs on one VM in `ledgerchat-516206` (europe-west2-a):

```
sandbox.ledger-chat.com -> static IP -> Caddy (TLS) -> 127.0.0.1:3002
                                                        |
                                                        v
                                          accounting-api:8000
                                          postgres / redis / minio / formance
```

The API, Postgres, Redis, MinIO, Formance and the MCP gateway are loopback
only. Caddy is the only public listener.

## First deploy

```sh
cd /path/to/Ledger.Chat-Self-Hosted
SANDBOX_LLM_API_KEY=... ./deploy/gcp/deploy-sandbox.sh
```

The deploy is idempotent: the service account, secrets, static IP and VM are
created only when absent. The JWT keypair and every random secret are
generated once. If no LLM key is supplied the deploy creates
`sandbox-llm-api-key=REPLACE_ME`; chat returns a provider error until it is
replaced:

```sh
printf '%s' "$NEW_KEY" | gcloud secrets versions add sandbox-llm-api-key \
  --project=ledgerchat-516206 --data-file=-
ssh ... 'sudo bash /srv/ledger-sandbox/deploy/gcp/sandbox-bootstrap.sh'
```

Add the DNS record (GoDaddy): `A sandbox` -> the static IP, TTL 600. Caddy
obtains the certificate automatically once DNS resolves.

## Turning on the website link

The website mints links only when both variables are set in
`/etc/ledger-chat-web/mail.env` on the website VM:

```
SANDBOX_URL=https://sandbox.ledger-chat.com
SANDBOX_LINK_SECRET=<the same value as the sandbox secret>
SANDBOX_LINK_TTL_DAYS=14
```

Then deploy the F4 `server.py` and restart `ledgerchat-web`. Never reuse
`UNSUB_SECRET`.

## Operations

```sh
gcloud compute ssh ledgerchat-sandbox --zone=europe-west2-a
sudo docker compose --env-file /etc/ledger-sandbox/compose.env \
  -f /srv/ledger-sandbox/docker-compose.yml \
  -f /srv/ledger-sandbox/deploy/sandbox/docker-compose.sandbox.yml \
  --profile ui ps
curl -fsS http://127.0.0.1:3002/api/health
sudo journalctl -u ledger-sandbox-reset -n 100 --no-pager
```

The nightly reset runs at 03:00 UTC from `ledger-sandbox-reset.timer`. It
exports a small analytics CSV, `down -v`, rebuilds, seeds and smoke-tests. A
failed reset exits non-zero and leaves the reason in journald; it does not
retry a wipe.

## Cost / capacity

Starting size: `e2-standard-4` (4 vCPU, 16 GB) + 100 GB `pd-balanced` +
static IP. It is sized for the full stack, not the demo data. Load-test before
publishing a concurrency number; the LLM provider is usually the first
bottleneck, then Formance.

## Secrets

All values are in Secret Manager; the VM's service account can read only
project secrets. `/etc/ledger-sandbox/compose.env` is 0600 root. Do not put
secrets in the repo, the tar, or the startup script.

## Rollback

The sandbox is disposable. To roll back code, deploy the previous tag and
run the bootstrap. To reset data, run `deploy/sandbox/sandbox-reset.sh`. The
website VM is independent; its rollback is the existing site deploy.

## Known external dependency

The LLM key is the one value this deploy cannot derive: the live API uses a
tailnet-only Katra vault that the GCP VM cannot reach. Supply a provider key
(or a proxy) before promising chat in the demo; everything else is live.
