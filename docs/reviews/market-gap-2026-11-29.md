# Market "must-have" gap analysis — against the deployed F63 code

Source: an external (Gemini) requirements analysis of UK→US/EU expansion, checked
line by line against the code **as deployed on 2026-11-29** (schema 038, BUILD
`5ed939d`), not against the docs. Status: ✅ have · 🟡 partial · ❌ missing.

## Table stakes

| Requirement | Status | Evidence |
|---|---|---|
| EU e-invoicing (Peppol / UBL / Factur-X) | ❌ | No structured e-invoice output; the invoice is our PDF only |
| GDPR / EU data sovereignty | ✅ structurally | Self-hosted: the customer holds the data. A centralised hosted tier would still need EU hosting + DPA — ops, not code |
| Multi-lingual UI | ❌ | English only |
| Local VAT treatments | 🟡 | Any rate in basis points; recoverable input VAT on 2220; no country return forms (one generic VAT summary) |
| US payments rails & bank feeds | ❌ | Open Banking service is an explicit **stub** ("MVP implements stub/test mode with realistic mock data"); no Stripe/GoCardless |
| Multi-jurisdiction sales tax | ✅ | Per-state registrations, blended state+local in bp, per-line state, collected-by-state return + remittance draft. *Limit:* one rate per state, no locality rows |
| AI document capture | 🟡 | Text extraction in the backend with review-before-post; **the UI's upload path passes images through DeepSeek's vision model** (owner, 2026-11-29) — the gap is the backend's own extraction, not the product's capture |
| Clean exports | ✅ | Reports as JSON/CSV/HTML/PDF; invoices as PDF |

## Paid-tier blockers

| Requirement | Status | Evidence |
|---|---|---|
| Live bank feeds | 🟡 | Abstraction + connect/sync/disconnect routes; **no live aggregator** |
| Invoice delivery + Pay Now | ❌ | Send marks Sent and archives the PDF; no email, portal or payment link. Report emails prove the transport exists |
| Vision/OCR receipts | 🟡 | Vision model in the UI path (owner); backend extraction is text-only |
| Cash vs accrual basis | 🟡 | Basis stored and **read**: cash companies get 409 for P&L/BS/aging. Recognition not built |
| Transaction-level multi-currency | ❌ by design | One currency per company, enforced (foreign request = 422). No FX rates, revaluation or gain/loss |

## Jurisdiction compliance

| Region | Requirement | Status |
|---|---|---|
| UK | MTD VAT filing | 🟡 scaffolding; nothing ever filed, no HMRC recognition |
| UK | MTD ITSA | ❌ |
| US | Cash-basis statements | 🟡 stored + refused, not computed |
| US | 1099-NEC / W-9 | ❌ |
| US | US bank CSV/feeds | 🟡 generic CSV + OFX importers (not UK-specific — the external analysis is wrong here); feeds are the gap |
| EU | Structured e-invoicing | ❌ |
| EU | Reverse charge + VIES | 🟡 flag works and prints; no VIES validation, no reverse-charge reporting |

## Corrections to the external analysis

1. "Cash vs accrual marked ⛔" — F63 made it a company setting that reports
   **read** (refusing rather than restating). It is 🟡, not ⛔.
2. "Current CSV parsers are UK-bank specific" — false; the importers are generic
   CSV and OFX with column mapping.
3. "Your upcoming US/EU commit" — F63 is deployed, not upcoming.
4. "Viewed_at already exists" — correct; the invoice status set includes `viewed`.

## Owner decisions (2026-11-29) — what is built where

| # | Capability | Free self-hosted | Paid hosted |
|---|---|---|---|
| 1 | Invoice email + Pay Now links | ✗ | **required** |
| 2 | Live bank feeds | ✗ (statements uploadable; vision model extracts) | **required** |
| 3 | Cash vs accrual recognition | **build** | **build** |
| 4 | Transaction-level FX | **build** (complex, accepted) | **build** |
| 5 | EU e-invoicing | **build** | **build** |
| 6 | VIES, MTD ITSA, 1099-NEC, i18n (vision capture already exists) | ✗ | **required** |
| 7 | EU hosting / residency | n/a (self-hosted) | **required** |

The hosted-only items are deliberately **not** built now: the codebase will be
forked and extended for hosted capabilities. The self-hosted queue is 3, 5, 4 —
see [`docs/loop/f64/PLAN.md`](../loop/f64/PLAN.md).

## What we already have that the analysis does not credit

Immutable, credit-note-only ledger with archived issued PDFs (GoBD-aligned); a
basis-point tax engine with a per-state return and a draft remittance; cash-basis
refusal instead of a fabricated number; framework-labelled reports with identical
numbers; entity-scoped everything plus the posting gate; and an AI-native MCP
surface no incumbent has.
