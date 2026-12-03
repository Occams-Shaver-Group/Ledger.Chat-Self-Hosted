# CONTRACT-KEYS-SELFHOSTED — port the credential vault to self-hosted

Loop: loop-director port verification. Target branch: `feature/admin-keys-selfhosted`
from `sandbox/live-sandbox` at `09b0887`. Repository:
`/Users/johnpellew/agentic-accounting-v3`.

## Goal

Bring the complete cloud credential-vault feature (F1-F6) to the self-hosted line with
behavioural parity, no self-hosted regressions, and then fast-forward
`sandbox/live-sandbox` and push `origin`.

## Port method (already applied)

Six `git cherry-pick -x` commits, in order, with no conflicts:

- `82835cd` F1 store core (from `33cdae1`)
- `622b90d` F2 admin API (from `037412a`)
- `90504ad` F3 runtime resolution (from `a09f807`)
- `c0dc556` F4 chat-ui panel (from `b5432e8`)
- `27c1634` F5 hardening (from `b0928f1`)
- `9ade28c` F6 WebSocket (from `871fec7`)

The feature files are the same code; no re-implementation and no cloud-only file may be
introduced. `docs/loop/admin-keys/` is part of the feature.

## Self-hosted acceptance

- API full suite: **4149 passed / 27 failed / 50 skipped**, and the `FAILED` set is
  byte-identical to the self-hosted baseline `/tmp/selfhosted-baseline.log` (3989/27/50).
- chat-ui full suite: **290 passed / 1 failed**, the failure being the pre-existing
  `tests/test_server.py::test_f56_inline_script_parses`; baseline was 236/1.
- `alembic heads` = `065`; the golden manifest `--check` = OK (176 entries).
- `git status` clean; `git diff --stat 09b0887..HEAD` contains only the feature files
  (models, services, routes, validators, migration 065, tests, chat-ui, compose/env,
  scripts, docs). No `cloud/` overlay, no `deploy/lab` change, no MCP doc drift beyond
  the 11-route count.
- Feature parity: 11 API credential routes; 9 chat-ui proxy routes + modal; user >
  entity > config resolution; WS per-message context; rate limit; Origin guard;
  write-only secrets; RBAC; audit.
- No secret in any test output, diff, or docs.

## Verifier steps

1. `git status --porcelain` must be empty; confirm the six commits and their
   `(cherry picked from commit ...)` provenance; `git log --oneline 09b0887..HEAD`.
2. `git diff --stat 09b0887..HEAD` and spot-check: no cloud-only files; the feature code
   is present; the self-hosted API/chat-ui files are the same shape as the feature.
3. Run the API suite independently:
   `cd api && .venv/bin/python -m pytest -q > /tmp/selfhosted-port-verify.log 2>&1`
   Compare counts and the FAILED set to `/tmp/selfhosted-baseline.log`.
4. Run the chat-ui suite:
   `cd chat-ui && ../api/.venv/bin/python -m pytest -q`
   Only the pre-existing parse failure may remain.
5. Run `alembic heads` and the isolation manifest check.
6. Check parity and poison: a missing route/UI/WS path; a cloud-only import; a secret in
   a response/log; a guard count that was weakened rather than moved; a test that was
   skipped to make the port green.
7. Report PASS/FAIL with exact counts and any contract violations. The director will
   fast-forward `sandbox/live-sandbox` and push `origin` only on PASS.

## Report schema

```json
{
  "verdict": "pass|fail",
  "api_suite": {"passed": 0, "failed": 0, "new_failures": []},
  "chatui_suite": {"passed": 0, "failed": 0, "new_failures": []},
  "manifest_check": "pass|fail",
  "alembic_head": "065",
  "parity_findings": ["..."],
  "forbidden_files": ["..."],
  "secret_leaks": ["..."],
  "summary": "..."
}
```
