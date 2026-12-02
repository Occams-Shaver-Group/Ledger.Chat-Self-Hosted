# Clean-Cut Migration + AI Audit Vault, certified by CAM

**Status:** design contract, not implemented.
**Date:** 2026-12-02
**Scope:** accounting data migration into ledger.chat, from Xero, QuickBooks (Online and
Desktop), MYOB and Sage. Covers the product importer, the AI Audit Vault, and the
Certified Agentic Migration (CAM) service pathway that produces the
**Ledger.Chat Migration Certificate**.

`MIGRATION-CAM` the filename follows the `docs/contracts/F*` convention. This is not an
`F` feature contract; it is the prerequisite design for one, and it supersedes any
earlier informal migration notes.

---

## 1. Decisions taken (2026-12-02)

Recorded because they bound the build and are expensive to reverse.

| # | Decision | Consequence |
|---|---|---|
| D1 | **Mode A only.** Cutoff balances + open sub-ledgers. Mode B (full historical replay) is not built and is not sold. | Historical history goes to the AI Audit Vault, never into live double-entry. |
| D2 | **Certificate per entity, umbrella seal per migration.** | One contract per legal entity, plus a signed manifest proving every entity sealed and their aggregates reconcile. |
| D3 | **Self-serve does not use CAM.** The £39 buyer gets the written method and uses the app's own importer and cutover check. | The app needs a *deterministic self-check*, not the contract engine. CAM is service-side only. |
| D4 | **The £250 service uses the method + CAM and issues the certificate.** | The certificate is the deliverable that justifies the fee, and it must be a different class of proof, not "we ran the same script for you". |
| D5 | **Accounting-specific model.** The engine stays generic; the contract vocabulary is accounting. | No EBA/loan vocabulary in the product. `npl` naming does not leak into ledger.chat. |
| D6 | **No Apideck, no Flatfile, no OneSchema.** | File-first import. A unified API is optional convenience at most, never an architecture. |
| D7 | **Tier B sub-ledgers are v1.** A cutover is one-shot: anything omitted cannot be added later without a second migration, after the source is cancelled. | v1 ships a `scheduled_postings` engine (three of the four collapse into it) plus a dimension on postings. See §4. |
| D8 | **No inventory engine in v1.** Stock is imported as a valuation snapshot; COGS is journaled manually. | Requires `inventory_unmanaged` on the entity with a P&L caveat, and a qualified continuity seal. See §4. |

The gap between D3 and D4 is the product ladder and must stay honest:

| Tier | Price | Uses CAM | Certificate | What is actually proven |
|---|---|---|---|---|
| Written method | £39 | no | no | A human followed a documented procedure |
| App cutover check | in product | no | no | The books balance and AR/AP/bank tie |
| Certified migration | £250 | yes | yes | A signed contract held, the source was frozen, every control reconciled three ways, and any auditor can re-derive the proof offline |
| White-glove | TBD | yes, run by us | yes | As above, executed and signed by us |

**The self-check must be deliberately weaker.** If the app's built-in check were as strong
as CAM, the £250 tier would be indefensible. The line is: the app asks *does it balance*;
CAM asks *was this the right book, at the right moment, transferred faithfully, and can you
prove it later*.

---

## 2. Why Mode A

Migrating five years of transaction-level history into a different double-entry engine
fails on tax-code semantics, multi-currency rounding and journal adjustments. Xero, QBO,
MYOB and Sage each round differently and each represent tax differently; every replay is a
new opportunity to break the books in a way the client discovers at year end.

Mode A moves four things into the live ledger — chart of accounts, contacts, opening trial
balance, open items — and puts everything else in a read-only archive. The archive is what
lets the client cancel the old subscription without losing the ability to answer "how much
did we spend on AWS in 2024".

Section 8 lists the eleven things that four-item list turns out to be missing. They are the
difference between a migration that survives month one and one that does not.

---

## 3. CAM ↔ accounting: the mapping, and three asymmetries

CAM was built for loan-book boarding in regulated environments. Its five loops and its
generator/verifier asymmetry carry over cleanly:

| CAM loop | Accounting equivalent |
|---|---|
| 1 Semantic discovery | Parse source exports into CMIF; profile headers and samples only |
| 2 Contract synthesis | The signed Migration Contract for this entity: cutover, controls, mapping, invariants |
| 3 CEGIS implementation | Import, repair against failing invariants until the verifier is clean |
| 4 Adversarial regression | Mutate the source bundle; prove the verifier still refuses a broken balance |
| 5 Evidence & certification | Evidence chain, Merkle root, Ledger.Chat Migration Certificate |

Three asymmetries must be handled or the certificate is worthless.

**A1 — A client is not a seller.** In a loan-book sale the seller declares control totals
and has an incentive to declare truthfully. A client just exports whatever the report says.
Fix: never certify against a client-provided trial balance alone.

- `declared_controls` — from the client's own reports (TB, AR/AP aging, VAT position, bank statement)
- `derived_controls` — computed from the source **general ledger / transaction export**
- `target_controls` — read back from the ledger.chat reporting engine after commit

Three-way. During certification: derived must equal declared, and target must equal declared.
If the client can only produce a TB, the certificate is issued in a **single-source** grade
and says so on its face.

**A2 — The source keeps moving.** A cutover date is only clean if the client stops posting.
`max_cutoff` catches forward-dated rows, but it cannot catch a row the client enters *after*
the extraction was taken.

Fix: **freeze proof.** Extract twice — before and after switch-off — and require the two
bundles to be byte-identical (same hash). This is CAM's determinism invariant applied across
time. A migration without a freeze proof is a migration against a stale snapshot, and the
first reconciliation that disagrees will be undiagnosable.

**A3 — The books keep moving.** The loan book is read-only after boarding; an accounting
ledger is not. A certificate is true *as at cutover* and decays the moment a posting lands.

Fix: the certificate states its own validity period, and is superseded by a **continuity
seal** at the first period end:

```
opening balances + period movements == closing balances
closing AR/AP sub-ledgers   == control accounts
closing bank book balance   + uncleared == statement
conversion clearing account == 0.00
```

Without the seal the certificate proves a moment nobody cares about.

Determinism in accounting means **`tolerance: 0.00`**. There is no cent of slack.

---

## 4. CMIF — the canonical migration intermediate format

One canonical model, so the importer, the verifier and the vault are written once against
four sources rather than four times against one.

### Tier A — mandatory for any Mode A migration

| Entity | Key | Notes |
|---|---|---|
| `coa_accounts` | `account_code` | type, normal balance, control flags, tax system |
| `tax_codes` | `(jurisdiction, code)` | rate, basis (inclusive/exclusive), direction, `exempt` allowed as a label |
| `contacts` | `external_id` | roles (customer/supplier), currency, VAT number, normalised name for dedupe warnings |
| `opening_tb_lines` | `account_code` | debit or credit, per currency, base amount |
| `open_ar_items` | `external_id` | invoices, credit notes, prepayments, overpayments — see §8 |
| `open_ap_items` | `external_id` | bills, supplier credits, supplier overpayments |
| `uncleared_bank` | `external_id` | items in transit at cutover, per bank account |

### Tier B — mandatory in v1

**Decision D7 (2026-12-02): Tier B is v1, not an extension.** A cutover is a one-shot event:
anything omitted cannot be added later without a second migration and a reopening, by which
time the client has cancelled the source system and the schedule no longer exists anywhere.
"All one hit" settles it.

This is a bigger commitment than it looks, because **migrating a sub-ledger requires the
target to have one.** The app today has no fixed-asset register, no depreciation run, no
prepayment release, no loan schedule and no inventory model — `depreciation()` and
`prepayment()` in `constructors/entry_constructors.py` post a *single* journal from supplied
arguments and generate nothing. Importing a register into a table the product cannot act on
moves the data and loses the behaviour anyway.

The cheap, faithful answer is that **three of the four are the same object**: a depreciation
schedule, a prepayment release schedule and a loan amortisation are each a dated series of
balanced journal legs. One generic `scheduled_postings` model serves all three, and the
period-close posts from it:

| Entity | v1 mechanism | Product work |
|---|---|---|
| `fixed_assets` | register rows **plus** their generated `scheduled_postings` | one model, one period-close hook |
| `prepayment_schedules` | same model | none extra |
| `loan_schedules` | same model | none extra |
| `stock_valuation` | imported snapshot only; **no inventory engine (D8)** — COGS is journaled manually, so gross margin is not trustworthy unless the client posts it | `inventory_unmanaged` flag + P&L caveat + qualified seal |
| `dimensions` | nullable dimension on postings + a mapping table | one column, filter, mapping UI |

Two consequences worth stating before anyone estimates it:

1. **Importing the schedule rather than regenerating it is more faithful, not lazier.** The
   source computed those legs with its own rounding; re-deriving them in ledger.chat
   guarantees a cent of drift against the source at the first period end. The imported plan
   is therefore authoritative, reviewable, and curtailable — but the certificate must say
   *carried from the source, not regenerated*.
2. **Stock is the one that does not collapse into the pattern — and it is decided: no
   inventory engine in v1 (D8).** A valuation is not a schedule. The app imports the opening
   quantity and unit cost and nothing else; COGS on a future sale is journaled by hand.

   The consequence is larger than a drifting stock account, and it must not be footnoted
   away. **If revenue posts and COGS does not, gross margin reads as ~100%.** The stock
   control account wandering is an accounting problem; a founder reading a fabricated margin
   every month is a product problem. A one-line disclosure on a certificate read once at
   cutover does not fix that. So option 2 requires three mechanisms, not one:

   - the health check **asks the question** and the answer is a contract field, not a note
   - the entity carries **`inventory_unmanaged = true`**, set at cutover and cleared only by
     real inventory support — and while set, the P&L and gross-margin report carry a visible
     caveat that COGS is not being calculated
   - the **continuity seal is qualified** for this entity: the stock control reconciliation
     is reported as `unverified` rather than passed, because it can only pass if the client
     journaled COGS, which we cannot assume

   Drop-shippers and digital-goods sellers never hit this. A stock-holding retailer always
   does — and if accurate margin is the point of their business, the honest answer is that
   v1 is not a fit rather than a migration with a caveat buried in it.

Tier B rows are balances *plus their future behaviour*. Importing only the balance is what
makes a migration look correct at cutover and break in month two.

### Tier C — explicitly out of scope, and disclosed

Purchase orders, sales orders and other commitments are not ledger items. If the client
runs on POs, say so in the migration report rather than silently dropping them.

---

## 5. The contract

The contract is the artefact an LLM proposes and a human signs. Everything downstream is
deterministic: the compiler turns it into streaming validators, Merkle commitments and a
hash-chained evidence log. No `eval`, no reachable interpreter surface.

See `docs/contracts/cmif-example-contract.yaml` for a worked example. Shape:

```yaml
contract:      # id, version, jurisdiction, canonical model, cutover, currency, tolerance 0.00
anchor:        # source system, primary source, freeze proof (two extracts, one hash)
declared_controls:   # from the client's reports
derived_controls:    # computed from the GL export
templates:     # field dictionary — this IS the schema map
invariants:    # row_level, referential, uniqueness, portfolio, clearing, metamorphic
signatories:   # client accountant + ledger.chat
```

The `templates` block is the whole "schema mapper". An LLM reads the first 5–10 header and
sample rows of each export — metadata, never bulk data — and proposes a mapping into CMIF.
A human signs it. From then on the compiler enforces it deterministically, per row. The
mapping is *declared once and proven per row*, not inferred per row at import time.

**Honest state of the tooling.** CAM's deterministic half exists and works (contract →
compiler → streaming verifier → Merkle + hash-chained evidence → certificate; 12/12 seeded
defects caught). The **LLM contract-synthesis loop and the CEGIS repair loop are not built**.
v1 therefore synthesises the contract with an agent plus a human, which is what CAM requires
by design anyway. Do not plan on a turnkey auto-mapper.

---

## 6. The invariant set

Severity: `critical` blocks the certificate and quarantines the row; `major` quarantines and
requires a remediation decision; `warning` is disclosed in the exception report.

| Class | Invariant | Severity |
|---|---|---|
| Row | debits equal credits in the opening TB, per currency | critical |
| Row | `amount_due = gross − paid − credited` on every open item | critical |
| Row | `tax_amount` consistent with `tax_code` basis (inclusive vs exclusive) | critical |
| Row | `base_amount = round(amount_due × fx_rate, 2)` where currency differs | critical |
| Row | `invoice_date <= cutover`; `due_date >= invoice_date` (`order_after`) | critical |
| Row | open item has `amount_due > 0`; closed item has `amount_due = 0` | critical |
| Row | a contact referenced as a customer actually carries the customer role | major |
| Referential | every open item resolves to a contact | critical |
| Referential | every TB line resolves to a COA account | critical |
| Referential | every open item's counter-leg is the Conversion Clearing account | critical |
| Uniqueness | `(source_system, external_id)` unique across all templates | critical |
| Uniqueness | COA code unique; normalised contact name+email duplicate | warning |
| Portfolio | derived TB equals declared TB per account, to the penny | critical |
| Portfolio | `Σ open AR + Σ customer credits = AR control` | critical |
| Portfolio | `Σ open AP + Σ supplier credits = AP control` | critical |
| Portfolio | `book bank + Σ uncleared = bank statement balance` | critical |
| Portfolio | `Σ output VAT − Σ input VAT = declared VAT position` | critical |
| Clearing | Conversion Clearing is `0.00` after commit, or the residual is classified and signed | critical |
| Schedule | every `scheduled_postings` row is balanced, and each row's date is after the cutover date | critical |
| Schedule | the schedule is complete: no gap between cutover and the final row, and the final row reaches end of life / maturity | critical |
| Schedule | the opening balance and the schedule agree: `opening NBV / remaining pre-payment / outstanding principal + Σ remaining legs = the carrying amount imported` | critical |
| Schedule | the schedule is tied to its parent register row; an orphan leg fails | critical |
| Metamorphic | partition additivity: per-currency subtotals sum to this entity's total | critical |
| Metamorphic | determinism: the same bundle reproduces the same Merkle root | critical |
| Metamorphic | **reversibility: the TB read from the target engine equals the declared TB** | critical |

The reversibility invariant fixes a flaw in the obvious design. A "math gate" that compares
the source TB to a target TB built from the import payload proves only that the file
round-trips. **The gate must call the application's own trial-balance report over the
application's own posted journal lines.** Otherwise the certificate certifies the invoice,
not the ledger.

---

## 7. Certificate and umbrella seal

### Per-entity certificate

One page, signed by the client's accountant and by ledger.chat:

- contract id and hash; entity, jurisdiction, currency; cutover date
- source system, export batch hash, **freeze proof** (two extracts, identical)
- counts imported per template
- every control: declared / derived / target-read, exact figures, pass or fail
- invariants: run, passed, quarantined (with worklist reference), waived (with sign-off)
- conversion clearing residual: `0.00`, or a classified residual with a reason
- **future postings**: which sub-ledger schedules were carried in (counts per kind), and that
  they are the **source's** schedule, not regenerated by ledger.chat
- **stock limitation**, only where it applies: opening valuation imported, COGS journaled
  manually, and the continuity seal's stock control check reported `unverified` not `passed`
- **qualifications** in machine-readable form (`qualifications: [unmanaged_inventory]`) so the
  app can render the caveat without a human re-reading the certificate
- determinism: re-running the import reproduces root `sha256:…`
- evidence chain root and the re-verification command
- validity statement: true as at cutover; superseded by the continuity seal at `<date>`
- **negative scope**: it does not certify that the source books were correct. It certifies
  faithful transfer and reconciliation to the declared controls.

### Umbrella seal

A 5-company hosted client is one engagement and five certificates. The seal is a **scope and
integrity wrapper over the batch**, not an accounting statement and not a consolidation.

- a manifest of what the engagement included: each entity's contract id, name, jurisdiction,
  currency and cutover date, and each certificate's hash
- **completeness**: every entity declared in scope has exactly one certificate, and no
  certificate exists for an entity that is not in scope
- **integrity**: one hash over the manifest; altering any listed certificate breaks it
- informational roll-up only — entities certified, entities outstanding, rows imported per
  template. **No cross-entity balance totals.**
- one signature covering the batch

**Explicitly out of scope: consolidation.** No chart-of-accounts harmonisation across
entities, no group trial balance, no intercompany elimination. Consolidation is its own
discipline with its own standards, and a migration tool asserting a consolidated position
would be making a claim it cannot support. There is also a mechanical reason: entities can
report in different currencies, so a cross-entity balance sum is dimensionally meaningless
before anyone has chosen a translation policy.

The seal answers one question: *what was in this migration, and can each part be proven?*
It does not answer *what is the group's financial position*, and it must say so.


### Portability

The certificate bundle is **self-contained and offline-verifiable**: contract, source
hashes, CMIF hashes, evidence chain and a stdlib-only `verify.py`. Anyone can re-verify it
in 2031 without our software, our servers or our permission. That is what makes it a
certificate rather than an attestation, and it is why the verifier is vendored into the
bundle rather than called as a service.

---

## 8. What the "four things only" list misses

The four commonly cited gaps are real. Five more are specific to accounting, and two are
corrections to the obvious method.

| # | Missing | Consequence if ignored |
|---|---|---|
| 1 | AR/AP double-count → Conversion Clearing account | receivables and payables double |
| 2 | Unapplied credits, prepayments, supplier overpayments | AR/AP variance in month one |
| 3 | Uncleared bank items at cutover | duplicate expenses on the first feed import |
| 4 | Cash-basis tax carryover — `tax_code` + `tax_amount` on every open item | the next return is wrong |
| 5 | **Ongoing-behaviour sub-ledgers** — fixed assets, prepayment/deferred income schedules, loan schedules, stock valuation | balances import fine, then month two breaks. **v1 (D7)**: carried as `scheduled_postings`; stock is the exception, see §4 |
| 6 | **FX on open items** — original transaction rate, not the cutover rate | realised FX on settlement is wrong |
| 7 | **Dimensions** — tracking categories, classes, locations, jobs, departments | cost-centre clients lose them silently; the target has no such concept |
| 8 | **Clearing residual must be explained, not tolerated** | an unallocated item hides as "close enough" |
| 9 | **Atomic commit** — a staged load order is for staging; the cutover posts as one batch | intermediate states are unbalanced and mid-import reconciliation is meaningless |
| 10 | **The gate must recompute from the target engine** | you certify the import file, not the ledger |
| 11 | **Freeze proof** — two identical extractions around switch-off | you migrate a moving target and cannot diagnose it |

### The clearing pattern, stated correctly

The opening TB already contains AR and AP balances. Posting it *and* importing open items
double-counts. The fix:

1. Post the opening TB with AR and AP legs routed to a **Conversion Clearing** account.
2. Post every open item with the same Clearing account as its counter-leg — never revenue
   or expense.
3. After commit, `SUM(open AR) == source TB AR` implies Clearing nets to exactly `0.00`.
4. If it does not net to zero, there is an unallocated item or a source error. Classify it
   and sign it. Do not round it away.

Steps 1–3 must be one atomic posting batch. A staged import leaves the books visibly wrong
between stages, and any reconciliation performed mid-stage is noise.

---

## 9. AI Audit Vault

Two read-only layers. Numbers never come from a language model.

| Layer | Contents | Storage | Serves |
|---|---|---|---|
| Structured archive | source general ledger, TBs, aging reports, per account and period | immutable read-only tables (DuckDB/SQLite), tagged `source_system` + `archive_batch_id` | arithmetic: `SELECT SUM(...)` with row provenance |
| Document vault | invoices, bills, returns, statements, source PDFs | object storage, SHA-256 addressed, full-text indexed | lookup and citation, never aggregation |

Two rules:

1. **The model selects a query; it never writes SQL.** Ship a fixed parameterised set
   (spend by account/period/vendor, revenue by month, top counterparts, invoice by number).
   The LLM picks one and fills arguments. Free-form LLM→SQL reintroduces exactly the
   arithmetic risk this design exists to remove, one layer lower.
2. **The vault stores the bundle the certificate was built from**, content-addressed. That is
   what lets an auditor re-derive the certificate years later against the same source.

---

## 10. Where the code lives

| Component | Location | Reason |
|---|---|---|
| CMIF staging, file importer, atomic commit, `migration_mode`, Conversion Clearing, cutover self-check | **ledger.chat app** (`api/src/migration/`) | Product. Self-hosted and offline; must not phone home |
| AI Audit Vault (both layers) | **ledger.chat app** | Core product feature |
| Migration record: stores the bundle, renders the certificate, verifies via the bundled `verify.py` | **ledger.chat app** | The client must be able to see and check what they bought |
| Contract synthesis, deterministic verifier, source adapters, CEGIS repair, adversarial mutation, evidence chain, certificate issuance, umbrella seal | **CAM repository** (internal workstation) | Service-side IP; not shipped in the product |

The certificate bundle carries its own verifier, so the app does not need the CAM codebase
to check one — it runs the verifier that travels inside the bundle. This keeps the
self-serve path free of CAM while still letting a paying client verify their certificate
forever.

---

## 11. Build sequence

Two streams, independent of the tenancy work in `TENANCY-ISOLATION`, so they can run in
parallel. Estimates are build-days, not calendar days.

### App stream (the product)

| # | Build | Gate |
|---|---|---|
| A1 | CMIF staging tables + migrations; importer entry point; `migration_mode` control-account bypass | A CMIF bundle lands in staging with no writes to the live ledger |
| A2 | Atomic commit: opening TB + open items + clearing posted as one batch | Reversibility invariant passes against the app's own TB report |
| A2b | `scheduled_postings` engine: model, migration, period-close posting run, curtail/amend, register link | A depreciation, a prepayment release and a loan repayment all post from imported schedules with no manual journal |
| A2c | Dimension on postings + mapping from source tracking/class/job/department | A client with cost centres sees them on the imported history and on new postings |
| A2d | `inventory_unmanaged` on the entity; caveat surfaced on the P&L and gross-margin report while set | A migrated stock client cannot read a ~100% margin without also reading that COGS is not calculated |
| A3 | Cutover self-check (self-serve grade): balances, AR/AP tie, clearing nets to zero, counts | A deliberately broken bundle is refused with a plain-English reason |
| A4 | AI Audit Vault: structured archive + document vault + the fixed query set | "AWS spend in 2024" answers from `SELECT SUM`, citing transaction ids, with zero model arithmetic |
| A5 | Migration record + certificate viewer + run bundled `verify.py` | A certificate issued by CAM re-verifies inside the app, offline |
| A6 | Shadow mode + continuity seal report | One real month, two systems, TB agrees by account at period end |

### CAM stream (the £250 service)

| # | Build | Gate |
|---|---|---|
| C0 | Accounting contract schema + contract linter; CMIF example | A contract is rejected for a missing control, a missing freeze proof, or a non-zero tolerance |
| C1 | Port the engine: AST-whitelisted evaluator, streaming verifier, quarantine records, Merkle + hash-chained evidence | The existing EBA demo still passes 12/12 unmodified — the port is faithful |
| C2 | Accounting invariant set implemented against the contract | Each of the 11 gaps in §8 has a rule that fails when the defect is injected |
| C3 | Source adapters → CMIF for Xero, QBO, MYOB, Sage BCA; header-sample mapper; deterministic row parser | Each source converts a real export into a valid CMIF bundle |
| C4 | Adversarial suite: mutate a clean bundle per defect class | Every mutation is caught; no false positives on the clean bundle |
| C5 | Certificate + umbrella seal + offline `verify.py` + packaging | A certificate verifies on a machine with no network and no ledger.chat install |
| C6 | Run one real client migration end to end | Certificate signed, seal issued, client live on ledger.chat |

A3 must ship before C6 is sellable, and C6 cannot be replaced by synthetic data — the weird
edge cases are the product.

---

## 12. Non-goals

- **Mode B — full historical replay.** Not built, not sold. Revisit only if a specific
  engagement pays for it.
- **Apideck / unified accounting API.** File-first covers all four sources, including Sage 50
  and desktop MYOB where no usable API exists. If a client genuinely cannot export, that is a
  concierge exception, not an architecture.
- **Flatfile / OneSchema.** Enterprise, sales-gated, and they move client financial
  spreadsheets through a third-party cloud, which contradicts the privacy position.
- **Managed OAuth connectors to the Big 4.** Out of scope here; see the revenue-stack
  workstream.
- **Not a claim of source correctness.** No version of the certificate says the client's old
  books were right.

---

## 13. Risks

| Risk | Mitigation |
|---|---|
| A client cannot or will not produce a GL export, only a TB | Single-source certificate grade, declared on its face; price is unchanged but the claim is narrower |
| The client keeps posting after "switch-off" | Freeze proof fails, migration is re-run; this is a gate, not a warning |
| Tier B sub-ledgers absent from the source export | Pre-migration health check enumerates what the source can produce and marks the gap in the report and the certificate |
| Stock-holding client with no inventory engine (D8) | The health check asks; the contract records it; the entity carries `inventory_unmanaged` so the P&L caveat is permanent, not a certificate footnote; the continuity seal reports stock control `unverified`. Where accurate margin is the point of the business, v1 is not a fit and we say so |
| A stock client reads a ~100% gross margin and believes it | `inventory_unmanaged` renders the caveat on the report itself, every time, not once at cutover |
| The carried schedule drifts from what the source would have posted | The schedule is imported, not regenerated, so it cannot drift by construction; the certificate says so. Regeneration is only ever an explicit, signed amendment |
| CAM synthesis loop unbuilt | v1 contract is agent-synthesised and human-signed, which CAM requires anyway |
| Certificate overclaimed | Negative scope printed on every certificate; the union of "transferred", "reconciled" and "correct" is never implied |
| Reserved: two source exports that disagree at the cent | This is the A1 case and the whole reason for three-way reconciliation |

---

## 14. Provenance

- `Accounting Data Migration Guide - Gemini Research.pdf` (8 pp, 2026-12-02) — Mode A/B, the
  Big 4 extraction workflows, canonical mapping, tech-gap audit, and the three architectural
  collisions (unified APIs, embeddable importers, RAG over GL data). §§2, 4, 8, 9 above
  derive from it; §8 items 5–11 and §6's reversibility invariant are this document's additions.
- `jwpellew/certified-agentic-migration` @ `75da653` (v0.3, 2026-07-10) — five-loop
  architecture, contract schema, invariant typing, auto-check tiers, evidence and
  certification model. The `kolegadev` fork is 13 commits behind and lacks the v0.1.1
  auto-check extension and the reference library.
- `Occams-Shaver-Group/Ledger.Chat-Self-Hosted` @ `afd1222` — the importer and report engine
  this contract must satisfy.

Two open issues on the CAM repository have not been reviewed; check them before C1 in case
one is a known verifier gap.
