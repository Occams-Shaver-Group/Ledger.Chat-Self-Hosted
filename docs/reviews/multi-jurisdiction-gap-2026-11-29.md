# Multi-jurisdiction / multi-currency — gap analysis (2026-11-29)

**Question asked:** "the multi-jurisdiction, multi-currency capability was
dropped somewhere along the way; it now shows only UK and GBP in company
setup. The system must be scoped for US, UK and EU small-business accounting
during Add Company — and all downstream dependencies: database, currency,
sales tax, accounting rules, cash vs accrual."

**Verdict: it was not dropped from a working state — it was never built.** The
UI shows only UK/GBP because the form only ever offered that. What *was*
removed is the v2 "company" switcher, and with it the only place a currency was
ever displayed (`3e28f2c`, F23). The `exchange_rate` concept exists **only in
`documents/Research/*.md`** — `git grep exchange_rate c7c0f5d` matches research
documents and no code, in any commit.

That distinction matters: this is a design-and-build job, not a revert.

## What exists today, layer by layer

| Layer | State | Evidence |
|---|---|---|
| Entity columns | `country` (free text, default "United Kingdom"), `currency` (3 chars, default GBP), `framework`, `legal_type`, `vat_registered`, `vat_scheme`, `fiscal_year_start` | `api/src/models/entity.py:44-176` |
| Framework | **`CHECK framework IN ('uk-gaap','ifrs')`** — `us-gaap` is rejected by the *database*, although the skills catalogue supports it | `entity.py:31,184-189` |
| Legal type | UK enum only: `sole_trader｜limited_company｜partnership｜micro_entity｜property_landlord｜other` | `entity.py:56-62` |
| Fiscal year | default `04-06` (UK tax year) | `entity.py:70-75` |
| Add Company form | **no country field, no currency field**; framework offers uk-gaap/ifrs only; VAT scheme is UK (`standard｜cash｜flat_rate`); opening balance labelled **£** | `chat-ui/index.html:1118-1185` |
| Setup template | chosen **client-side** as `'uk_' + legal_type + (vat ? '_vat' : '_no_vat')` | `chat-ui/index.html:3364-3378` |
| COA templates | **8 files, all UK**: `uk_sole_trader_{vat,no_vat}`, `uk_limited_company_*`, `uk_partnership_*`, `micro_entity_simplified`, `property_landlord_vat` | `api/src/coa_templates/` |
| Tax rates | `VatRate = Literal["20%","5%","0%","exempt"]` and a regex on invoice lines; the arithmetic map has the same four keys, unknown labels silently become **0%** | `validators/account.py:23`, `validators/invoice.py:37`, `services/vat_math.py:14` |
| Tax engine | UK VAT: 9-box return, schemes, MTD/HMRC | `services/mtd_service.py`, `services/vat_service.py` |
| Sales tax (US) | **absent** — no `sales_tax` anywhere in `api/src` | `grep -rn sales_tax api/src` → 0 |
| Accounting basis | **absent** — `vat_scheme='cash'` is VAT cash accounting, not income basis; nothing stores accrual-vs-cash | `grep -rn accrual_basis｜accounting_basis` → 0 |
| Currency on records | columns on entity, transaction, invoice, contact, bank_account | `models/*.py` |
| Currency in behaviour | **ignored**: Formance postings hardcode `currency="GBP"`; the UI formats every amount as `£` + `en-GB`; report emails render `£` | `constructors/entry_constructors.py:130`, `chat-ui/index.html:1668-1673`, `scheduler/render.py:16` |
| Invoice PDF | prints the currency *code* (`{{ invoice.currency }}`), but the seller block is UK-shaped (postcode, company number, VAT number) | `templates/invoice_template.html:231` |
| Chat prompt | "double-entry accounting system for **UK small businesses**" | `services/llm_router.py:40` |
| Skills catalogue | **supports all three frameworks** — `frameworks: [uk-gaap, ifrs, us-gaap]`, 24 ASC 606 references | `skills/catalog/registry.yaml`, `documents/` |
| Live data | one entity: `uk-gaap / United Kingdom / GBP / 04-06` | live probe of `entities` |

The asymmetry is the headline: **the knowledge layer is trilingual, the data
and the schema are monolingual.** The catalogue can explain US GAAP; nothing
can book a US company.

## Why the UI is the visible symptom, not the cause

Even if the form grew three fields tonight, three of them would fail or lie:

1. **`us-gaap` cannot be stored** — the CHECK constraint rejects it (a 500-class
   integrity error, not a friendly 422).
2. **A US/EU chart does not exist** — `template_name` is built as `uk_…` in the
   client, and a missing template is a 404 mid-setup; the entity row has
   already been committed by then, leaving a company with no books.
3. **Tax labels are a fixed four-value map** — an EU rate like `19%` is not
   accepted by the validator, and if it slipped through, `vat_math` would book
   0% VAT. US sales tax has no representation at all (no per-state lines, no
   distinction between recoverable VAT and non-recoverable sales tax).

So the honest scope is: **country/jurisdiction is a domain concept, not a form
field**. It decides legal types, chart of accounts, tax system, tax rates,
invoice identity fields, fiscal calendar, report presentation, and whether MTD
exists at all.

## Downstream map (what "jurisdiction" must drive)

```
jurisdiction (US | UK | EU-<country>)
├── legal_types          LLC / S-corp / C-corp / sole prop  |  Ltd / sole trader / partnership  |  GmbH / SARL / BV …
├── framework            us-gaap | uk-gaap / FRS 102 | ifrs
├── coa_template         us_llc_*, us_c_corp_* | uk_* | eu_de_*, eu_fr_* …
├── tax_system           sales_tax(state,local) | vat(inclusive, recoverable) | vat(EU, OSS/reverse charge)
├── tax_rates            a table per jurisdiction (basis points, not a 4-key map)
├── invoice identity     EIN + state | company number + VAT no. | VAT ID + register no.
├── fiscal_year          default 01-01 | 04-06 | per-country
├── accounting_basis     accrual | cash          ← reporting semantics, not VAT scheme
├── filing               none (US/EU) | MTD (UK)
└── presentation         currency symbol + locale, date format, report layout
```

## Proposed build (F63), in four phases

**Phase 0 — schema and domain (migration 036).**
`entities.jurisdiction` (ISO-3166 alpha-2 + `tax_system`), `accounting_basis`,
widen the framework CHECK to include `us-gaap`, per-jurisdiction legal-type
validation (application-level, not a CHECK that can never be relaxed), fiscal
year default by jurisdiction. Keep `currency` as is; add
`currency_minor_units` only if a zero-decimal currency (JPY) is in scope.

**Phase 1 — setup.**
Add Company asks: country → (legal type list follows) → framework (offered
from the catalogue) → currency (from a small validated list) → sales-tax/VAT
registration → accounting basis → fiscal year (defaulted). Template resolution
moves **server-side** (`/entities/{id}/setup` picks the template from
jurisdiction+legal_type+tax flag), so a missing template is a 422 *before*
the entity is committed, not a 404 after.

**Phase 2 — tax engine.**
Replace the four-key map with a rate table (`jurisdiction, code, label,
rate_bp, recoverable`). Keep integer arithmetic but in basis points. US: one
sales-tax rate per entity to begin with (state+local blended), no input
recovery, tax liability account; EU: standard/reduced rates per country, VAT
inclusive pricing, reverse charge flag. MTD routes become UK-only (404/409
elsewhere) rather than pretending.

**Phase 3 — presentation.**
Currency-aware money formatting in the UI *and* on the server (`render.py`,
PDF), single source of truth for symbol/locale. Formance postings take the
entity's currency instead of `GBP`.

**Phase 4 — reports and documents.**
Report variants per framework (the catalogue already carries the content),
invoice identity fields per jurisdiction, and the cash-basis P&L/BS where the
basis says cash.

**Deliberately out of Phase 1–4: FX.** "Multi-currency" can mean two very
different things — *each entity keeps its books in its own currency* (Phase 0–3,
cheap) or *one book holds transactions in several currencies with rates,
realised/unrealised FX and revaluation* (a separate, much larger feature with
its own GL accounts). The system currently stores a currency on every record
and converts nothing, which is the former.

## Decisions taken (owner, 2026-11-29)

| Question | Decision | Consequence for the build |
|---|---|---|
| Currency scope | **One currency per company** | No FX, no revaluation, no rate table. `entities.currency` becomes authoritative and every formatter/mirror follows it. Keeps Phase 3 small |
| US sales tax | **State and local from day one** | Phase 0 needs a *table*, not a column: `tax_jurisdictions` (country, state, locality, rate_bp) and `entity_tax_registrations` (which jurisdictions this company collects for, i.e. nexus). Phase 2 grows the most: per-state lines on lines/documents, a tax-collected-by-jurisdiction report, and a liability account per registration |
| EU breadth | **One generic EU chart** | One IFRS chart (`eu_generic`) with configurable VAT rates, no country-specific legal types. Phase 0 keeps `legal_type` a free string validated per jurisdiction; Phase 1 ships two EU legal forms (`gmbh`-style limited, sole trader) rather than twenty |
| Accounting basis | **Company setting** | Stored on the entity at setup; Phase 4 makes reports read it. Not a per-report toggle, so one book has one truth |

These four answers are the contract for F63. Anything not listed here (FX,
per-country EU charts, OSS/reverse charge) is explicitly **out of scope** until
asked for again.

## Revised phase plan against those decisions

**Phase 0 — schema (migration 036).**
`entities`: `jurisdiction` (country code), `tax_system`
(`sales_tax|vat|none`), `accounting_basis` (`accrual|cash`); widen the
framework CHECK to include `us-gaap`; per-jurisdiction validation of
`legal_type` in the validator rather than the database. New tables:
`tax_jurisdictions` (country, state, locality, label, rate_bp, recoverable) and
`entity_tax_registrations` (entity, jurisdiction, registration number, active).
`tax_rates` seeded for the states the owner trades into, UK VAT, and a generic
EU set.

**Phase 1 — setup.**
Country → legal types → framework (from the catalogue) → currency → tax
registration (US: pick states; UK: VAT number; EU: VAT ID) → accounting basis →
fiscal year defaulted per jurisdiction. Template resolution moves server-side;
a missing chart is a 422 before the entity is committed. New charts:
`us_llc_accrual`, `us_c_corp_accrual`, `eu_generic_ifrs`.

**Phase 2 — tax engine (the bulk).**
Rate lookup replaces `RATE_PERCENT` (integer basis points, not a four-key map).
US: a line carries a jurisdiction; sales tax is a liability, never recoverable;
a return is "tax collected by jurisdiction, for a period" plus a remittance
entry. UK: the existing 9-box VAT return, unchanged. EU: VAT inclusive,
reverse-charge flag, no MTD. MTD routes answer 409 outside the UK instead of
pretending.

**Phase 3 — presentation.** Currency symbol/locale from the entity in the UI,
`render.py` and the PDF; Formance postings take the entity's currency.

**Phase 4 — reports and documents.** Accrual/cash from the entity setting;
report presentation per framework (the catalogue already carries the content);
invoice identity fields per jurisdiction (EIN + state, company number + VAT
number, EU VAT ID).

## What this document is not

It is not a plan to "restore" something. The June research corpus specified
this capability; the code never had it. Building it starts at Phase 0, and the
first commit is a migration — not a `<select>`.
