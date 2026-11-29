# CONTRACT F63-4 — Phase 2a: the rate engine and booking tax correctly

Source: `docs/reviews/multi-jurisdiction-gap-2026-11-29.md`, Phase 2. This
iteration is **half** of Phase 2 on purpose. Phase 2 as written bundles the
engine (which rate, which account, which arithmetic) with the returns (what to
file, what to remit). The engine is a correctness change to existing code and can
be verified in one pass; a US sales-tax return is a new subsystem with its own
period and filing tables. **F63-4 books tax correctly; F63-4b reports it.** The
split is stated here so nobody reads the deferral as an omission.

## The defects this iteration exists to remove

1. **An unknown rate label silently books zero tax.** `vat_math.rate_percent`
   returns 0 for anything not in `{"20%","5%","0%","exempt"}`. A European 19% or
   an American 8.25% typed into a line books **no VAT at all**, quietly.
2. **VAT arithmetic is implemented twice.** `entry_constructors._vat_for_line`
   hand-rolls `net // 5` and `net // 20` while `vat_math.vat_from_net` does
   `net * percent // 100`; they agree today by arithmetic accident, and any rate
   that is not 20 or 5 makes them disagree.
3. **The invoice builder hard-codes Output VAT to `2210`.** The US charts have
   `2200 Sales Tax Payable` and no `2210`, so a US invoice carrying any tax
   currently fails with "COA is missing 2210" — loud, but the code has no concept
   of where a US entity's tax liability lives.
4. **The schema refuses every rate that is not one of four UK labels** —
   `InvoiceLineCreate.vat_rate` regex and `ck_invoice_lines_vat_rate` — so 19%,
   21%, 23% and 8.25% cannot even be stored.
5. **MTD pretends for every entity.** `routes/mtd.py` has no entity scope at all;
   a US company gets the UK 9-box service and HMRC routes as if they applied.

## A. One arithmetic, in basis points — `api/src/services/vat_math.py`

`tax_rate_service` already owns the integer-basis-point conversion (F63-2).
`vat_math` becomes a thin, loud layer over it and keeps its public names so no
call site breaks:

```python
def rate_bp(vat_rate: str | None) -> int        # None/"" -> 0; unknown -> UnknownTaxRateError
def vat_from_net(net_pence: int, vat_rate: str | None) -> int
def vat_from_gross(gross_pence: int, vat_rate: str | None) -> tuple[int, int]
def vat_from_net_bp(net_pence: int, bp: int) -> int
def vat_from_gross_bp(gross_pence: int, bp: int) -> tuple[int, int]
```

- `RATE_PERCENT` is deleted. `rate_percent()` is deleted. Callers use `rate_bp`.
- **Unknown labels raise `UnknownTaxRateError`** (a `ValueError` subclass with the
  label in the message). `None`/`""` remain "no tax" and return 0 — that is a
  stated absence, not a guess.
- Rounding stays floor-at-the-boundary, `net + vat == gross` stays exact, and
  `vat_from_gross_bp(g, bp)` must satisfy `vat_from_net_bp(g - vat, bp) == vat`
  for every seeded rate (property test over all 14 seeded rows plus 1900/2300).
- `entry_constructors._vat_for_line` is **deleted**; its call sites (lines ~249,
  756, 816) call `vat_from_net(..., vat_rate.value)`. `_gross_split` calls
  `vat_from_gross` directly. One implementation, no exceptions.

## B. Migration 038 — `invoice_lines` can express a jurisdiction

`api/alembic/versions/038_line_jurisdiction.py` (`down_revision` = 037):

- `vat_rate_bp INTEGER NULL` — the parsed rate, so arithmetic never re-parses text.
- `tax_jurisdiction_id UUID NULL REFERENCES tax_jurisdictions(id) ON DELETE RESTRICT`
  — the US nexus row a line was taxed under.
- `reverse_charge BOOLEAN NOT NULL DEFAULT false`.
- Drop `ck_invoice_lines_vat_rate` (the four-label CHECK).
- **Backfill** existing rows: `20%→2000, 5%→500, 0%→0, exempt→0`; leave
  `vat_rate_bp` NULL only for labels outside that set (there should be none;
  the migration asserts it by counting them and failing if any exist).
- Downgrade restores the CHECK; it fails loudly if any row now holds a rate
  outside the four labels, and says so in its docstring.
- `models/invoice.py`: add the three columns, remove the CHECK from
  `__table_args__`, keep `VALID_VAT_RATES` only if something still needs the UK
  set — otherwise delete it.

## C. What a line may say, per tax system

`InvoiceLineCreate` (`validators/invoice.py`):

- `vat_rate` becomes `Optional[str]` with `pattern=r"^(\d+(\.\d{1,2})?%|exempt)$"`.
  It is a **label**, parsed server-side; the client never sends basis points.
- New `tax_jurisdiction_id: Optional[uuid.UUID]`, new `reverse_charge: bool = False`.
- `InvoiceLineResponse` gains `vat_rate_bp`, `tax_jurisdiction_id`, `reverse_charge`.

`InvoiceService` resolves the entity's profile (F63-3's `profile_for`) and
enforces one table, in ONE place used by create, re-price and credit-note:

| tax_system | line must carry | rate used | refused with 422 |
|---|---|---|---|
| `vat` | a parseable label | `parse_rate_label(label)` | a jurisdiction id; an unparseable label; `reverse_charge` with a non-zero rate |
| `sales_tax` | `tax_jurisdiction_id` in the entity's ACTIVE registrations, country US | the jurisdiction's `rate_bp`; the label is that row's `label` | a missing/foreign jurisdiction; a label that disagrees with the row; `reverse_charge` (no such concept) |
| `none` | nothing | 0 | any rate above 0, any jurisdiction |

`reverse_charge=True` is legal only under `vat`, forces a 0 rate, and stores the
flag (the invoice note in E is what makes it a real fact rather than a column).

## D. Which account the liability goes to — one resolver

`api/src/services/tax_rate_service.py` (or a small `tax_accounting.py`):

```python
def tax_liability_code(tax_system: str) -> str | None   # vat -> "2210", sales_tax -> "2200", none -> None
def input_tax_code(tax_system: str) -> str | None        # vat -> "2220", else None
```

- `InvoiceService.build_invoice_postings` resolves the **entity** (it already
  computes `entity_id`), loads the profile, and credits
  `tax_liability_code(...)`. A `none` entity with `vat_total > 0` cannot happen
  (C refuses it); a missing account stays a 422 naming the code — now the RIGHT
  code, so a US invoice posts to 2200 and a GB one to 2210.
- The cancellation and credit-note reversals call the same builder (they already
  do) — no second hard-coded code.
- `vat_service.OUTPUT_VAT_CODE`/`INPUT_VAT_CODE` stay: they are the UK return's
  own facts, and F63-4b consumes them.

## E. Reverse charge is visible or it is not real

`api/src/templates/invoice_template.html`: when any line has `reverse_charge`,
print the note **"Reverse charge: VAT to be accounted for by the recipient."**
under the totals. This is the legal reason the flag exists. No other PDF change
(currency and seller identity per jurisdiction are F63-5).

## F. MTD is a UK fact — `api/src/routes/mtd.py`

Every route resolves the active entity (`get_active_entity`; an explicit
`entity_id` query parameter is NOT added in this iteration) and:

- `entity is None` → keep the current behaviour (legacy global mode is a UK book).
- `entity.jurisdiction != "GB"` → **409** `{"detail": "MTD is a UK service; entity
  <name> is <jurisdiction>"}`, before any HMRC call or obligation read.
- `entity.jurisdiction == "GB"` → unchanged.

A test asserts the 409 for a US entity, that the HMRC client was never called, and
that a GB entity still reaches the service.

## G. Tests

1. `test_vat_math_bp.py` — the floor convention, the gross/net round-trip over all
   seeded rates, `None`→0, unknown labels raise, and the two-days-old bug is gone:
   `vat_from_net(10000, "8.25%") == 825` and `vat_from_net(10000, "19%") == 1900`.
2. `test_entry_constructors_single_arithmetic.py` — `_vat_for_line` no longer
   exists (import fails), and a purchase fact at 20%/5% produces the same pence as
   before (pin the existing numbers — this is a refactor and must be provably
   behaviour-preserving).
3. `test_invoice_line_tax_rules.py` — the table in C, one case per row, plus
   reverse charge refused with a non-zero rate and accepted at 0.
4. `test_invoice_posting_tax_account.py` — US entity → 2200; GB entity → 2210;
   a chart missing the resolved code → 422 naming that code; `none` entity with a
   rated line → 422 before posting.
5. `test_mtd_gated_to_gb.py` — the F assertions.
6. Existing tests that pin the four-label regex or assert `8.25%` is rejected are
   updated to the new rule and named in the report — the change is the point.

## H. Explicitly out of scope (F63-4b or later)

US sales-tax return and remittance entry; EU VAT summary by rate; the
`vat_service` 9-box change for EU; constructor-layer (`entry_constructors`)
jurisdiction awareness — a US entity that tries a `VatRate` purchase line fails
loudly on its own charts (no 2220), which is the safe failure and is documented;
period/filing tables; report presentation (F63-5); currency (F63-5).

## Definition of done

- `pytest api` and `pytest chat-ui` green, counts reported; api baseline 2170/12.
- On a scratch Postgres (never the live `accounting` database): 037→038 applies,
  038 downgrades to 037 and re-applies, the backfill converts the four legacy
  labels, and the downgrade fails loudly after a row holds `8.25%`.
- Through the service layer on that database: a GB invoice posts to 2210, a US
  invoice with an `OH` jurisdiction posts to 2200, and a US line without a
  jurisdiction is a 422.
- `git diff --stat` contains nothing outside A–G. No deploy.


## Amendments during implementation (2026-11-29)

1. **Section A's round-trip property was wrong.** It required
   `vat_from_gross_bp(g, bp)` then `vat_from_net_bp(g - vat, bp) == vat` for
   every gross. Under floor-at-the-boundary that identity is not satisfiable —
   for rates above 20% a narrow residue window leaves the recomputation one
   penny low. The property is replaced by the invariants that are true and that
   matter: `net + vat == gross` exactly, `vat_from_gross` floors, and explicit
   pins for `12000/20%`, `121/8.25%` and `1/8.25%`. The old identity was never a
   requirement of the system; the stored `vat_amount` is what posts, and it is
   computed once.
2. **The `none` tax system is unreachable through the API**, by F63-3's design:
   `EntityCreate` and `EntityUpdate` force `tax_system` to equal the
   jurisdiction's profile, and no profile is `none`. The rule in section C stays
   as defence for rows written outside the service or for a future jurisdiction
   with no tax regime; it is exercised at the service layer, not through the
   route, and that is stated rather than pretended.
3. `invoice_lines.vat_rate` widens 10 → 120 characters: a US line stores its
   jurisdiction's label ("Ohio (state + local, blended)"), which does not fit 10.
   The widening is part of 038 and is what makes the downgrade refusal necessary.


## Corrections after independent verification (2026-11-29)

**The contract's defect 3 premise was wrong, and the truth is worse.** It said
"the US charts have no 2210, so a US invoice fails loudly". The US charts DO
have 2210 — it is **Customer Deposits**. So before this iteration a US invoice
carrying tax silently credited the tax to Customer Deposits instead of failing.
The fix (resolve the liability account from the entity's tax system) is still
correct and now load-bearing rather than cosmetic.

**Section A said "one arithmetic"; there were two.** `recurring_service` carried
`VAT_MULTIPLIERS` with a float `round()` and its own `_calculate_vat`, and
`_create_invoice_from_template` built `InvoiceLine` rows directly — no
`entity_id`, no basis points, no jurisdiction, no rule table. It is a live path
(`POST /recurring/process`). The grep in section G was too narrow: it looked for
the helper by name in `api/src` and the verifier found the second implementation
by reading the call sites. Both are fixed in this iteration.

**Section C's "the label is that row's label" was wrong for storage.** A US line
stored "Ohio (state + local, blended)", which the line schema's own pattern
rejects — so a GET→PATCH echo of an unchanged invoice was a 422. The stored
`vat_rate` is now a **parseable rate label derived from the basis points**
("7.25%"); the descriptive text stays on the jurisdiction row, where it belongs.

**`vat_rate_bp` had no consumer** (written, echoed, never read). It now has one
that matters: `build_invoice_postings` verifies each line's stored `vat_amount`
against `vat_from_net_bp(net, vat_rate_bp)` and refuses an inconsistent row,
which is the check that catches hand-edited lines.


## Second verification round — and the decisions it forced (2026-11-29)

The five-defect round was fixed, re-verified, and produced three more findings,
all consequences of the fixes. They are fixed, and two of them change what this
document specified:

**G1 — a swallowed refusal is a silent outage.** `process_due_templates` caught
`Exception` and `continue`d with no log, so a US recurring template without a
jurisdiction made the endpoint answer 200 "Processed 0" while every recurring
invoice in a mixed-entity book stopped. It now logs, returns
`RecurringProcessResult(processed, failures)`, and the route reports
`failed`/`failures`. A failed template still does not advance `next_run_date` —
it stays due, visibly, instead of disappearing.

**G2 — the strict consistency check would have refused pre-existing invoices.**
`invoice_service._calculate_vat` rounded half-up until `0258ecd` (2026-11-28) and
the recurring path rounded until this iteration, so an existing row's
`vat_amount` can exceed `floor(net × bp)` by exactly one penny. The check now
accepts `[floor, floor+1]`. This is a deliberate weakening: **a one-penny hand
edit is indistinguishable from history**. Anything at or below the floor minus
one, or two or more above it, is still refused. The alternative — rewriting
historical invoice amounts in migration 038 — would have changed invoices
customers already hold.

**G3 — "name the jurisdiction" was too strict for the one-state case.** A
`sales_tax` line with no jurisdiction now resolves to the entity's registration
**when exactly one is active**: with one registration there is exactly one
possible answer, which is a fact rather than a guess (the same rule as a single
active entity). Zero registrations and two or more both refuse with a message
that names the count. The consequence to state plainly: **a US entity registered
in more than one state still cannot create invoices from chat or MCP**, because
those tools have no state parameter. That is a known limit carried into F63-4b,
not an oversight; the UI can name the state today.


**G4 — a stated zero is a claim, not a placeholder.** The third verification
round found the last inversion: with one registration, a line stating `"0%"` or
`"exempt"` and naming no jurisdiction was silently taxed at the registration's
rate, while the same label WITH an explicit id was refused. Chat's default
`"20%"` is a placeholder, but a stated zero says the sale is exempt (resale
certificate, exempt goods) — booking tax the seller never charged is the worse
error. The derived path now honours a zero and refuses nothing; a named
jurisdiction plus a stated zero remains a 422, because that pair contradicts
itself. `invoice_line_tax_rules` pins both readings.


**G4 addendum (F63-4b verification).** The exempt short-circuit's ORDER is part of
the rule: zero registrations refuse, then a stated zero is honoured, then several
registrations refuse a non-zero label. Placed before the registration read, it
would have made "register the entity first" optional for any entity willing to
call every sale exempt.
