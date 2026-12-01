# CONTRACT F70 — honest bug-report status

**Status:** approved 2026-12-01.

## Why

The sandbox stored report `2d3e60ee-…` with `status="filed"` but
`issue_number=NULL` and `transport_error="GitHub is not configured
(GITHUB_VAULT_* unset)"`. The UI said “filed”, cleared the form, and no issue
existed. `submit()` sets `status="filed"` **before** `file_issue()` returns;
`file_issue()` correctly returns `(None, None, error)` when GitHub is not
configured.

## Invariant

`bug_report_service.submit()` must set `report.status` from the filing
outcome:

- `filed` only when `issue_number` is not `None`;
- otherwise `held`, preserving `transport_error`;
- the route then returns the existing `_MESSAGES["held"]` (“Your report was
  saved. It is being reviewed before anything is sent.”) and the UI’s existing
  `status === 'filed' ? ok : warn` receipt shows the warning.

No new screens, migrations or GitHub transport. The report remains stored and
local; the sandbox’s missing `GITHUB_VAULT_*` is an operational config gap, not
a reason to lie.

## Files / tests

- `api/src/services/bug_report_service.py`
- `api/tests/unit/test_bug_report_service.py`: `file_issue` returns
  `(None, None, "GitHub is not configured…")` → status `held`, `issue_number`
  None, `transport_error` set; a successful `(19, url, None)` → `filed`.
- Do not touch the advice-harness files.
