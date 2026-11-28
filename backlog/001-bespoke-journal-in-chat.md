# 001 — A bespoke journal entry described in the chat

**Status:** proposed, not scheduled. Nothing below is implemented.
**Found:** 2026-11-28, answering "can I ask the chat to create a bespoke journal
entry, if it can be described in the chat?"
**Shape:** one new transaction skill in the orchestrator pipeline (the chat box).

---

## The ask

A user knows the double entry they want and can say it in words:

> "Reclassify £240 from Motor Expenses to Office Expenses, 30 November."
>
> "Write off £1,850 of the old stock as obsolete — Dr Stock Write-off, Cr Stock."

Today the chat box cannot do this. It can do eleven *named* transaction shapes,
each with a fixed facts schema; a described reclass matches none of them, so the
classifier either picks the nearest wrong skill or asks a clarification it can
never satisfy. The user is left to construct the entry by hand.

## What exists today, and why it is not enough

The chat box calls `POST /api/v1/orchestrator/message`
(`chat-ui/index.html` → `chat-ui/server.py:354`), which classifies the sentence
into one of twelve skill ids (`api/src/services/orchestrator.py:87-104`) and then
builds the entry with a constructor from `CONSTRUCTORS`
(`api/src/constructors/__init__.py:97-109`).

The journal-shaped skills are all *fixed*:

| Skill | Its facts (`api/src/constructors/facts.py`) | What it can express |
|---|---|---|
| `journal-accrual` (`:92`) | `expense_account_code`, `amount_pence`, `period_end_date`, `description`, `reversal_date`, `is_provision` | Dr **an expense** / Cr **accruals**, one amount, optional auto-reversal |
| `depreciation` | `asset_account_code`, `cost_pence`, `useful_life_months`, `period_end_date`, `method` | Dr depreciation / Cr accumulated depreciation |
| `prepayment` | `direction`, `account_code`, `total_pence`, `start_date`, `end_date`, `release_schedule`, `bank_account_code` | prepayment / deferred income + release |
| `opening-balances` | `OpeningBalanceItem` list | the opening entry only |
| `payroll` | `gross_pence`, `paye_pence`, both NICs, pension, `bank_account_code` | one payroll shape |
| `bank-transfer` | from, to, amount | bank to bank |

None of them accepts "debit this account, credit that account, this much". The
system prompt states the boundary plainly (`api/src/services/orchestrator.py:371`):

> "You NEVER construct journal entries, compute debit/credit legs, choose which
> account is debited or credited … a deterministic layer does that after you
> return facts."

That is a deliberate design — the model returns facts, the constructor decides
legs. A bespoke journal is the one case where the *user* is the deterministic
layer, and the current schema has no way to say so.

## The capability already exists — on the other chat pipeline

`gl.journal_entry` is a real, schema'd tool
(`api/src/skills/registry.yaml:137`, implemented at
`api/src/services/tool_executor.py:496`):

```yaml
postings:
  - account_id: "7500"     # account code or UUID
    amount: 24000          # integer pence
    side: debit | credit
required: [date, postings]
```

It accepts any number of legs, resolves codes through the chart of accounts,
enforces double entry in the service layer
(`api/src/services/transaction_service.py:259-263`), and posts through the same
approval gate as every other route (`tool_executor.py:35-57`; below
`AUTO_APPROVE_THRESHOLD` = £500, `api/src/services/approval_service.py:129`, it
posts immediately, at or above it leaves a draft with an approval request).

**Two reasons it does not answer the ask.** It lives on the tool-calling pipeline
(`POST /api/v1/chat/message` → `api/src/services/chat_service.py:267-330`, the
chained-tool loop) which the app's UI does not call — the box is wired to the
orchestrator. And it
**posts**, rather than producing a preview the user reads and approves; the chat
box's review-then-approve loop is the safety property users actually rely on.

## Proposal: a `journal-manual` skill in the orchestrator pipeline

Add a twelfth transaction skill whose facts are the legs, so the chat box can
preview a bespoke entry in the same flow as everything else.

**Facts** (`api/src/constructors/facts.py`):

```python
class ManualPosting(BaseModel):
    account_code: str          # must be an ACTIVE code from the COA in the prompt
    side: Literal["debit", "credit"]
    amount_pence: int          # > 0

class ManualJournalFacts(BaseModel):
    postings: list[ManualPosting]   # 2..8 legs
    effective_date: date
    description: str
    reference: str | None = None
```

**Constructor** (`api/src/constructors/entry_constructors.py`): map each posting
to a `ConstructedEntry` leg, resolving `account_code` through the same `codes`
mapping the other constructors use, and produce `formance_postings` with
`build_formance_postings` — never a second implementation (the module docstring
at `api/src/constructors/__init__.py:13-15` states this rule). Refuse an unknown
or inactive code with `ConstructorError`, never a silently empty leg.

**Prompt** (`api/src/services/orchestrator.py`): add the skill to
`SKILL_DESCRIPTIONS` and `FACTS_MODELS`, with two rules:
1. Quote back the account **code and name** for every leg, taken from the Chart
   of accounts section — the model may not invent a code.
2. If the described account cannot be matched to exactly one listed code, return
   a clarification naming the two or three candidates — do not guess. This is
   the F50 rule applied to account choice: ask, do not answer.

**Preview**: every leg visible with code, name, Dr/Cr and amount, and the
totals, so the human checks the entry before it posts. The preview already
renders `PreviewLeg`s (`orchestrator.py` `PreviewLeg`); a manual journal must not
hide a leg behind a summary line.

## Acceptance criteria (contract-shaped)

1. "Reclassify £240 from 7500 Motor Expenses to 5000 Office Expenses on
   30 November" → a preview with exactly two legs, £240 each, the right sides,
   and that description; approving posts a balanced entry.
2. Three or more legs balance to zero and preview leg for leg.
3. Unbalanced postings are refused (422 from the service, as today) — the
   constructor must not "fix" them by adding a plug leg.
4. An unknown or inactive account code asks a clarification; no draft is created.
5. A manual journal asks for no counterparty (it has no expense/revenue
   *counterparty* in the F46 sense) and the F48 duplicate gate stays inert (no
   `document_reference`).
6. Below £500 it posts on approval; at or above it produces an approval request —
   unchanged from every other path.
7. The chat path's description rule is untouched (F49 changed document uploads
   only).

## Risks, and what bounds them

| Risk | Bound |
|---|---|
| The model picks the wrong account code | COA in the prompt + "closest listed" rule + clarification rather than a guess + the preview showing every leg |
| A leg is missed and the entry still balances (four legs described, two built) | the constructor builds exactly the postings it was given; the preview shows every leg and the totals; a missing leg shows as an unbalanced or visibly wrong entry, and the user rejects |
| The entry balances but is economically wrong | same as any manual journal: the human approves it. This is why the flow must stay preview-then-approve rather than post |
| Amounts in pounds where pence are expected | schema says pence (`amount_pence`), the prompt already carries the "£50.00 = 5000" rule for every skill |
| Users describing VAT-inclusive figures | out of scope; VAT legs are the VAT skills' job, and the clarification should say so |

## Open product questions (a human must decide these)

1. **May a manual journal touch control accounts** — 1100 Trade Debtors, 2100
   Trade Creditors? Posting there desynchronises the contact sub-ledger from the
   GL (aging, statements, F51's merged history). Recommended: refuse, and say
   why in the clarification.
2. **May it touch bank accounts?** A journal that moves a bank balance is how a
   reconciliation quietly stops reconciling. Recommended: refuse, pointing at
   `bank-transfer` and the bank rules.
3. **May it be dated before the lock date / in a closed period?** Whatever the
   other skills do should apply unchanged — but confirm, because a manual journal
   is the classic way to backdate a correction.
4. **Should it support a reversal date** (as `journal-accrual` does)? Useful for
   corrections that must undo at period end; not required for the first cut.

## Not in this item

- No change to `gl.journal_entry` or the tool pipeline; this adds the same
  capability to the pipeline the UI actually uses.
- No new UI: the existing preview and Approve/Reject buttons carry it, provided
  the preview lists every leg.
- No editing of legs in the UI. A wrong leg is a reject and a rephrase, as with
  every other skill.

## Process, when it is scheduled

One loop cycle: write the contract into `docs/loop/`, generator implements,
an independent verifier checks both suites and probes the three failure modes
above (unknown code, unbalanced, control-account), then deploy. Estimate: small —
one facts model, one constructor, one prompt rule, one preview field, tests.
