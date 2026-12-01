# Compliance: scope, claims and boundaries

What this software does and does not do in regulatory terms — for a buyer or promoter who must not overstate it, and for the self-host
operator who is the party actually accountable to a tax authority or a data-protection authority. Every claim is tied to the file that
implements it. Where this document and the code disagree, **the code is right**; where the code is silent, nothing is being done.

## 1. Scope and status

- **What is described.** A self-hosted deployment of this source (`docker-compose.yml`): API, chat UI, PostgreSQL, Redis, MinIO, plus optional Formance and Katra stacks. Every published port binds
  `127.0.0.1` (`docker-compose.yml:26,43,62,101,120,173,298`); TLS, hostnames and exposure are the operator's reverse proxy, not the product's.
- **The operator is the data controller and the filer.** The software prepares figures and, for UK VAT, can transmit them; the legal act of filing, remitting and retaining records is the
  operator's. Nothing here makes the vendor a tax agent or processor.
- **The vendor supplies software, not tax advice.** Rates, schemes, legal types and labels are defaults and conventions, not a determination for any company
  (`api/src/services/tax_jurisdiction_seed.py:1-18`).
- **Functional, not certified.** No accreditation, notified-body assessment, HMRC software recognition, Peppol access-point status, accountant's opinion or test report backs any part of this
  system. It computes; it does not certify.

## 2. Jurisdictions supported

Six countries, not "the EU" and not "UK and EU": six profiles in `api/src/services/jurisdiction_profiles.py:59-123`, each fixing legal types,
framework, currency, fiscal-year default and registration shape.

| Country | Region | Tax system (framework) | Currency | Registration captured | Chart |
|---|---|---|---|---|---|
| GB | UK | VAT (uk-gaap, ifrs) | GBP | `vat_number` | 8 UK templates by legal type and VAT registration |
| US | US | sales tax (us-gaap) | USD | `states`, one row per state | `us_llc_accrual`, `us_c_corp_accrual` |
| DE | EU | VAT (ifrs) | EUR | `vat_id` | `eu_generic_ifrs` |
| FR | EU | VAT (ifrs) | EUR | `vat_id` | `eu_generic_ifrs` |
| IE | EU | VAT (ifrs) | EUR | `vat_id` | `eu_generic_ifrs` |
| NL | EU | VAT (ifrs) | EUR | `vat_id` | `eu_generic_ifrs` |

Charts resolve server-side from country, legal type and registration (`jurisdiction_profiles.py:193-238`; 11 templates in `api/src/coa_templates/`); one generic EU chart, not per
country. Legal types are per region — GB `limited_company|sole_trader|partnership|micro_entity|property_landlord|other`, US `llc|s_corp|c_corp|sole_prop`, EU `eu_limited|eu_sole_trader`
(`jurisdiction_profiles.py:17-20`) — and invoice registration labels are regional too: "Company No" / "VAT" (UK), "EIN" / "Sales tax permit" (US), "Registration No" / "VAT ID" (EU)
(`api/src/services/report_presentation.py:90-95`).

**Rates are seeded defaults: 14 rows, never overwritten, never fed.** GB 20/5/0/exempt; US OH/CA/NY/TX/FL/WA as one blended state+local
figure each; DE 19, FR 20, IE 23, NL 21 (`tax_jurisdiction_seed.py:51-77`). The seed runs at API startup, is idempotent and never updates an
existing row, so an edited rate stays edited (`tax_jurisdiction_seed.py`, `seed_tax_jurisdictions`; call site in `api/src/index.py`). There is no rate feed: a change in law is not reflected until the operator
edits the row. For a VAT entity the line rate is whatever label the caller types (`api/src/services/invoice_service.py:734-760`); for a US
entity the line must name a registered state and may not contradict that row's rate (`invoice_service.py:615-712`). Behind the table there
is no taxability engine, place-of-supply logic or economic-nexus threshold.

## 3. United Kingdom

**The 9-box return is derived from the ledger.** `VatService._calculate_from_ledger` sums control-account movements
(`api/src/services/vat_service.py:379-449`): box 1 = net credit on `2210` (Output VAT), box 4 = net debit on `2220` (Input VAT), box 6 = net credit on
Revenue, box 7 = net debit on Expense. Boxes 2, 8 and 9 are returned as **zero unconditionally** — intra-EU acquisitions and dispatches are not
modelled, so a GB entity trading goods with the EU cannot express those boxes.

**Two scope defects to know before filing.** (i) `vat_periods` and `vat_returns` have no `entity_id` (`api/src/models/vat.py:30-115`) and
the query filters only status and dates (`vat_service.py:267-289`), so the 9-box return is **global across all entities in the database**,
not a company's return. (ii) The calculation matches account *code* `2210` only, and the US charts use `2210` for **Customer Deposits**
(`api/src/coa_templates/us_llc_accrual.json:23`, `us_c_corp_accrual.json:23`), so a US deposit posting is counted as UK output VAT.

**Schemes are stored per VAT period, not per entity.** `VatPeriod.scheme` is `standard|cash|flat_rate` (`models/vat.py:54-58`);
`Entity.vat_scheme` exists (`models/entity.py:90`) but no calculation reads it.

- **standard** — accrual, by `effective_date` (invoice date).
- **flat_rate** — box 1 = caller-supplied percentage × (box 6 + box 1), box 4 forced to zero (`vat_service.py:451-490`). No FRS eligibility test, limited-cost-asset rule or capital-goods
  adjustment.
- **cash — NOT HMRC Cash Accounting.** The query selects by `Transaction.recorded_at` (`vat_service.py:253-257`), the posting time (`models/transaction.py:135-139`), not the date payment was
  received or made: an invoice to a late-paying customer enters the return when it is posted. It is a recorded-date approximation — **do not present it as the Cash Accounting Scheme and do not
  rely on it for a cash-basis VAT return.**

**MTD VAT submission is real code.** `MtdService.submit_vat_return` obtains an OAuth token, POSTs the nine boxes to
`/organisations/vat/{vrn}/returns`, retries and stores the receipt (`api/src/services/mtd_service.py:370-457`). Constraints:

- Base URL defaults to HMRC's **test** API (`mtd_service.py:38-42`); the UK-only gate checks the **active entity** and answers 409 before any HMRC call (`api/src/routes/mtd.py:43-84`) — an explicit
  `entity_id` is not a parameter of that router.
- Requires `HMRC_CLIENT_ID`, `HMRC_CLIENT_SECRET` and `HMRC_VRN`, all process-wide environment variables: one taxpayer per deployment, no per-entity credential (`mtd_service.py:35-37,414`).
- `periodKey` is hardcoded `"#001"` and `finalised` always `true` (`mtd_service.py:352,362`), so it cannot identify a real obligation period; fraud-prevention headers are three placeholders
  including `Gov-Client-Public-IP: 127.0.0.1` (`mtd_service.py:124-136`), where HMRC requires a fuller, accurate set.
- "Digital link" validation is arithmetic only — box 3 = box 1 + box 2, box 5 = box 3 − box 4 (`mtd_service.py:311-332`); it checks no link to a source record.
- Per-box audit entries are computed in the calculation response and **not persisted** (`vat_service.py:379-449`); the persisted audit endpoint returns manual adjustments only
  (`vat_service.py:594-640`).
- **No filing-history table.** A return carries five nullable receipt fields (`models/vat.py:207-226`); resubmission is refused with 409 (`mtd_service.py:392-396`); `GET /api/v1/mtd/submissions/{id}` reads
  the local row and does not poll HMRC (`mtd_service.py:540-578`). Recalculation amends the return in place with no submitted-state guard (`vat_service.py:303-318`), so after a filing the
  database can show different boxes from those accepted by HMRC.

**Six-year retention is a legal obligation on the operator, not a feature.** No retention job, legal hold, WORM storage or audit export
exists in `api/src` (no `retention`, `legal_hold` or `purge` path). Nothing enforces a period and nothing prevents deletion.

## 4. United States

- **Registration is by state.** One `entity_tax_registrations` row per chosen state, written at setup (`api/src/services/tax_registration_service.py:1-20`); a state sales-tax permit number is
  deliberately **not** captured.
- **The sales-tax return is per entity.** `GET /api/v1/tax/sales-tax-return` reads posted invoice lines for one entity, buckets by stored jurisdiction, nets credit notes and returns zero rows for
  registered states with no sales (`api/src/services/tax_return_service.py:453-520`; `api/src/routes/tax.py:80-120`). It refuses a non-sales-tax entity with 409.
- **No nexus, no certificates.** No economic-nexus threshold, no registration monitoring, no exemption or resale certificate store: a line stating 0% is the entity's exempt position with no
  evidence attached (`invoice_service.py:615-660`).
- **Nothing is filed or paid.** `POST /api/v1/tax/sales-tax-return/remit` drafts a journal only — DR `2200` (Sales Tax Payable) / CR bank — with `status="draft"`: nothing posted, no payment, no
  transmission to any state (`tax_return_service.py:603-700`; `api/src/routes/tax.py:122-160`).
- **US sales tax is never recoverable.** The recoverable-tax table has an entry for VAT only (`api/src/services/tax_rate_service.py:78-96`) and the seeded US rows carry `recoverable=False`
  (`tax_jurisdiction_seed.py:60-68`).
- **Invoice labels are not permit numbers.** The label table prints "EIN" and "Sales tax permit" (`api/src/services/report_presentation.py:90-95`), but the tax line renders only when
  `seller.vat_registered` and a number exist (`api/src/templates/invoice_template.html:217-218`), and no permit number is ever stored. A typical US invoice prints its EIN and no tax registration.

## 5. European Union

- **Four member states, one chart.** DE, FR, IE, NL; 19/20/23/21 as seeded defaults only, with no reduced-rate rows seeded. No per-country chart, no OSS return, no EC Sales List, no Intrastat, no VIES
  validation.
- **EN 16931 generation.** `GET /api/v1/invoices/{id}/e-invoice` renders UBL 2.1 or CII from one frozen semantic document (`api/src/services/e_invoice.py:340-424,635-856`;
  `api/src/routes/invoices.py:658-745`). Refused for draft, cancelled or unnumbered invoices and for US sales-tax lines, because EN 16931 expresses VAT categories, not sales tax
  (`e_invoice.py:500-510`). Issued invoices only.
- **Official validation exists but does not gate export.** XSD via `lxml`, EN 16931 Schematron via SaxonC-HE over vendored, SHA-256-pinned artefacts (`api/src/services/einvoice_validation.py:1-40`;
  `api/src/einvoice_validation/SHA256SUMS`). It runs only on `?dry_run=true` (`routes/invoices.py:693-717`); XML generation, archiving, the Factur-X build and supplier import never call it
  (`e_invoice.py:879-903`; `api/src/services/factur_x.py:47-64`).
- **Factur-X hybrid PDF.** `GET …/factur-x` embeds `factur-x.xml` with an `/AF` array, `/UF` and a Factur-X XMP packet, archived content-addressed (`factur_x.py:99-177`). A buyer reference (BT-10)
  is **required** for the `facturx` profile (`e_invoice.py:617-620`). The XMP **declares PDF/A-3 part 3 conformance B unconditionally** (`factur_x.py:184-197`) while the audit reports
  `conformance: "unverified"` unless the operator sets `VERAPDF_BIN` (`factur_x.py:294-315,368-415`): the artefact asserts a conformance the API will not certify.
- **No transmission, no signature.** No Peppol access point, no national-portal submission (Factur-X/Chorus, ZUGFeRD, FatturaPA), no qualified e-signature or eIDAS sealing — the routes return bytes
  and nothing more (`e_invoice.py:9-11`; no signing code in `e_invoice.py` or `factur_x.py`).

## 6. Cross-border and currency

Each entity keeps **one base currency** (GBP, USD or EUR); postings are base minor units. A foreign-currency document keeps its own amounts
and carries **one caller-supplied rate** — the tax-point rate, never a feed and never a default (`api/src/services/fx.py:1-16`); a rate that
cannot be represented exactly is refused, not rounded.

- Realised differences on settlement — AR and AP both post the signed difference to `4900` Exchange Gain / `5900` Exchange Loss (`api/src/services/bill_settlement.py:7,41-42`; `api/src/services/invoice_service.py:2170-2171`).
- Period-end revaluation of open AR and AP at a caller-supplied closing rate to the unrealised pair `4910`/`5910`, reversed on day one of the next period (`api/src/services/fx_revaluation.py:1-12`;
  `bill_fx_revaluation.py`).
- No rate feed, rate history or triangulation, and no tax-box translation beyond the documented paths: the UK 9-box return has no FX awareness (it sums base postings), boxes 2/8/9 are always zero,
  the US return groups by stored jurisdiction, and the VAT summary groups output tax by rate label (`tax_return_service.py:516-560`).

## 7. Data protection and egress

**At rest the financial data is local.** PostgreSQL, Redis and MinIO run as containers with loopback-only ports (`docker-compose.yml`).
There is no application-level encryption, field encryption or key management: data is protected only by the deployment's disk and the
operator's controls.

**Data leaves the process five ways. The operator must treat each as a sub-processor and disclose it.**

1. **Chat / plain-English** sends ledger context — tool results and conversation — to the configured LLM. Default is `https://api.deepseek.com/v1/chat/completions`
   (`api/src/services/llm_config.py:28-38`), used by the router (`api/src/services/llm_router.py:278-308`), and the LLM receives tool results as context (`api/src/services/chat_service.py:1-5`).
   Point `LLM_API_URL` at a local model to remove this egress.
2. **Bug-report triage** posts the report notes (up to 8,000 characters) and up to 4,000 characters of console output to `https://openrouter.ai/api/alpha/decisions` **before any decision is made**
   (`api/src/services/triage_service.py:39-41,106-127,175`). Without JEV configured, reports are held and nothing is published — but the stored row still exists.
3. **Bug reports, when used,** create a GitHub issue in a public repository and send an email (`api/src/services/bug_report_service.py:1-20,39`; `api/src/scheduler/mailer.py`, SMTP or AgentMail).
4. **Optional memory services.** `MEMORY_BACKEND` may be `agmt` or `katra` (`api/src/services/memory/__init__.py:1-20`); `AGMT_URL` and `KATRA_MCP_URL` default to empty or `localhost:3113` but may
   point at a remote host (`api/src/services/katra_client.py:16-20`; `.env.example:59-72`). Enabled remotely, conversation turns leave local Postgres.
5. **The chat UI loads Google Fonts** from `fonts.googleapis.com` and `fonts.gstatic.com` in the browser (`chat-ui/index.html:7-9`), disclosing IP and referrer to Google on every page load. There is
   no self-hosted font fallback.

**There is no GDPR tooling.** No subject-access export and no erasure of ledger rows: transactions are reversed, never deleted (no DELETE
route in `api/src/routes/transactions.py`); entities are soft-deleted by clearing `is_active`, and only when they have no transactions
(`api/src/services/entity_service.py:330-353`); users are deactivated, not deleted (`api/src/routes/auth.py:193-212`). A subject-erasure
request cannot be satisfied inside the application: it is a database operation the operator performs, and it will destroy records the
operator may be legally required to keep.

## 8. Standards, and what "validated" means

- Two layers, as the standard defines them: XSD syntax validation with `lxml`, and the official EN 16931 Schematron compiled XSLT executed with SaxonC-HE (`einvoice_validation.py:1-20,160`).
- `official.status` is `pass`, `fail` or `unverified`. It becomes `unverified` when the Schematron layer reports `unavailable` — SaxonC not installed (`einvoice_validation.py:243-252`) — while the
  XSD layer passed (`einvoice_validation.py:203-204`); the PDF audit stays `unverified` when a conformance engine such as veraPDF is absent (`factur_x.py:294-315`). A missing vendored artefact is
  a 500 deploy defect, never a silent pass.
- In the dry-run JSON, **`valid` is the Python-rule boolean** — `not violations` from `EInvoiceService.validate` (`routes/invoices.py:707`). It is never null and does not reflect the official
  result: **`valid: true` can sit beside `official.status: "unverified"`.** Read both; treat `valid` alone as "our own rules found nothing".
- Official validation is a **diagnostic call, not an export gate**: absent from generation, archiving, the Factur-X build and supplier import.
- No certification, no notified-body assessment, no Peppol conformance certificate, no PDF/A-3 validation by default. "Validated" here means "a validator ran and returned a status", nothing more.

## 9. Boundaries — what is not built

Each item is absent from the code, not merely undocumented.

- **Peppol access point / BIS participant identity** — no endpoint identifiers, SMP/SML lookup or AS4 transmission (`e_invoice.py:9-11`); **national e-invoicing portals** (Factur-X/Chorus, ZUGFeRD
  portal, FatturaPA/SdI, NemHandel) likewise absent.
- **Filing persistence and obligations** — no filing-history table, no obligation register beyond a live HMRC read, no amendment or correction path, no submitted-payload snapshot; **US state filing
  or remittance** — no e-filing, payment or confirmation, `remit` returns a draft; **OSS / one-stop-shop, EC Sales List, Intrastat** — none, no code path mentions them.
- **Payroll and RTI** — no payroll engine and no RTI submission; "payroll" is only an expense-posting fact (`api/src/constructors/facts.py:270`).
- **Making Tax Digital for Income Tax** — not implemented; MTD here is VAT only.
- **Digital record-keeping certification** — no HMRC-recognised software status and no evidence pack for one.
- **Audit-log immutability and actor attribution** — no `audit_log` or event table, no `created_by` on transactions; the transaction audit endpoint is derived from
  `created_at`/`recorded_at`/`updated_at` and names no user (`api/src/routes/transactions.py:262-306`).
- **Retention enforcement, legal hold, WORM** — nothing in the codebase.
- **Data-residency controls** — no region pinning or egress allow-list; containers run wherever the operator puts them and the LLM endpoint is a URL setting.
- **Encryption at rest beyond the deployment disk** — no application-level encryption or key management.
- **Backups** — no backup job, schedule or verification; `pg_dump` is the operator's cron, not a feature.
- **Also absent:** rate feeds, VIES validation, US exemption certificates, nexus monitoring, qualified e-signature/eIDAS sealing, HMRC status polling, and multi-entity scoping of UK VAT periods and
  returns.

## 10. Operator checklist before going live

1. **Credentials.** Set `HMRC_CLIENT_ID`, `HMRC_CLIENT_SECRET`, `HMRC_VRN` for the one taxpayer this deployment may file for. Confirm whether `HMRC_API_URL` points at test or production, and treat
   the fraud-prevention headers as incomplete until replaced.
2. **Entity scope.** With more than one entity, do not use the UK 9-box return: it spans all entities and can absorb a US `2210` Customer Deposits balance. Verify each period and return belongs to
   the company you think it does.
3. **VAT scheme honesty.** Set the scheme on each period. Do not describe `cash` as HMRC Cash Accounting in any customer-facing material, and do not file a cash-basis return from it without an
   accountant's review.
4. **Backups and retention.** Automate and test a restore. Impose the six-year (or longer, by jurisdiction) retention yourself; the software will not.
5. **LLM choice and disclosure.** Default chat traffic goes to DeepSeek. Point `LLM_API_URL` at a local model, or disclose DeepSeek, OpenRouter, GitHub, your mail provider and any remote Katra/AGMT
   host as sub-processors — and decide whether Google Fonts belongs in your privacy notice.
6. **E-invoice conformance testing.** Before sending a Factur-X or UBL document to a counterparty, run `?dry_run=true` and read `official.status`, not `valid`. Install `VERAPDF_BIN` if you intend to
   claim PDF/A-3 anywhere; otherwise assume the XMP declaration is unproven.
7. **Rate review.** Check every seeded rate against the current rate for the jurisdictions you collect in, and edit the rows. Blended US rates are approximations, not a filing position.
8. **Access, attribution and advice.** Accept that bookkeeping rows carry no user attribution; per-user accountability must come from your reverse-proxy logs and access control, not this
   application. Have an accountant review the first return of each type before it is filed: the software computes from the ledger, it does not tell you whether the ledger is right.
