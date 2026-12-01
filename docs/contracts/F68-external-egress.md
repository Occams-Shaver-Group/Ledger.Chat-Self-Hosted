# CONTRACT F68 — external egress (`DISABLE_EXTERNAL_EGRESS`)

**Status:** implemented 2026-12-01 on the self-hosted tree. Default is
`false`, so an existing deployment is byte-for-byte unchanged until the
operator opts in.

## Why the feature exists

The self-hosted product is sold to owners who may run it on an air-gapped
host with a local LLM. Two features quietly break that promise:

1. **Bug-report triage** sends the report's notes and up to 4,000 characters
   of console to JEV (TypeSafe) through OpenRouter.
2. **The LLM itself** defaults to a public provider, and the chat UI's
   plain-English books path calls it directly.

The owner asked for an explicit switch, not a documentation caveat. The
switch must be checkable in one place and must fail closed when the
deployment is misconfigured.

## Invariants

With `DISABLE_EXTERNAL_EGRESS=true`:

1. **JEV is never asked.** `triage_service.triage()` returns
   `hold / layer="egress"` with the note
   `external egress disabled (DISABLE_EXTERNAL_EGRESS=true); report held
   locally`; `triage_service.configured()` is `False`; `ask_jev()` refuses
   even if called directly.
2. **The chat gate skips both JEV calls.** The free deterministic pre-screen
   still runs. Every message takes the existing transaction/query path;
   JEV's `advice` / `non_accounting` routing is unavailable.
3. **Nothing is published.** `bug_report_service.file_issue()` returns an
   error without a request; notification email is skipped. A report stays in
   `bug_reports` with status `held` (or `quarantined` when the local
   pre-screen fires) and is visible to the owner.
4. **The LLM is local.** The API refuses to start when `LLM_API_URL` is not
   loopback/private/`.local`, or when `LLM_VAULT_URL` is set (the vault is a
   capability broker). The shared `llm_vault.post_chat()` re-checks at call
   time, so a runtime settings change cannot point it back out.
5. **Broker calls cannot leak.** `vault_capability.post_json()` refuses both
   a non-local `*_VAULT_URL` and a non-local upstream target. This covers
   JEV, GitHub and any future capability caller.
6. **Toggle off is a no-op.** All checks short-circuit; the existing tests
   and live behaviour are unchanged.

## Surface map

| Surface | Toggle `false` | Toggle `true` |
|---|---|---|
| Bug-report triage | JEV via broker or `JEV_API_KEY` | local pre-screen, then `hold` |
| Chat gate | JEV injection + request-type | local pre-screen; `REQUEST_TX`; score `0.0` |
| Document upload screen | JEV injection | local pre-screen only |
| GitHub issue | broker | skipped (`file_issue` returns an error) |
| Bug-report email | SMTP / AgentMail | skipped |
| LLM (API + chat-ui books) | configured endpoint / vault | local endpoint only; vault refused |
| Capability broker | configured | local endpoint/target only |

## Configuration

```bash
DISABLE_EXTERNAL_EGRESS=true
LLM_API_URL=http://localhost:11434/v1/chat/completions
LLM_MODEL=llama3.1
# LLM_VAULT_URL must be empty
```

For the systemd deployment (`aa-api`/`aa-ui`), `EnvironmentFile=` carries the
toggle and `start-api.sh`/`start-ui.sh` export the LLM URL. Air-gapped setup
requires editing both scripts to the local endpoint, removing
`LLM_VAULT_URL` from `/etc/ledger-chat/api.env` and `ui.env`, and supplying a
non-empty placeholder `LLM_API_KEY` when the local server ignores auth.

The startup error names the offending value and the fix; it never prints a
key. `is_local_host()` accepts loopback and private/link-local IPv4/IPv6,
`localhost`, `*.local`, Docker Desktop's host aliases and single-label
compose service names.

## Verification

- `api/tests/unit/test_egress_policy.py` — 32 tests: parsing, host
  classification (including IDNA dot lookalikes), startup validation, JEV
  hold, pre-screen preservation, chat bypass, skipped issue, broker refusal,
  LLM refusal (direct and vault).
- Existing suites (`test_triage_service`, `test_chat_gate_service`,
  `test_bug_report_service`, `test_llm_vault`) pass unchanged.
- The API unit suite has two pre-existing failures in
  `test_multi_entity_scope.py` (the route is 503 when JEV is unconfigured);
  they reproduce on `HEAD` without this change.

## Honest scope

The switch covers the app's own JEV, bug-report publication, LLM and
capability-broker paths. It does **not** reconfigure integrations the
operator adds separately:

- scheduled report email (SMTP or AgentMail) — leave `SCHEDULER_ENABLED=0`
  or configure no mailer for a hard air-gap;
- open banking / bank feeds, FX providers and HMRC MTD submissions;
- Katra memory (`KATRA_ENABLED=false` by default).

For a network-level guarantee, run the stack with no outbound route. This
switch is the application-level belt to that braces.
