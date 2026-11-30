# F65 — documentation truth pass and boot seeding

Deployed **2026-11-30 12:34 UTC** with the docs commit `03a3b7a` (code
`b11383c`). No migration; schema stays **046**.

## What was wrong

A parallel audit of `README.md`, `FEATURES.md`, `USER_MANUAL.md` and
`MCP_DOCUMENTATION.md` against the code found **167 non-accurate claims**
(six read-only audits, each verdict tied to a file and line). The material
ones a promoter would have repeated:

- FX was described as refused; explicit-rate FX, settlement differences and
  AR/AP revaluation are implemented (F64-3).
- Cash-basis P&L was described as refused; it exists. Only the balance sheet
  and aging are refused.
- MTD was called "scaffolding"; a real HMRC client exists (test API by
  default) with MVP limits — hardcoded `periodKey "#001"`, arithmetic-only
  "digital links", audit entries computed not stored.
- "Every report is triaged before it leaves the app" hid that the triage call
  itself sends notes and up to 4,000 characters of console to OpenRouter.
- "Zero cloud dependency" was false: DeepSeek by default, OpenRouter triage,
  GitHub/email for bug reports, optional Katra/AGMT, Google Fonts in the UI.
- Live bank feeds were called a provider abstraction; every sync is mock data.
- Roles were described as enforcing writes; only auth is enforced — a viewer
  can post transactions.
- The worker was said to run both suites; it asks the agent to, and does not
  gate the PR on them.
- The 14 default tax rates had **no caller** outside tests: a fresh install
  started with an empty `tax_jurisdictions` table despite the docs telling the
  operator to "run the seed once".

## What shipped

- `docs/COMPLIANCE.md` — per-region scope (GB/US/DE/FR/IE/NL), what may and
  may not be claimed, standards semantics (`valid` vs `official.status`), the
  five egress paths, retention and GDPR boundaries, and an operator checklist.
- `FEATURES.md` rewritten as a checked capability map with a deliberate
  boundaries section (189 lines, 112 insertions / 103 deletions).
- `README.md` and `USER_MANUAL.md` corrected at the claims listed above,
  including chart counts (44/59/54/69/49/64/34/49), head `046`, 2,787 API
  tests, 152 operations / 44 MCP tools, and the real network egress list.
- Boot seeding (`b11383c`): `seed_tax_jurisdictions_safely()` in the API
  lifespan; idempotent, never overwrites an edited row, never blocks startup.
  Asserted at the lifespan entry point, not only in the helper.

## Two scope defects documented, not fixed

1. **UK VAT is account-global.** `vat_periods`/`vat_returns` have no
   `entity_id`, and the 9-box query filters only status and dates.
2. **The 9-box sums account code `2210`**, which the US charts
   (`us_llc_accrual`, `us_c_corp_accrual`) use for **Customer Deposits** — a
   US deposit credit is counted as UK output VAT. Do not run a UK return on a
   deployment that also keeps US books until this is scoped.

Both are stated in `docs/COMPLIANCE.md` §3 and `README.md` under "Not
implemented".

## Verification

| Check | Result |
|---|---|
| api | **2787 passed / 52 skipped** (4 new seeding/lifespan tests) |
| chat-ui | **159 passed** |
| live api / ui | `/health` 200, `/` 200, `APP_BUILD` = `03a3b7a` |
| live tax rates | `tax_jurisdictions` = **14** rows; no seed warning in the API journal |
| deploy | `~/aa-work` reset to `origin/main` = `03a3b7a` |

## Still to do (next phase)

- `MCP_DOCUMENTATION.md` and `SKILL.md`: 27 parameter/inventory inaccuracies,
  starting with `vat.*` taking a return id where the docs say a period id,
  `recon.*` needing `reconciliation_id`, and `gl.*` gateway calls missing the
  `postings`/`idempotency_key` the REST route requires.
- Deployment modes for the self-host user (compose vs the systemd host
  deployment; what `docker compose up` still needs).
