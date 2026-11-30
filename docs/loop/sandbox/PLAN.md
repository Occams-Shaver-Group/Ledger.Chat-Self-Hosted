# Live sandbox on Google Cloud — plan

Status: implementation plan, 2026-11-30. Owner: Shoshin.

## Goal

Run the self-hosted Ledger.Chat stack as a public demo at
`sandbox.ledger-chat.com`, entered only through the private link emailed by
the marketing site's "Try the live sandbox" form. Three seeded companies
(US, UK, EU) are switched from the top bar. The sandbox is interactive but
bounded: no company creation/deletion, no admin writes, no external side
effects, no password login, and a nightly reset.

## Non-negotiable invariants

1. Normal self-hosted installs are unchanged unless `SANDBOX_MODE=1`.
2. A visitor never receives owner/admin rights.
3. A sandbox user cannot create, edit, or delete a company; cannot change
   users, approval policy, LLM config, or the UI's API URL.
4. No scheduled report, recurring invoice, payment, MTD filing, or outbound
   invoice email runs in the sandbox.
5. The only way to obtain a session is a valid signed link; the login form and
   `/api/login` are closed.
6. The JWT/cookie session lasts long enough for a demo (8 h), not 15 min.
7. The nightly reset restores Postgres, Formance, Redis and MinIO to the same
   three seeded companies; links remain valid because the link signature is
   stateless.
8. Visitor emails are never written to the public bug tracker; sandbox users
   have synthetic `@sandbox.invalid` addresses.

## Architecture

```
GoDaddy A sandbox -> static IP -> Caddy (TLS) -> 127.0.0.1:3002 chat-ui
                                                   |
                                                   v
                                     accounting-api:8000 (loopback)
                                     postgres / redis / minio / formance
```

- One GCP VM in `ledgerchat-516206`, `europe-west2-a`, `e2-standard-4`
  (4 vCPU / 16 GB), 100 GB `pd-balanced`. Starting size; load-test before
  raising the concurrency claim.
- Docker Compose with the `ui` profile; no Katra profile; `MEMORY_BACKEND=postgres`.
- Caddy on the host, automatic Let's Encrypt TLS, `Referrer-Policy: no-referrer`.
- The API, Postgres, Redis, MinIO, Formance and MCP gateway stay loopback-only.
- Separate JWT keypair, DB/MinIO credentials and `SANDBOX_LINK_SECRET` from
  every other deployment. Secrets live in Secret Manager; the VM service
  account can read only the sandbox secrets.
- Nightly full reset (03:00 UTC): export analytics/bug rows, `compose down -v`,
  `compose up -d`, wait for health, run the seed, smoke-test. A failed reset
  alerts and leaves the previous state recoverable via a disk snapshot.

## Entry flow

1. Visitor submits the site form (`type=sandbox`, consent). The site records a
   `signup_id` and sends an email.
2. Link: `https://sandbox.ledger-chat.com/#e=<email>&id=<signup_id>&exp=<unix>&t=<hmac>`
   where `t = HMAC-SHA256(SANDBOX_LINK_SECRET, "sandbox:<email>:<id>:<exp>")[:32]`.
   The fragment never reaches a server or referrer.
3. The landing page shows "Enter the sandbox"; the button POSTs the fragment to
   chat-ui. Email scanners that only GET the page do not consume anything.
4. chat-ui calls the API's internal redeem endpoint with `X-Sandbox-Secret`.
   The API verifies the HMAC and expiry, creates/reuses a synthetic sandbox user
   (`sandbox+<hash>@sandbox.invalid`, role `accountant`), records the redemption
   (email hash, not the address), and returns a JWT.
5. chat-ui sets `aa_session` (`HttpOnly`, `Secure`, `SameSite=Lax`, 8 h) and
   redirects to `/`.

## Feature slices

| # | Contract | Delivers |
|---|---|---|
| F1 | `CONTRACT-F1.md` | Signed-link verification, redeem endpoint, synthetic user, cookie session, landing page, login closure |
| F2 | `CONTRACT-F2.md` | Sandbox guards, owner-fallback removal, long session, UI banner/hidden admin controls, share-to-site link |
| F3 | `CONTRACT-F3.md` | US/UK/EU seed, fixed IDs, opening balances + sample journals + pending approvals, reset script, compose override |
| F4 | `CONTRACT-F4.md` | Website token with signup ID + expiry + separate secret, tracking, copy, CTA landing, privacy note |
| F5 | `CONTRACT-F5.md` | GCP VM/static IP/firewall/secrets/Caddy/monitoring, first deploy, runbook |

## Key decisions

- **Shared, interactive companies, nightly reset.** This is the cheapest way to
  show a real ledger with multiple visitors. It means visitors can see each
  other's edits and data. The banner says so. Per-visitor clones are a later
  option if privacy or interference becomes a problem.
- **Accountant role.** It can exercise every operational workflow but cannot
  administer. `viewer` cannot read invoices/reconciliation today; `bookkeeper`
  cannot post journals. Accountant is the only role that demos the product.
- **Stateless links + nightly full reset.** The link remains valid after a
  reset; the visitor's session and data do not. This is simpler and safer than
  preserving a partial database through a reset.
- **No Katra profile.** The public sandbox uses Postgres chat memory; Katra
  adds three stateful services and per-account isolation work that is not
  needed for a demo.
- **No MCP exposure.** The gateway is built and health-checked but loopback-only.

## Risks and mitigations

| Risk | Mitigation |
|---|---|
| Shared companies show one visitor's edits to another | Banner, nightly reset, demo-only data, no PII fields, bug-report screenshot stays private |
| One visitor deletes/breaks the demo | Accountant role, sandbox guard, no company write, DB reset |
| Link forwarded or leaked | HMAC + expiry, synthetic low-privilege user, rate limits, monitoring; no real privileges to steal |
| Email scanners consume the link | Token in fragment + explicit POST button, never consumed on GET |
| LLM cost/abuse | Per-user/global quotas, dedicated key, daily budget alert, chat kill switch |
| Reset breaks Formance parity | Full `down -v` wipes both stores; seed runs after health; smoke test checks trial balance |
| Capacity unknown | Start 4 vCPU/16 GB; load-test 20/50/100 users; cap sessions and publish the tested number |
| Visitor emails leak via bug issues | Synthetic user emails; `BUG_REPORT_GITHUB_REPO` sandbox repo/label; screenshot remains stored |
| DNS/TLS cutover | Static IP first; DNS A record; Caddy retries; test with the IP and final domain before enabling the site link |

## Out of scope for this pass

- Per-visitor company clones or per-visitor databases.
- Paid-tier features, Paddle, invoice emailing/payment links, bank feeds.
- Multi-region or autoscaling.
- A custom admin dashboard; Cloud Logging + a daily summary is the first cut.
