# F46 — Every purchase and sale names a counterparty

Found in live use on 2026-11-28: a £1,500 photocopier was recorded through
chat and the ledger row had **no counterparty**. Half the live ledger was like
that (7 of 14 transactions), because `contact` was an optional tool parameter
and the handler wrote `contact_id = None` without a word.

## Why it matters more than it looks

`contact_id IS NULL` cannot be told apart from an omission. The counterparty is
the first thing an auditor, a VAT inspector or the owner asks about a payment,
and it is what makes a purchase part of a supplier's history rather than a
number in an expense account.

## The rule

**A purchase or a sale always has one.** A private seller, a market stall, a
cash purchase is a counterparty too — recorded as **`Cash`** (contact type
`other`) — so "no supplier record" is a fact on the row, not an absence.

Journals are not covered by this, deliberately: depreciation, accruals, VAT
postings and payroll legitimately have no counterparty, and `contact_id`
stays nullable on `transactions` for them. The rule lives at the capture
boundary (the GL tools), not in the ledger.

## Capture: ask, do not invent

- `gl.record_expense` and `gl.record_income` require `contact` in their
  schema, with a description that says: *if the user has not named one, ASK —
  do not invent a name, do not leave it blank; "cash" is a valid answer.*
- The prompt carries the same rule (OPERATIONAL RULES #10).
- Both handlers check the counterparty **first**, before any account lookup or
  write, and raise a question-shaped error when it is missing:
  *"No counterparty given. Ask the user who the payment went to … a supplier
  name, or 'cash' if it was a private seller or a cash purchase."*
  The tool error goes back to the model as the result, so the next thing it
  does is ask.

Measured live: *"I just bought a desk lamp for GBP 700.00"* → the assistant
asked who it was from (naming the cash option) and **created no transaction**.

## Cash

`is_cash_counterparty()` accepts `cash`, `cash purchase`, `cash sale`,
`petty cash`, `private seller`, `private individual`, `second hand`.
`resolve_counterparty()` maps them all to one contact named `Cash`
(type `other`), so a hundred private purchases are one counterparty, not a
hundred invented names. Anything else is found or created with the direction's
type: `supplier` for money out, `customer` for money in — the income path used
to type new contacts `supplier`.

## Repair

`PATCH /api/v1/transactions/{id}/counterparty` `{contact: "<name>" | "cash"}`
works on posted rows as well as drafts: the omission is a record-keeping gap,
not a posting decision. The previous value and the caller are logged
(`instrument.log_event`, event `counterparty_set`). The chat UI exposes it from
the account drill-down — an amber **missing** marker with a **set** button on
any row that has no counterparty.

The **type** is inferred when the contact is new: a Revenue posting on the row
means a customer, anything else a supplier (an invoice's counterparty must not
land in the supplier list). An explicit `type` overrides it, and an existing
name keeps the type it already had — stamping the MacBook Pro with `Apple`
attached it to the existing supplier rather than creating a second one.

## Second pass: the UI pipeline, and asking with the answer in it

The first pass fixed the chat-tool path. The owner then sent *"i just paid for
the office phone bill for 200 quid"* through the **UI**, which uses the
orchestrator (F6), and the draft still went through blank: that path's contact
step was "best-effort — a failure degrades to a draft WITHOUT a contact, never
a blocked transaction". Right for a failure to *find* a contact, wrong for a
missing one. Third time this codebase has implemented a policy twice.

- The requirement is **recorded on the row** (`transactions.counterparty_required`,
  migration 026) by the capturer, which knows what it captured. It is not
  guessed at posting time from account classes: payroll and VAT journals carry
  expense legs and legitimately have no counterparty, so "Expense on the row"
  cannot tell a phone bill from a wage run.
- The **posting gate refuses** (`_enforce_approval`, so every posting path is
  covered) with a `counterparty_required` 422 that carries a suggestion.
- The **preview panel asks**: "Who was this paid to?" with the suggestion
  pre-filled and **Approve disabled** until it is answered. Approving then
  records the counterparty and posts, in that order.
- The **suggestion comes from the nature side of the entry** — expense/revenue
  accounts, never the bank leg. (First attempt suggested "Cash" for a phone
  bill because the last payment *from the bank* was the photocopier.)
  Measured against the live ledger: Office Equipment → `Cash` (1 use),
  Office Supplies → `Ryman` (1 use), Telephone & Internet → none yet, so the
  first phone bill asks from scratch and the second proposes the answer.

Journals still pass untouched: an unflagged row posts without a counterparty.

A dash read as "nothing to show"; the gap is now visible and one click from
being closed.

## Tests

`tests/unit/test_counterparty.py` — the alias table, the single Cash contact,
direction types, the blank refusal, the handler asking before any DB work, the
cash id reaching the transaction, and the registry contract for both tools.
`tests/test_chatui_contract.py` / `chat-ui/tests/test_server.py` — the column
renders `esc()`-only and marks a missing one; the PATCH proxy forwards.
