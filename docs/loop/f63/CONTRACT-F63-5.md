# CONTRACT F63-5 — Phase 3: the money is in the entity's currency

Source: `docs/reviews/multi-jurisdiction-gap-2026-11-29.md`, Phase 3. The owner
decision was **one currency per company** — `entities.currency` is authoritative
and nothing converts. This iteration makes every *display* and every outbound
posting follow it instead of assuming pounds.

What is wrong today, precisely:

- `api/src/services/formatting.py:format_pence` hard-codes `£`; every server
  display inherits it (`scheduler/render.py` strips the `£` back off).
- `api/src/templates/invoice_template.html` writes `&pound;` in five places, so a
  USD invoice prints `£1,200.00` next to `USD`.
- `chat-ui/index.html:fmtMoney` formats `£` + `en-GB` in 56 call sites.
- `api/src/constructors/entry_constructors.py:_formance_postings` hard-codes
  `currency="GBP"`; the orchestrator copies that into `formance_preview`, so a USD
  company's preview shows pounds.
- The scheduler's report payload carries no currency at all.

## A. One map, one formatter — `api/src/services/currency.py` (new)

```python
@dataclass(frozen=True)
class Currency:
    code: str; symbol: str; locale: str

CURRENCIES: dict[str, Currency] = {   # GBP, USD, EUR
    "GBP": Currency("GBP", "£", "en-GB"),
    "USD": Currency("USD", "$", "en-US"),
    "EUR": Currency("EUR", "€", "de-DE"),
}

def currency_for(code: str | None) -> Currency        # unknown/None -> GBP? NO: see below
def symbol_for(code: str | None) -> str
def locale_for(code: str | None) -> str
def format_money(pence: int | None, code: str | None = "GBP") -> str
```

- **Unknown code**: `currency_for` returns a `Currency(code, symbol=code + " ",
  locale="en-GB")` — the code is printed rather than a wrong symbol. `None`
  means GBP (the legacy book). Document both.
- `format_money`: sign, thousands separators, two decimals, symbol prefix;
  `None` → `""`; integer pence only, never floats. `format_money(123456, "USD")`
  → `"$1,234.56"`; `(-500, "EUR")` → `"-€5.00"`.
- `formatting.format_pence(amount, currency="GBP")` delegates to it — the old
  one-argument calls keep their exact output.

## B. The entity tells the client how to format — `validators/entity.py`

`EntityResponse` gains two computed fields, filled by a `model_validator`:
`currency_symbol` and `currency_locale` (from `currency_for(entity.currency)`).
No new endpoint: the UI already loads entities, so this is the single source it
needs. `EntityCreate`/`EntityUpdate` unchanged.

## C. The PDF — `templates/invoice_template.html` + `render_invoice_html`

- `render_invoice_html` passes `currency_symbol=symbol_for(invoice.currency)`
  and keeps `pence_to_pounds` for the number.
- The five `&pound;` occurrences become `{{ currency_symbol }}`. The currency
  row that prints the code (`{{ invoice.currency }}`) stays — the code is a fact
  the customer needs; the symbol is presentation.
- No change to amounts, VAT or layout.

## D. Report emails — `scheduler/service.py` + `scheduler/render.py`

- `_build_report` puts `"currency": <entity currency>` into the returned payload
  (it already resolves the entity for the COA; the same value is reused).
- `render_text` and `render_html` read `payload.get("currency")` and format every
  amount with it (`_amount` / `_html_money` take the currency through, or a
  module-level context set at the top of each renderer — one of the two, and the
  chosen one is stated in the docstring). The `£`-stripping in `_amount` becomes
  symbol-aware rather than `lstrip("£")` (which would leave a `$` and then
  duplicate it).
- Default when the payload has no currency: GBP, exactly as today.

## E. The preview and the constructors — `constructors/entry_constructors.py`

- `_formance_postings(legs, currency)`; `_finish(..., currency)`; every public
  constructor gains `currency: str = "GBP"` and passes it through; the `construct`
  dispatcher (`constructors/__init__.py`) accepts it and forwards it.
- `orchestrator.py` passes the entity scope's currency (`transaction.currency` if
  it has one, else the entity's) into the constructor call, so
  `formance_preview` stops saying GBP for a USD company.
- The real posting path already uses `transaction.currency or "GBP"`
  (`transaction_service.py:902`, `ledger_parity.py:452`) — leave it; this
  iteration only stops the previews from lying.

## F. The UI — `chat-ui/index.html`

- `fmtMoney(pence)` reads a module-level `CURRENCY = {symbol:"£", locale:"en-GB"}`
  that `switchEntity` / the entity load fills from the active entity's
  `currency_symbol` / `currency_locale` (falling back to GBP when absent). All 56
  call sites stay as they are — this is the point of one function.
- Every hard-coded `£` in user-facing labels follows the same symbol: the invoice
  line placeholder ("Unit price £"), the opening-balance label (F63-3), the
  reports pane's headers if any. A grep for `£` in `index.html` after the change
  leaves only historical comments.
- `toLocaleString(locale, …)` uses the entity's locale.

## G. Tests

1. `test_currency_formatting.py` — the map, unknown codes (code printed, no wrong
   symbol), `None` → GBP, the three formats, negatives, `format_pence` unchanged
   for one-argument calls.
2. `test_entity_currency_fields.py` — `EntityResponse` exposes symbol/locale for
   GBP/USD/EUR and for an unknown stored code.
3. `test_invoice_pdf_currency.py` — `render_invoice_html` for a USD invoice
   contains `$` and no `£`; for GBP the reverse; the currency CODE still appears.
4. `test_render_currency.py` — `render_text`/`render_html` with a USD payload
   print `$`, without one print `£`, and a negative amount prints `-$5.00` (not
   `$-5.00` and not `£-5.00`).
5. `test_constructor_currency.py` — `sales_invoice(..., currency="USD")` puts
   `USD` in every Formance posting; the default stays GBP; the dispatcher
   forwards it.
6. `chat-ui`: a node-eval test of `fmtMoney` for the three currencies (the
   existing page-function test pattern).

## H. Out of scope

FX and conversion (there is none); currencies beyond GBP/USD/EUR (the map is a
table — adding one is a one-line change, but JPY's zero decimals need a
`minor_units` field and are not in scope); report *layout* per framework (F63-6);
the invoice seller block's jurisdiction fields (already F52/F63-3); anything that
changes an amount.

## Definition of done

- `pytest api`, `pytest chat-ui` green, counts reported (baseline api 2346/12,
  chat-ui 143).
- Real Postgres (scratch, dropped): a USD entity's invoice HTML carries `$` and
  the code; a GBP entity's carries `£`; `GET /entities` exposes the symbol/locale
  pair.
- `git diff --stat` contains nothing outside A–F. No migration, no deploy.


## Verification round 1 — and the defects that proved the premise was half-true

Four defects, all fixed:

1. **"Display follows the entity" was false for the records themselves.**
   `InvoiceCreate.currency` and `TransactionCreate.currency` defaulted to `"GBP"`,
   so a USD entity's invoice was stamped GBP (and its journal too, because the
   posting/credit-note/cancellation `TransactionCreate` calls passed no currency).
   Painting `$` on a GBP invoice would have been the lie, not the fix. The currency
   is now a HINT: `effective_currency(requested, entity_currency)` returns the
   entity's and refuses a differing request (422 `invoice_currency_mismatch` /
   the transaction equivalent); the three invoice-driven transactions carry
   `invoice.currency`. **This is the iteration's real content.**
2. **A refused transaction currency escaped as a 500.** The service raised the
   base `TransactionServiceError(422)` and the route caught only its subclasses;
   the same unmapped raise reached `approve_invoice`. Both are mapped now.
3. **Report emails were always GBP.** Section D claimed `_build_report` "already
   resolves the entity for the COA" — it did not, and `ScheduledReport` has no
   entity column. An unscoped request now resolves the SINGLE active entity once
   (none or ambiguous → GBP, documented). No column, no migration.
4. **Three more money-writing paths hard-coded GBP**: reconciliation's
   categorised bank transaction, setup's opening-balance draft (created before
   the entity was stamped), and recurring transactions. All follow the entity now.
   Chat/MCP display was also still pounds (`format_pence` defaults plus literal
   `£0.00` strings and a prompt that named `£`); a per-request contextvar carries
   the entity's currency and the prompt is currency-agnostic.

The honest summary: F63-5 was written as a presentation change and turned out to
be a data-integrity change first. A record's currency must be the entity's before
any symbol can honestly follow it.


## Closing note (third verification, PASS)

Two observations, one fixed and one deliberately left:

- The live extraction prompt still said "INTEGER PENCE. £50.00 -> 5000" (and the
  skill catalogue said "integer pence"). Neutralised to **integer minor units
  (pence or cents)** — the unit is not the currency, and a USD company's prompt
  should not name pounds. Two tests pinned the old wording; updated.
- `POST /api/v1/bank/accounts` still creates an account with the validator's GBP
  default and no entity (`routes/bank.py`). This does **not** mis-book: for the
  ledger, the bank ACCOUNT's currency is decorative — reconciliation and every
  money path use the ENTITY's currency, which is why a pre-fix GBP account on a
  USD entity still reconciles in USD. It is a presentation wart on the account
  row, and fixing it means giving that route an entity scope, which is an API
  change outside this iteration's A–F. Carried as a follow-up, stated rather
  than silently patched.
