# F64 — the self-hosted compliance queue

Decided 2026-11-29 after the market-gap analysis
([`docs/reviews/market-gap-2026-11-29.md`](../../reviews/market-gap-2026-11-29.md)).
Scope rule, in the owner's words: **build only the self-hosted version now**;
the hosted tier will fork and extend the codebase for feeds, invoice delivery,
VIES, MTD ITSA, 1099 and i18n.

## The queue, in build order

| Iteration | Capability | Why here in the order |
|---|---|---|
| **F64-1** | **Cash-basis recognition** — done (`42bd492`); evidence: [`TESTING-EVIDENCE-F64-1.md`](TESTING-EVIDENCE-F64-1.md) | Smallest of the three, unblocks the US audience, and the setting + refusal already exist — this replaces a 409 with a number |
| **F64-2a** | **EU e-invoice output** (EN 16931 UBL 2.1 + Factur-X/CII generation) — contract `CONTRACT-F64-2.md` | A legal blocker in mandated EU markets; self-hosted scope is generation/export and import, **not** a Peppol access point (that is a hosted service) |
| **F64-2b** | **Supplier e-invoice import** (a supplier's UBL/CII → a draft bill) — contract `CONTRACT-F64-2b.md` | Needs the parser and the same semantic model F64-2a builds |
| **F64-2c** | **Hybrid Factur-X** (CII embedded in a PDF/A-3) | Only worth it once the CII document exists; PDF/A-3 is its own job |
| **F64-2d** | **Official XSD/Schematron validation** | Turns "we implement EN 16931 rules" into "the artefact validates" — after the documents are right |
| **F64-3a** | **Transaction-level FX — the base ledger** — contract `CONTRACT-F64-3.md` | The largest: a foreign document at an explicit rate, postings translated into the entity's base currency; settlement differences (3b) and revaluation (3c) follow |
| **F64-3b** | **Settlement differences** | Needs the payment-to-invoice allocation the ledger does not store yet |
| **F64-3c** | **Period-end revaluation** | Open foreign AR/AP at the closing rate, with reversal |

Each iteration follows the F63 discipline: a contract in `docs/loop/f64/`, one
atomic change, independent verification (implementer → verifier → fix → re-verify),
a real-Postgres proof on a scratch database, and a commit. Production deploy only
when the iteration is verified, with the runbook in `docs/loop/f63/DEPLOY-F63.md`
as the template.

## F64-1 — cash-basis recognition (next)

**Goal.** A `cash` company's P&L is computed, not refused; the balance sheet and
aging stay refused until their cash semantics are designed (a cash balance sheet
omits debtors/creditors — that is F64-1b, not this iteration).

**Design questions to settle in the contract, from the code, not from memory:**

1. How a receipt settles an invoice today: does `mark_paid` link the payment
   transaction to the invoice, or only flip a status? The cash-basis answer
   depends on whether settlement is a *fact* the ledger holds or must be derived.
2. If it must be derived: FIFO allocation of customer receipts to outstanding
   invoices **per contact**, by date. No new table if the derivation is
   reproducible; a table if the allocation must be auditable.
3. VAT: cash revenue is the **line net** of invoiced sales whose AR is settled in
   the period — never the gross receipt, whose VAT belongs to 2210 and its own
   scheme. Partial settlement recognises proportionally.
4. Expenses: the purchase side has no bill-by-bill model (documents are
   attachments; AP is a balance). Either derive cash expenses from AP movement
   **net of recoverable VAT where the split is determinable**, or refuse the
   expense side with a named limit — decide after reading the purchase paths.
5. The shape: a `basis=cash` P&L whose revenue and direct costs/expenses are
   settlement-recognised, with an auditable disclosure block (accrual figure,
   adjustment, cash figure) so a reader can reconcile. Never silently different
   from the accrual report.

**Out of scope for F64-1:** a cash balance sheet, cash-basis aging, cash-basis
sales-tax returns (US sales tax is a sale-date tax), and any change to the tax
engine.

## Hosted-only (not built now)

Live bank feeds (Plaid/TrueLayer), invoice email + pay links, VIES validation and
reverse-charge reporting, MTD ITSA, 1099-NEC, multi-lingual UI, EU-hosted
residency. Tracked in the analysis doc's decision table.
