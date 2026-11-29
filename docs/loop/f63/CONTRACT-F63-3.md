# CONTRACT F63-3 — Phase 1: jurisdiction-driven Add Company

Source of truth for the phase: `docs/reviews/multi-jurisdiction-gap-2026-11-29.md`,
sections "Revised phase plan" (Phase 1) and "Decisions taken". This document
narrows that to code that must exist when the iteration is done. Where this
document and the plan disagree, this document wins for F63-3 — and says why.

## The defect this iteration exists to remove

`POST /api/v1/entities` with `setup` **commits the entity first and resolves the
COA template second** (`services/entities.py:_run_setup` runs after
`EntityService.create_entity`). A missing template is therefore a 404 *after* a
company exists with no books. The client builds the template name itself
(`chat-ui/index.html`, `submitAddCompany`: `'uk_' + legalType + (vat ? '_vat' :
'_no_vat')`), so every new jurisdiction is a new way to create a bookless company.

Phase 1 fixes this by moving resolution to the server and resolving **before the
entity row is written**.

## A. Migration 037 — legal types leave the database

`entities.legal_type` still carries `ck_entities_legal_type` restricting it to
the six UK values (`api/src/models/entity.py:24-31`). F63-1 widened `framework`
but left this; Phase 1 needs `llc`, `s_corp`, `c_corp`, `sole_prop`,
`eu_limited`, `eu_sole_trader`, which the CHECK rejects *in the database*.

- `api/alembic/versions/037_legal_types_per_jurisdiction.py`: drop
  `ck_entities_legal_type`. Nothing else.
- `models/entity.py`: remove the `CheckConstraint` for `legal_type` from
  `__table_args__` and delete `VALID_LEGAL_TYPES` (or keep it as the GB tuple —
  see B). Validation moves to the validator (section C).
- Downgrade re-creates the CHECK. It will **fail loudly** if non-UK rows
  exist — correct, and the docstring says so; do not delete rows to make it pass.
- Revision chain: `down_revision = "036_jurisdiction_and_tax"` (whatever 036's
  exact revision id is).

## B. `api/src/services/jurisdiction_profiles.py` (new)

The single place that knows what each jurisdiction offers. Pure functions, no
database, no I/O — so it is testable and so the route and the validator agree.

```python
GB_LEGAL_TYPES = ("limited_company", "sole_trader", "partnership",
                  "micro_entity", "property_landlord", "other")
US_LEGAL_TYPES = ("llc", "s_corp", "c_corp", "sole_prop")
EU_LEGAL_TYPES = ("eu_limited", "eu_sole_trader")

@dataclass(frozen=True)
class JurisdictionProfile:
    code: str                 # ISO 3166-1 alpha-2
    name: str                 # "United States"
    region: str               # "UK" | "US" | "EU"
    tax_system: str           # "vat" | "sales_tax"
    legal_types: tuple[str, ...]
    frameworks: tuple[str, ...]
    currency: str             # "GBP" | "USD" | "EUR"
    fiscal_year_default: str  # "MM-DD"
    tax_registration: str     # "vat_number" | "states" | "vat_id"

JURISDICTION_PROFILES: dict[str, JurisdictionProfile]
    # GB; US; DE, FR, IE, NL (the four the tax seed carries)

def profile_for(jurisdiction: str) -> JurisdictionProfile        # upper-cases; raises UnknownJurisdictionError
def validate_legal_type(jurisdiction: str, legal_type: str) -> str   # normalised; raises InvalidLegalTypeError
def validate_framework(jurisdiction: str, framework: str) -> str      # must be in profile.frameworks
def validate_currency(jurisdiction: str, currency: str) -> str        # must equal profile.currency
def default_fiscal_year(jurisdiction: str) -> str
def resolve_template_name(jurisdiction: str, legal_type: str,
                          tax_registered: bool) -> str
def setup_options() -> list[dict]     # what GET /setup-options returns (section D)
```

Profile values, fixed:

| code | region | tax_system | legal_types | frameworks | currency | FY | registration |
|---|---|---|---|---|---|---|---|
| GB | UK | vat | GB_LEGAL_TYPES | uk-gaap, ifrs | GBP | 04-06 | vat_number |
| US | US | sales_tax | US_LEGAL_TYPES | us-gaap | USD | 01-01 | states |
| DE FR IE NL | EU | vat | EU_LEGAL_TYPES | ifrs | EUR | 01-01 | vat_id |

Template resolution — the whole point, so it is a table, not a heuristic:

| jurisdiction | legal_type | registered | template |
|---|---|---|---|
| GB | limited_company, sole_trader, partnership | yes | `uk_<legal_type>_vat` |
| GB | limited_company, sole_trader, partnership | no | `uk_<legal_type>_no_vat` |
| GB | other | yes | `uk_sole_trader_vat` (no `uk_other_*` chart exists) |
| GB | other | no | `uk_sole_trader_no_vat` |
| GB | micro_entity | either | `micro_entity_simplified` |
| GB | property_landlord | yes | `property_landlord_vat` |
| GB | property_landlord | no | `uk_sole_trader_no_vat` (only one landlord chart exists; the docstring says why) |
| US | c_corp | either | `us_c_corp_accrual` |
| US | llc, s_corp, sole_prop | either | `us_llc_accrual` (an S-corp books like a pass-through; documented) |
| EU | any | either | `eu_generic_ifrs` |

`resolve_template_name` returns a name; it does **not** check the file exists —
the caller does (section D), because existence is CoaService's knowledge, not the
profile's.

## C. Validator changes — `api/src/validators/entity.py`

1. `EntityCreate.fiscal_year_start` becomes `Optional[str] = None`; when None or
   empty the profile default is applied at creation. A provided value must match
   `^\d{2}-\d{2}$` with month 01-12 and day 01-31 (today nothing validates it).
2. `EntityCreate.currency` becomes `Optional[str] = None`; when None the profile
   currency is applied. A provided value must equal it (one currency per company,
   owner decision) — `GBP` on a US entity is a 422, not a silent conversion.
3. `EntityCreate.legal_type`: default stays `limited_company`; a `model_validator`
   (mode="after") runs `profile_for(jurisdiction)`, then `validate_legal_type`,
   `validate_framework`, and `validate_currency` when given. Everything raises
   `ValueError` → FastAPI 422. An unknown jurisdiction is a 422 listing the codes.
4. `EntityCreate.tax_system`: when the client sends it, it must equal
   `profile.tax_system`; when omitted, the profile decides. (Today it defaults to
   "vat", which would put a US company under UK VAT just by omission.)
5. `SetupRequest.template_name` becomes `Optional[str] = None`. When given, it is
   an explicit override and still must exist (a 422 if not).
6. Add `SetupRequest.tax_registrations: Optional[list[str]] = None` — for a
   `states` jurisdiction, the state codes (`["OH", "CA"]`); for `vat_number` /
   `vat_id`, ignored (the VAT number already lives on the entity).

## D. Route changes — `api/src/routes/entities.py`

1. **`GET /api/v1/entities/setup-options`** — public (like `GET /`, Contract F23:
   the form loads before a session exists). Declared **before** `GET /{entity_id}`.
   Takes `db` and, for a `states` jurisdiction, attaches the seeded state rows:
   ```json
   [{"code":"US","name":"United States","region":"US","tax_system":"sales_tax",
     "legal_types":["llc","s_corp","c_corp","sole_prop"],"frameworks":["us-gaap"],
     "currency":"USD","fiscal_year_default":"01-01","tax_registration":"states",
     "states":[{"state":"OH","label":"Ohio state + local (blended)","rate_bp":725}]},
    ...]
   ```
   `states` keys only on profiles whose `tax_registration == "states"`; absent
   otherwise. Sourced from `tax_jurisdictions` where `country == profile.code`,
   `state IS NOT NULL`, ordered by state.

2. **`POST /` (create)** — pre-flight, in this order, **before**
   `EntityService.create_entity`:
   a. if `data.setup` is None → nothing to resolve.
   b. template name = `data.setup.template_name` or
      `resolve_template_name(data.jurisdiction, data.legal_type, data.vat_registered)`.
   c. if the name is not in `CoaService.list_available_templates()` → return
      **422** `{"type": "coa_error", "message": "..."}`. No entity is created.
   d. if `data.setup.tax_registrations` is given and the profile is `states`:
      every code must resolve to a `tax_jurisdictions` row for that country, else
      **422** `{"type": "tax_registration_error"}`. No entity is created.
   Then create the entity, then run setup with the resolved name.

3. The response gains `resolved_template: str | None` on `EntitySetupResponse`
   (the name that was used), so the UI and tests can see the decision.

4. `POST /{entity_id}/setup` keeps today's semantics exactly (404 for a missing
   template, 409 for already-set-up). The 422 is specific to *creation*, because
   that is the route where the entity does not yet exist. `_run_setup` is shared;
   the pre-flight is not.

5. Registrations are written **after** a successful setup, never before: a
   `tax_registration_service.register(entity, country, state_codes, ...)` that
   inserts one `EntityTaxRegistration` per resolved `TaxJurisdiction`, is
   idempotent (the table's UNIQUE on `(entity_id, tax_jurisdiction_id)`), and
   stores `registration_number` = the entity's VAT number for country-level
   registrations. A US create with `["OH"]` and no VAT number creates exactly one
   row; GB/EU with `vat_registered` create the country-level row when a VAT
   number is present.

## E. The three charts — `api/src/coa_templates/`

New files, same JSON shape as the existing eight (`[{"code","name","category",
"type","vat_rate"}]`), 45-55 accounts each, cloned from
`uk_limited_company_vat.json`'s structure:

- `us_llc_accrual.json` — US terminology (Accounts Receivable, Inventory,
  Accounts Payable, Owner's Equity), **`2200 Sales Tax Payable`**, and **no input
  tax recovery account** — US sales tax paid is a cost, not a credit.
- `us_c_corp_accrual.json` — as above plus `3000 Common Stock` / `3020 Retained
  Earnings`, and `7100 Income Tax Expense`.
- `eu_generic_ifrs.json` — IFRS terminology, `2210 Output VAT`, `2220 Input VAT`
  (recoverable), one generic chart for all four EU countries.

Hard rules, asserted by tests: codes unique within a file; every code inside
`CATEGORY_CODE_RANGES` for its category (`models/account.py:31-37`); `type` from
{Bank, CurrentAsset, FixedAsset, CurrentLiability, LongTermLiability, Equity,
Revenue, DirectCost, Expense}; **every chart contains `1000` (Bank) and `3000`
(Equity)** because creation's optional opening balance posts to exactly those.

## F. UI — `chat-ui/index.html`

The Add Company modal (line ~1118) and `submitAddCompany` (~3341) become
jurisdiction-driven. No framework, no client-side template name.

- `openAddCompany()` fetches `/api/entities/setup-options` once (cached), fills
  the country select (GB, US, DE, FR, IE, NL; GB preselected) and calls
  `applyJurisdiction()` on change.
- `applyJurisdiction()` fills: legal type options from the profile; framework
  options (a single option is still a visible select, not a hidden field);
  currency as a read-only input; fiscal year placeholder/inferred default;
  accounting basis select (accrual default, cash offered); and the
  tax-registration block per `tax_registration`:
  - `vat_number` (GB): VAT registered checkbox, VAT number, VAT scheme select.
  - `states` (US): a multi-select of the profile's states (label + rate shown),
    sending `setup.tax_registrations` as the selected state codes.
  - `vat_id` (EU): VAT ID text field, sent as `vat_number`.
- `submitAddCompany()` sends `jurisdiction`, `legal_type`, `framework`,
  `currency`, `fiscal_year_start`, `vat_registered`, `vat_number`, `vat_scheme`,
  `tax_system`, `accounting_basis`, and `setup` **without `template_name`**.
- The opening-balance label reads the profile's currency symbol (GBP £, USD $,
  EUR €) instead of the hard-coded `£`.
- On a 422 the message names the field and nothing is created; the modal stays
  open so the user can correct it.

## G. Tests

`api/tests/unit/`:

1. `test_jurisdiction_profiles.py` — profiles; unknown jurisdiction refused;
   per-jurisdiction legal types (GB rejects `llc`; US rejects `limited_company`;
   EU accepts only the two); frameworks (US rejects `uk-gaap`); currency (US
   rejects `GBP`); fiscal defaults; the resolution table above, **parametrised
   over every profile × legal_type × {registered, unregistered}**, asserting the
   resolved name exists in `CoaService.list_available_templates()`.
2. `test_coa_templates_us_eu.py` — the three files parse; the hard rules in E.
3. `test_entity_setup_options_route.py` — GET shape for GB/US/DE; US carries
   `states` with `OH`; GB does not carry `states`.
4. `test_entity_create_preflight.py` — the ordering fix: a create whose resolved
   template is missing returns **422 and writes no entity** (assert the service
   was not called / the session has no new entity); unknown jurisdiction 422;
   US + `GBP` 422; GB + `llc` 422; US + `states=["ZZ"]` 422 with no entity; a
   happy US create resolves `us_llc_accrual` and reports it in
   `resolved_template`.
5. `test_tax_registration_setup.py` — US `["OH"]` creates one row; repeat is
   idempotent; GB + VAT number creates the country-level row.

`chat-ui/tests/` must stay green (141). If any test pins the old modal markup or
`template_name`, update the test to the new behaviour and say so in the report —
do not weaken the assertion to "contains something".

## H. Explicitly out of scope

FX and rate tables; per-country EU charts and legal types beyond the two; OSS /
reverse charge; the tax engine (F63-4: `RATE_PERCENT`, VAT return, US returns);
report presentation and cash-basis reports (F63-5/6); invoice PDF identity
fields; Formance currency. Any of these appearing in the diff is a violation.

## Definition of done

- `pytest api` green, `pytest chat-ui` green, and the counts reported.
- Migration 037 applies and rolls back to 036 and re-applies (on the scratch
  database, not production).
- A GB, a US and an EU entity created through the **service layer** against a
  real Postgres, each with the resolved chart loaded; the US one with `["OH"]`
  producing exactly one registration row.
- `git diff --stat` contains nothing outside the files named here.


## Amendments during implementation (2026-11-29)

Two rows of this document were self-contradictory and the implementation chose
the rule over the row. Both were corrected here rather than silently accepted:

1. **`7100 Income Tax Expense` cannot exist.** Section E's own hard rule puts
   every code inside `CATEGORY_CODE_RANGES`, and `Expense` ends at 6999. The
   account is `6910`, name unchanged. The contract was wrong; the rule was right.
2. **`GB / other` has no chart.** The table sent it to `uk_other_{vat,no_vat}`,
   which is not one of the eight files and not one of the three charts section E
   commissions — so it would have resolved to a name that cannot load, the exact
   defect this phase removes. It falls back to the sole-trader charts, the same
   documented fallback an unregistered landlord already uses.
3. **`chat-ui/server.py` gained the `/api/entities/setup-options` proxy.** The
   UI reaches the API through that server; the route is public for the same
   reason `GET /entities` is.

The known gap the implementation leaves, and this iteration does **not** close:
`PATCH /entities/{id}` can still write an arbitrary `legal_type`, because the
database CHECK is gone and `EntityUpdate` has no jurisdiction to validate
against. Verification treats that as an open defect, not a pass — it is the
same class of failure as a rule that exists and nothing calls it.


## D.1 corrected during verification (2026-11-29)

This document said setup-options is "public (like `GET /`, Contract F23)". **`GET /`
was never public**: the entities router carried a router-level auth guard, so it
answered 401. The first fix removed that guard, which made setup-options public —
and silently made `GET /` public too. `GET /` returns `address_line1/2`, `city`,
`postcode`, `country`, `company_number`, `email`, `phone` and `vat_number` (F52),
on a host that is publicly reachable. That is a real widening, not a docstring
correction, and F23's claim about the list being public was never true on the
wire.

Corrected: `GET /setup-options` lives on its own `public_router` in
`routes/entities.py`, included **before** the entity router in `index.py` (so the
UUID-typed `GET /{entity_id}` cannot swallow the literal path), while the entity
router keeps `dependencies=_AUTH`. `GET /` therefore keeps the 401 it has always
returned. A test asserts all three: setup-options 200 without credentials, the
list 401 without credentials, the detail route 401 without credentials.

The lesson is the same one F63-3 was opened with: a guard that exists is not a
guard that is reachable, and removing one to satisfy a docstring is how a list
endpoint starts publishing a company's address to the internet.
