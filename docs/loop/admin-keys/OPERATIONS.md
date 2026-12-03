# Admin credential vault — operations

Loop: `loop-director`, feature F5 (`CONTRACT-KEYS-5`). This document covers
running the encrypted credential store in a deployment: the master key, the
write rate limit, the chat-ui origin allowlist, backup/rotation, the incident
runbook, and the staging deploy sequence.

Nothing in this document is a secret. The master key exists only in the
deployment's secret store and in the API process environment.

---

## 1. What is stored, and what protects it

- `integration_credentials`: one row per credential. Every secret field is
  AES-256-GCM ciphertext in `ciphertext`; `nonce` (12 bytes, random per
  write), `key_version`, `fingerprint` (display-only SHA-256 prefix) and
  `field_names` are metadata.
- `integration_credential_audit`: append-only lifecycle events
  (`created`, `rotated`, `revoked`). It carries field *names* only. It is
  also the counter behind the write rate limit (§3).
- The master key is **not** in the database. The AAD binds each ciphertext to
  the credential id, provider, scope, owner and key version, so moving a row
  or changing its scope fails authentication.

Reads (list/audit) return metadata only. There is no endpoint that returns a
stored secret; resolution is server-side only.

---

## 2. Master key

### 2.1 Generate

```bash
api/.venv/bin/python scripts/generate_credentials_key.py
```

It prints exactly two lines:

```
CREDENTIALS_MASTER_KEY=<base64 of 32 random bytes>
CREDENTIALS_MASTER_KEY_ID=v1
```

The value decodes to 32 bytes (`base64 -d`). It writes no file and prints
nothing else. Treat the output as the secret itself: no shell history on a
shared host, no screenshots.

### 2.2 Store

1. Put the value in the deployment secret store (the same place the JWT pair
   and `DB_PASSWORD` live; on the staging box that is the root-only compose
   env file, never the repository checkout).
2. Export it to the API process as `CREDENTIALS_MASTER_KEY`.
   `CREDENTIALS_MASTER_KEY_ID` defaults to `v1` when unset; set it explicitly
   and keep it stable — it is written into every row and must match on read.
3. Never put the key in `docker-compose.yml`, `.env.example`, a test, a log
   line, a ticket, or a screenshot. `.env.example` carries an empty
   placeholder only.

### 2.3 When it is absent or invalid

- `CREDENTIALS_MASTER_KEY` missing, not valid base64, or not exactly 32 bytes
  ⇒ the vault is **unavailable**: create/rotate return **503**
  `vault_unavailable`, and resolving a stored key fails closed (no env
  fallback, no plaintext).
- Metadata reads (list, audit, providers) still work, because metadata is not
  encrypted. The panel shows "vault not configured" for writes.
- An invalid value never falls back to a default key. There is no "dev key".

`CREDENTIALS_MASTER_KEY_ID` is written into each row as `key_version`. A row
whose version does not match the configured id fails closed with
`wrong_key_version` (surfaced as `vault_unavailable` at the API).

---

## 3. Write rate limit

Every credential write — create, rotate, revoke — is counted **per actor**
(the authenticated user) from `integration_credential_audit` rows in the
last hour.

- `CREDENTIAL_WRITE_LIMIT_PER_HOUR` (integer). Default **30**, clamp
  **1..1000**. Unset, empty or unparseable ⇒ 30 (never unlimited); `0` or a
  negative value ⇒ 1.
- Over the limit ⇒ **429** with `Retry-After: 3600` and a typed detail
  (`{"type": "rate_limited", ...}`). The refused write stores no credential
  and no audit row.
- An idempotent `DELETE` on an already-revoked credential returns the
  metadata without consuming a slot and without writing an audit row.
- Reads, lists and audit reads are never rate-limited.
- Callers with no actor id (system/test paths) are not limited, matching the
  NULL actor already allowed in the audit table.

To change the limit, set the variable and restart the API. To lift it
temporarily, raise it up to 1000; there is no "off" value by design. A
legitimate bulk import should be a scripted `actor_id=None` system call, not
a raised limit.

The count query filters `actor_user_id` and `created_at`. The audit table is
small today; if a tenant's audit trail grows large, add an index on
`(actor_user_id, created_at)` in a migration (deliberately not part of F5,
which is schema-free).

---

## 4. Browser origin guard (chat-ui proxy)

The chat-ui proxies credential writes over its own session cookie. A
cross-site page could otherwise make the browser POST with that cookie, so
every **non-GET** credential proxy request is checked first:

1. Read `Origin`; if absent, read `Referer`; if neither is present, allow
   (a non-browser client: scripts, CLI, tests).
2. Parse with `urlsplit` and compare `scheme://netloc` only (a path is
   ignored). A malformed value is refused.
3. Allowed = the request's own origin, plus every entry of
   `CHATUI_ALLOWED_ORIGINS` (comma-separated, trimmed, trailing slash
   ignored). `Origin: null` is refused. There is no wildcard.
4. Refusal is **403** `{"status": "error", "type": "origin_refused"}` and
   happens **before** the sandbox check and before any upstream call.
   GET requests are not origin-checked (they change nothing).

### Reverse proxy

The request's "own origin" is what uvicorn sees, so behind a TLS terminator
the forwarded scheme/host must be trusted (uvicorn
`--proxy-headers`/`--forwarded-allow-ips`) for same-origin writes to match.
If the public origin differs from the internal one — or you serve the panel
from a second hostname — list it explicitly:

```
CHATUI_ALLOWED_ORIGINS=https://app.example.com,https://admin.example.com
```

Leave it empty for the same-origin default. Do not add a host you do not
control; the allowlist is the CSRF boundary for credential writes.

---

## 5. Backup, rotation, revocation

### 5.1 Back up database and key separately

Back up the database and the master key **separately** (different stores,
different access). The ciphertext in a database backup is useless without the
key, which is the point — but it also means **losing the key loses every
stored credential**. There is no recovery and no escrow in v1. After a lost
key, credentials must be re-entered at the provider and in the panel.

### 5.2 Soft revoke

`DELETE` marks `status='revoked'`; the row and its audit trail stay. The
partial unique index only covers active rows, so the same `name` can be
reused by a replacement. Revocation stops resolution immediately.

### 5.3 Rotate a credential

Rotation replaces **every** field for that credential (a leaked optional
field is gone unless resubmitted). It is audited as `rotated`. For a
suspected leak, prefer revoke + create: two audit rows, and the old
ciphertext can never resolve again.

### 5.4 Master-key rotation

Changing `CREDENTIALS_MASTER_KEY`/`CREDENTIALS_MASTER_KEY_ID` does **not**
re-encrypt existing rows in v1: old rows carry their old `key_version` and
fail closed under the new key. Master-key rotation is therefore a future
re-encryption runbook (read each row with the old key, write with the new,
update `key_version`), not an env-var flip. Do not rotate the key in v1
without that runbook.

---

## 6. Audit

`integration_credential_audit` answers "who did what, when" without exposing
values:

```sql
-- newest first for one credential
SELECT created_at, action, actor_user_id, provider_id, scope_type, name
FROM integration_credential_audit
WHERE credential_id = '<credential-id>'
ORDER BY created_at DESC;
```

`detail` holds `provider_id`, `scope_type`, `name` and `field_names` only.
The API exposes the same rows at `GET /api/v1/admin/credentials/audit/user`
(self) and `/audit/entity?entity_id=...` (owner/admin). Audit rows are never
deleted by revocation.

---

## 7. Incident runbook — a credential may be exposed

1. **Revoke at the provider first.** Disable/rotate the actual Stripe /
   Paddle / DeepSeek / etc. key in the provider console. The vault cannot
   revoke someone else's key.
2. **Revoke in the panel** (API keys → the credential → Revoke). This is
   audited and stops server-side resolution immediately.
3. **Audit** the `integration_credential_audit` rows for that credential and
   actor: when it was created, rotated, revoked, and by whom. Preserve the
   rows; do not delete.
4. **Replace** with a fresh provider key (create a new credential, or reuse
   the freed name). Verify resolution works (a chat call or the integration's
   health path), and confirm the old fingerprint is gone from the active
   list.
5. If the master key itself may be exposed, treat it as a full-vault
   incident: rotate every provider credential, then follow the future
   re-encryption runbook (v1 cannot rotate the master key in place).

### Never put a secret in logs, tickets or screenshots

- The API and chat-ui never log credential bodies, ciphertext, nonces or the
  master key; error messages name a class of failure only.
- When filing a ticket, paste the **fingerprint**, the credential id and the
  audit row — never the field value, a request body, or a screenshot of the
  form with a value typed in.
- The master key belongs in the secret store only; a screenshot of it is a
  disclosure.

---

## 8. Staging deploy sequence

Staging host: the Linux box `johnpellew` (`~/ledger-lab`, API loopback 18000).

1. **Set the env** in the staging env file (root-only, outside the checkout):
   `CREDENTIALS_MASTER_KEY` (from the generator), `CREDENTIALS_MASTER_KEY_ID=v1`,
   `CREDENTIAL_WRITE_LIMIT_PER_HOUR=30` (or the staging value), and
   `CHATUI_ALLOWED_ORIGINS` (empty for same-origin, or the staging UI URL).
2. **Migrate to 065** before starting the new code:
   `alembic upgrade head` / the deployment's migrate step. Migration 065
   creates `integration_credentials` and `integration_credential_audit`; it is
   idempotent on a fresh database and must run before the API serves.
3. **Deploy the API** with the env above. Verify `GET /health`, then
   `GET /api/v1/admin/credentials/providers` with an authenticated token
   (200 and a catalog ⇒ the API is up).
4. **Deploy chat-ui** with `docker compose --profile ui` (the service is
   behind the `ui` profile) and the same `CHATUI_ALLOWED_ORIGINS`. Verify the
   API keys button and that a write from a foreign origin is refused.
5. **Verify end to end**: create a user LLM key and a company payment key,
   list them (metadata only), rotate one, revoke one, confirm the audit rows,
   and confirm a chat call resolves the user key (F3 precedence). Confirm the
   database holds ciphertext only and the container logs hold no value.
6. **Rate-limit smoke**: with a staging limit of 2, two writes succeed and
   the third is 429 with `Retry-After: 3600`.

Compose plumbing (already in `docker-compose.yml`):

- `accounting-api`: `CREDENTIALS_MASTER_KEY`,
  `CREDENTIALS_MASTER_KEY_ID`, `CREDENTIAL_WRITE_LIMIT_PER_HOUR`.
- `chat-ui`: `CHATUI_ALLOWED_ORIGINS`.

`.env.example` documents all four with empty/neutral placeholders. The
compose file interpolates them; it never contains a key.

---

## 9. Quick reference

| Variable | Service | Default | Meaning |
|---|---|---|---|
| `CREDENTIALS_MASTER_KEY` | accounting-api | empty (vault unavailable) | base64 of 32 random bytes |
| `CREDENTIALS_MASTER_KEY_ID` | accounting-api | `v1` | `key_version` written to rows |
| `CREDENTIAL_WRITE_LIMIT_PER_HOUR` | accounting-api | `30` (clamp 1..1000) | per-actor write budget |
| `CHATUI_ALLOWED_ORIGINS` | chat-ui | empty (same-origin only) | extra write origins, comma-separated |

Status codes worth knowing: **201** created · **200** read/rotate/revoke ·
**422** validation · **403** role/owner or `origin_refused` · **404** unknown
or foreign id · **409** duplicate active name · **429** `rate_limited`
(`Retry-After: 3600`) · **503** `vault_unavailable`.
