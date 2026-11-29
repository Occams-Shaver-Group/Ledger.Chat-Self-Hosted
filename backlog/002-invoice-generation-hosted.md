> **Status 2026-11-29 — partly shipped, keep the rest as a proposal.**
> Since this was written: the correct PDF (F52), the archived sent copy
> (F53), chat → invoice (F57) and **entity scoping of invoices**
> (`invoices.entity_id`, migration 034) are built and in `docs/loop/` as
> contracts. Still open here: emailing the invoice, the customer-facing
> link, and payment links. The original text below is unchanged on purpose —
> it records what was true when the proposal was made.

# 002 — Invoice generation, the hosted half

**Status:** proposed, not scheduled. A and B are being built now
(`docs/loop/invoice-generation-ab-plan.md`); everything below is deliberately
*not* in that build.
**Found:** 2026-11-28, while assessing invoice generation.

What F52–F54 deliver: a correct PDF (real seller identity), an archived copy of
what was sent, and a screen to create/send/download. What they do not deliver is
**delivery to the customer**, and four things that only matter at scale.

---

## C — Email the invoice

`send_invoice` currently marks the invoice `sent` and archives the PDF it
issues (`api/src/services/invoice_service.py`) — it sends nothing. It no
longer numbers or posts: approval owns both (`approve_invoice` assigns
`INV-YYYY-NNNN` and posts the DR/CR), and `send` refuses with **422
`invoice_not_approved`** until that journal is posted. The mailer
exists (`api/src/scheduler/mailer.py`, SMTP **or** AgentMail via the Katra vault)
but:

- mail is only partly configured: the deployment's `start-api.sh` exports
  `AGENTMAIL_INBOX` (so `agentmail.configured()` has an inbox), but no
  `SMTP_*` is set and no invoice-email path calls the mailer;
- **attachments are deliberately degraded to inline text**
  (`api/src/scheduler/agentmail.py:15-19`: "an attachment that 400s"). A PDF
  invoice is exactly the attachment that must not degrade.

So C is two jobs: prove the AgentMail attachment shape (the broker's
`vault_http` already supports a body template), and add a send-with-email path
that records the outcome honestly — `sent` only when a transport accepted it,
otherwise the invoice stays `draft` with the failure on the row.

**Question a human must answer:** does `send_invoice` mean "issued and
archived" or "delivered"? Today it means the former: approval numbers and
posts, send archives and marks sent. Conflating them is how a book claims an
invoice went out when it did not.

## D — A hosted invoice the customer can open

A tokenised public route (`/i/<token>`) rendering the same HTML, with the
`viewed_at` field (`models/invoice.py:230-235`) finally meaning something. Cheap,
because the template already exists — and it **dodges C's attachment problem**
entirely: the email carries a link, not a file.

Needs: a per-invoice token (or signed JWT) with a lifetime, a route deliberately
outside the auth dependency, and a decision on what a customer may see after
payment. Also the first place this product would take untrusted input from a
stranger's browser — the rate limit and the token's scope are the whole security
model.

## E — Generate the invoice from the chat

The product's own premise, and a real gap in the path the UI uses: **the
orchestrator does not know invoices exist.** The `sales-invoice` skill builds a
*ledger transaction* (`api/src/constructors/entry_constructors.py`), and the
chat UI's `/api/v1/orchestrator/message` can do no more. The tool path is
further along: `POST /api/v1/chat/message` → `ToolExecutor` implements
`invoice.create`, `invoice.send` and `invoice.list`. But the human-facing chat
goes through the orchestrator, so for it the `invoices` module (lines,
numbering, VAT breakdown, PDF) is unreachable. Two parallel worlds that must
reconcile or diverge.

Options, in increasing ambition:
1. `sales-invoice` also creates an `Invoice` row (draft) and lets approval
   post it — one world, chat produces invoices.
2. Keep them separate and give chat an "invoice this" follow-up action on a
   posted sale.
3. Leave it: chat books the sale, invoices are made in the Invoices panel.

Whichever is chosen, the `sale on credit` entry must not be posted twice (once by
the constructor, once by invoice approval).

## Entity scoping of invoices (a prerequisite for multi-entity, not a feature)

`Invoice` has no `entity_id`, and `_resolve_invoice_entity`
(`invoice_service.py:211-230`) throws when more than one entity is active. That
is honest, but it means **invoicing is single-entity only** until an
`invoices.entity_id` exists with the same per-row resolution F18/F20 gave
transactions. The seller block F52 introduces inherits this limit.

## F — Taking the money

"Pay now" on the invoice — Stripe/GoCardless or open banking, reconciled back to
the ledger. A different product decision (merchant onboarding, fees, refunds,
chargebacks) and out of scope until D exists.

## Small wins already in the data

- `contacts.payment_terms` ("Net 30") could compute `due_date` instead of
  requiring it; F54 defaults the form from it, the API still requires the value.
- `contacts.email` is the delivery address C needs, already stored.
- `contacts.default_gl_account_id` and `currency` are carried but unused by the
  invoice line defaults.

## Sequence when this is scheduled

C and D are alternatives before they are both: **D first** (no mail
configuration, gives `viewed_at`, and C can then send a link). Entity scoping
before either, if the hosted version is multi-entity. E last, because it changes
what the chat means.
