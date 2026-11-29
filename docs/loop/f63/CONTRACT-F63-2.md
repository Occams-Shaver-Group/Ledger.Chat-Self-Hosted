# CONTRACT F63-2 — tax jurisdictions seeded, and rate arithmetic in basis points

**Loop:** F63 Phase 0, iteration 2. **Repo:** `~/agentic-accounting-v3` at `085d40b`.

## Goal

Give the two tables from F63-1 real content and a lookup that resolves
"this company, this state, this locality" to a rate in **basis points**, with
integer arithmetic that can express 8.25% — which the current four-key
`RATE_PERCENT` map (`20%`, `5%`, `0%`, `exempt`) cannot.

## Boundaries — must NOT touch

- `api/src/services/vat_math.py`, `vat_service.py`, `mtd_service.py` — the UK
  VAT engine stays exactly as it is; the new code sits beside it.
- `validators/invoice.py`, `invoice_service.py`, routes, `chat-ui/`, charts.
- Do not add API routes in this iteration; this is a service + seed + tests.

## Interfaces (exact)

**`api/src/services/tax_rate_service.py`**

```python
def rate_bp(rate: float | None) -> int            # 0.0825 -> 825; None -> 0
def bp_percent(bp: int) -> Decimal                # 825 -> Decimal("8.25") for display
def tax_from_net(net_minor: int, bp: int) -> int  # floor(net * bp / 10000)
def tax_from_gross(gross_minor: int, bp: int) -> tuple[int, int]  # (net, tax), floor
async def find_rate(db, *, country: str, state: str | None = None,
                    locality: str | None = None,
                    label: str | None = None) -> TaxJurisdiction | None
    # raises AmbiguousTaxRate when the scope holds several rates and no label
    # was given — the UK has four country-level rows, and picking one would be
    # a guess (found on real Postgres: scalar_one_or_none raised)
    # most specific match wins: (country,state,locality) > (country,state,NULL) > (country,NULL,NULL)
def uk_label_to_bp(label: str | None) -> int | None
    # '20%'->2000, '5%'->500, '0%'->0, 'exempt'->0, anything else -> None
```

`find_rate` must never raise for "no rate": it returns `None`, and the caller
decides. It queries `tax_jurisdictions` with the coalesce rule the unique index
uses.

**`api/src/services/tax_jurisdiction_seed.py`**

```python
SEED: tuple[dict, ...]                 # country, state, locality, label, rate_bp, recoverable
async def seed_tax_jurisdictions(db) -> tuple[int, int]   # (inserted, already_present)
```

Idempotent: matching on `(country, COALESCE(state,''), COALESCE(locality,''))`,
re-running inserts nothing. Content:

| Country | State | Label | bp | Recoverable |
|---|---|---|---|---|
| GB | — | `20%` | 2000 | true |
| GB | — | `5%` | 500 | true |
| GB | — | `0%` | 0 | true |
| GB | — | `exempt` | 0 | false |
| US | OH | Ohio (state + local, blended) | 725 | false |
| US | CA | California (state + local, blended) | 875 | false |
| US | NY | New York (state + local, blended) | 850 | false |
| US | TX | Texas (state + local, blended) | 825 | false |
| US | FL | Florida (state + local, blended) | 700 | false |
| US | WA | Washington (state + local, blended) | 890 | false |
| DE | — | EU standard — Germany | 1900 | true |
| FR | — | EU standard — France | 2000 | true |
| IE | — | EU standard — Ireland | 2300 | true |
| NL | — | EU standard — Netherlands | 2100 | true |

Rates are **approximate blended defaults** and every label says so where it is
blended: this is a starting point a company can edit, not tax advice. Say that
in the module docstring.

## Success criteria (all testable)

1. `tax_from_net(100_00, 2000) == 2000` and `tax_from_net(100_00, 825) == 825`
   (8.25% is expressible; the old map returns 0 for it).
2. `tax_from_net` floors: `tax_from_net(1, 825) == 0`, `tax_from_net(121, 825) == 9`.
3. `tax_from_gross(net+tax) == (net, tax)` for a table of cases including
   `(10000, 2000)`, `(121, 825)`, `(1, 825)`.
4. `rate_bp(0.0825) == 825`, `rate_bp(0.2) == 2000`, `rate_bp(None) == 0`;
   `bp_percent(825) == Decimal("8.25")`.
5. `uk_label_to_bp` maps the four existing labels and returns `None` for `'19%'`.
6. Seeding twice inserts the same rows once: first call returns `(14, 0)`,
   second `(0, 14)`.
7. `find_rate` prefers the most specific row: with a GB country row and a
   US/OH row present, `find_rate(country="US", state="OH")` finds OH, and
   `find_rate(country="US")` returns `None`.
8. `find_rate` returns `None` (never raises) for an unknown country.
9. Both suites green: api baseline **1948 passed / 12 skipped**, chat-ui **141**.

Tests may mock the session for `find_rate`/seed; the arithmetic and label tests
are pure. Follow the repo's unit-test style in `api/tests/unit/test_entity_jurisdiction.py`.


## Amendment after the real-database check (same day)

Criteria 1-9 passed with mocked sessions, then the seed and the lookup were run
against a **scratch Postgres database** on thebrick: `alembic upgrade head`
applied 036 (rc 0), the seed inserted 14 rows once and 0 on the second run, and
`find_rate(country="GB")` raised `MultipleResultsFound` — a genuine design gap
the mocks could not show, because the UK legitimately holds four rates at the
same scope.

Fixed, with criterion 10 added: `find_rate` takes `label` and refuses an
ambiguous scope with `AmbiguousTaxRate` instead of letting SQLAlchemy raise.
Verified on the same scratch database: `GB`/`20%` -> 2000 bp, `US`/`OH` -> 725,
`US` alone -> `None`, `GB` alone -> refused, `tax_from_net(10000, 825)` -> 825.

The same run also forced a correction to F63-1: its unique index was
`(country, COALESCE(state), COALESCE(locality))`, which permits **one** rate per
city — the UK seed proved that wrong. The key now ends in `label`. 036 had never
been deployed, so it was amended rather than stacked under a 037.
