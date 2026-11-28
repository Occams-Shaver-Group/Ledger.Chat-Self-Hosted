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

`send_invoice` currently flips status, numbers the invoice and posts to the GL
(`api/src/services/invoice_service.py:362-400`) — it sends nothing. The mailer
exists (`api/src/scheduler/mailer.py`, SMTP **or** AgentMail via the Katra vault)
but:

- the live deployment has neither `SMTP_*` nor `AGENTMAIL_INBOX`, so mail is
  unconfigured (`agentmail.configured()` requires an inbox);
- **attachments are deliberately degraded to inline text**
  (`api/src/scheduler/agentmail.py:15-19`: "an attachment that 400s"). A PDF
  invoice is exactly the attachment that must not degrade.

So C is two jobs: prove the AgentMail attachment shape (the broker's
`vault_http` already supports a body template), and add a send-with-email path
that records the outcome honestly — `sent` only when a transport accepted it,
otherwise the invoice stays `draft` with the failure on the row.

**Question a human must answer:** does `send_invoice` mean "numbered and posted"
or "delivered"? Today it means the former. Conflating them is how a book claims
an invoice went out when it did not.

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

The product's own premise, and the biggest gap: **the chat does not know invoices
exist.** The `sales-invoice` skill builds a *ledger transaction*
(`api/src/constructors/entry_constructors.py`), while the `invoices` module (with
lines, numbering, VAT breakdown, PDF) is never touched by chat. Two parallel
worlds that must reconcile or diverge.

Options, in increasing ambition:
1. `sales-invoice` also creates an `Invoice` row (draft) and lets `send_invoice`
   post it — one world, chat produces invoices.
2. Keep them separate and give chat an "invoice this" follow-up action on a
   posted sale.
3. Leave it: chat books the sale, invoices are made in the Invoices panel.

Whichever is chosen, the `sale on credit` entry must not be posted twice (once by
the constructor, once by `send_invoice`).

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
