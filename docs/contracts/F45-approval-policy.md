# F45 — Approval policy: a requirement nobody can satisfy is a dead end

Found in live use on 2026-11-28. A £1,500 purchase registered correctly and
then could not be completed: the request it created needed two approvals on an
account with one user, and that user was the requester — whom the service
refuses to let approve. The transaction sat in draft with no way forward.

## What was wrong

1. **The level count ignored who exists.** `calculate_levels(amount)` returned
   2 for anything £500–£2,000 regardless of the account's users. One user
   cannot supply two independent decisions.
2. **The requester was always refused**, even as the only user. Correct as a
   control, fatal as an absolute: `total_levels × "someone else"` was never
   checked against reality.
3. **The posting gate built its request by hand.** `orchestrator._enforce_approval`
   wrote an `approval_requests` row with **no `approval_steps`**, so even a
   legitimate approver hit `StepNotFoundError`.
4. **Reject was stricter than approve.** `reject_step` required the caller's
   role to be *literally* in `LEVEL_ROLES[level]`, so an `owner` was refused at
   level 1 (`bookkeeper, accountant`) — the escape hatch was shut for the most
   senior user.
5. **There was no control to approve a request.** A draft's Approve button
   posts the entry, and posting returns 409 until the *request* is approved.
   Nothing in the UI could approve a request, so the only route was the API.

## The rule now

```
tier    = (dual approval off, or amount < threshold) ? 1
        : max(2, calculate_levels(amount))          # 2, then 3 above £2,000
levels  = min(tier, max(independent_approvers, 1))  # never more than exist
auto    = amount < min(£500, threshold) and levels == 1
solo    = levels == 1 and independent_approvers == 0
```

`independent_approvers` counts active users with an approver role **excluding
the requester** (level L needs L users besides them). `solo` means the
requester's own decision is the only one available; it is **recorded on the
request** (`solo_approver`) so the audit trail shows a self-authorised payment
rather than implying a second signature that never existed.

Two invariants follow, and both are enforced:

- **A pending request is always decidable.** If a request is pending and the
  remaining levels outnumber the approvers who could decide them (a legacy row,
  or a user deactivated mid-flight), `approve_step` completes it at the level
  reached and marks it `solo_approver` — it never strands the transaction.
- **Refusing is never harder than approving.** Same hierarchy-aware role rule
  in both, and the requester can always withdraw their own request.

## Settings (owner/admin only)

`GET|PUT /api/v1/approval-settings/` — `dual_approval_enabled` (default
**false**: single-user auth until the business turns two-person approval on),
`dual_approval_threshold_pence` (default 50000). The response also reports
`available_approvers` and `effective_max_levels`, so the UI can say what the
policy actually does rather than only what it says: turning dual approval on
with one user still yields one level, and the screen says so.

Migration `025` creates the singleton and repairs the rows already stuck:
caps `total_levels` at what the account can satisfy, inserts the steps that
were never created, and writes `approval_mode`/`solo_approver`.

## What the user sees

- Chat, sole user, £1,500 → draft + one decision; the assistant says the
  approval is yours to give and that approving the draft then posts it.
- Chat, 2+ users, £1,500 with dual on → "requires 2 approvals from different
  people; the person who raised it cannot be one of them."
- UI: the draft's **Approve** button, on a 409 `approval_required`, approves
  the request as the signed-in user and retries the post once. If the API
  refuses (an independent approver exists), the panel says who is needed.

## Tests

`tests/unit/test_approval_service.py` (policy table, solo approval, the cap,
reject by owner/requester), `tests/unit/test_approval_gate.py` (the gate
creates steps, and honours the policy), `tests/unit/test_approval_routes.py`
(settings shape + the owner/admin guard), `tests/unit/test_chat_tool_approval.py`
(the message tells a sole user how to finish),
`chat-ui/tests/test_server.py` (the settings and approve proxies).
