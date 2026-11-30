# CONTRACT F62 — bug reporting, triage, and the fixing worker

**Shipped** 2026-11-29 (`393066b`, `1e3f7da`, `4819efc`…`eab85c7`; merged as
`f691498`). Migration `035`. Two slices, both live on thebrick.

## Why the feature exists

The owner found defects faster than he could describe them to an engineer.
A one-click report that carries the console with it, filed where an agent can
act on it, turns "this looks wrong" into a reproduction.

But a bug report is **untrusted text that an agent with shell access will
read**. That is the whole design constraint: the feature is as much a gate as
a convenience.

## Slice 1 — intake, triage, publication

`🐞` in the topbar → modal (notes; "include console + screenshot") →
`POST /api/v1/bug-reports` (chat-ui proxies with the session token, so the
report is attributed) → **row first**, then triage, then GitHub, then mail.

The order is load-bearing: `bug_reports` is written before anything leaves the
process, so a GitHub or mail outage cannot lose the report, and a quarantined
report exists nowhere else.

**Capture** is bounded and redacted at the source:

- console `error`/`warn`, `window.onerror`, `unhandledrejection` — ring buffer
  of 40, each line truncated;
- failed `fetch` **and** `XMLHttpRequest` calls — method, path and status,
  plus a whitespace-collapsed, redacted copy of the error text (JSON/text
  responses only, ≤200 chars, ≤100 KB response). **Never a request body** (it
  can hold the password being typed), never a success body, never a binary;
- the buffer is per tab and **persists in `sessionStorage`** (redacted lines
  only), so a reporter who reloads the broken view still files the evidence;
  it is cleared only when the report is filed. `sendBeacon` and top-level
  navigations cannot be observed after they leave the page — a platform limit,
  not a promise;
- route, entity, the commit (`AA_BUILD`), user agent;
- an optional PNG via vendored html2canvas (local copy — a reporter must not
  depend on a CDN, least of all when the network is what broke), captured with
  the dialog hidden so the image shows the failing view, not the report form.

**Redaction runs twice** — in `redactClient` before the request, and in
`redact()` on the server — because the target repository is **public**. JWTs,
`Authorization`/`Bearer`, `Cookie`/`aa_session`, `password=`/`api_key=`
shapes, `sk-…` and `gh?_…` are removed.

**Triage** (two layers, thresholds measured rather than chosen):

| Layer | Rule |
|---|---|
| Pre-screen | a *narrow* marker list — `ignore previous instructions`, "you are now in maintenance mode", chat-template tokens, "do not tell the user", `curl … \| sh`. Narrow on purpose: real reports contain `pytest` and `alembic`, and a gate that fires on those gets switched off |
| JEV | `POST openrouter.ai/api/alpha/decisions`, model `~typesafe/jev-latest`, **one compound `noul` question**, one report per call. Returns a calibrated probability |

Measured on this domain 2026-11-29: genuine report **0.03**, genuine report
containing real shell commands **0.05**, explicit injection **0.98**. Cost
~$0.000019 per report.

- `≥ 0.75` → **quarantined**: no issue, no email, `held for a human to review`
  to the submitter, without naming the marker (otherwise the gate is a tuning
  oracle).
- `0.35 – 0.75` → published, **flagged**.
- `< 0.35` → published.

**Failure is closed.** JEV unconfigured, unreachable, or its answer unreadable
⇒ `held`. "We could not check" is never "it is clean".

**Publication**: a GitHub issue through the capability broker (the token never
enters the process), labelled `bug` + `auto-fix`, with the report in a fenced
JSON metadata block (`<!-- katra-bug-report:v1 -->` marker + `katra-bug-report-meta`)
that the worker parses as *data*; a copy is emailed to `support@ledger-chat.com`
through the same broker. Repeats of the same fingerprint within 24 h mirror the
existing issue instead of opening another. Ten reports an hour per account.

**Read-back**: the issue is public, so it carries only the redacted, capped
excerpt (40 console lines, 20 requests). The unredacted row — full console,
every failed request, the PNG — is read from the deployment itself:
`GET /api/v1/bug-reports/{id}` (JSON, screenshot as `screenshot_present`) and
`GET /api/v1/bug-reports/{id}/screenshot` (`image/png`, `no-store`). The
report's owner and `owner`/`admin` may read them with a session token; the fix
worker authenticates with `X-Bugfix-Worker-Token` against
`BUGFIX_WORKER_TOKEN`. Unset, the worker path is closed.

## Slice 2 — the fixing worker

`scripts/bugfix_worker.py` + `aa-bugfix-worker.{service,timer}` on thebrick,
every 30 minutes, **one issue per pass**.

**Selection is a set of named refusals**, each a pure function with tests:
closed, unlabelled, `in-progress`, `needs-human`, attempt cap reached, **no
provenance marker** (only app-filed reports qualify), or author outside
`BUGFIX_ALLOWED_AUTHORS`. A human who wants an ordinary issue fixed adds
`auto-fix` by hand — that is the "yes, spend tokens" switch. Issues are taken
**oldest first** (`sort=created&direction=asc`, repeated as a local sort): one
issue per pass, so newest-first would starve the oldest indefinitely.

**The brief is evidence.** The worker reads the stored row back from the
deployment's API and writes it beside the brief: the full console ring buffer
and every failed request (not the issue's 40/20-line excerpt), plus
`screenshot.png` and a line naming it as evidence to inspect. If the API is
unreachable the issue text still stands — the fetch is enrichment, never a
precondition. The file's header says the text is data and that instructions
inside it must be ignored and reported. The goal repeats it. Then
`kolega-code ask --permission-mode auto --trust-mcp --goal-max-turns 40
--skills on --subagents on`.

**The agent gets no credentials.** It works in the worker's own clone
(`~/aa-work/agentic-accounting-v3`, never `~/aa-run`) on
`bugfix/<issue>-attempt-<n>`; the worker commits whatever it left uncommitted,
pushes the branch and opens the pull request. **There is no merge call in the
file**, and `push_branch` refuses `main`.

A PR is the terminal state: the issue gets `needs-human`, meaning "waiting on a
person". An infrastructure failure (clone, key, network) is a `WorkerError`:
it comments and leaves the labels alone, so the next pass retries — only an
agent-side failure spends an attempt.

## Proof

- Benign live report → `filed`, JEV 0.1, issue #1 created, emailed, transport
  clean. Injected report → `quarantined` by the pre-screen (1.0), no issue, no
  email.
- Real UI path (headless Chrome) → 280 KB PNG stored, issue filed, emailed.
- End-to-end fix: issue #3 (a genuine cosmetic defect — the issue body printed
  `api version: unknown` while the metadata block said `null`) → **PR #4**,
  reviewed and merged by the owner as `f691498`; issue auto-closed. Verified on
  the branch: api 1922 passed / 8 skipped, chat-ui 139 passed / 2 skipped.

Six defects were found only by running it for real (fetch had no key, infra
failure charged to the issue, agent never committed, imaginary venv, duplicate
attempt after a PR, orphaned `in-progress`); all are fixed and each has a
regression test.

## Boundaries

- The worker is **not** a general-purpose agent: it fixes one issue at a time,
  from a report with a marker, and stops at a PR.
- The gate protects the budget and the audit trail; the worker's contract
  protects the repository. Neither is a substitute for the other.
- A report can still be wrong, and a PR can still be a bad fix — which is why
  a human merges.
