# CONTRACT F63-1 — jurisdiction, tax system, accounting basis, and the tax tables

**Loop:** F63 Phase 0, iteration 1. **Repo:** `~/agentic-accounting-v3` at
`d308b1c`. **Plan:** [`docs/reviews/multi-jurisdiction-gap-2026-11-29.md`](../reviews/multi-jurisdiction-gap-2026-11-29.md).

## Goal

Give an entity a **jurisdiction** (GB/US/EU country), a **tax system**
(`vat`/`sales_tax`/`none`), an **accounting basis** (`accrual`/`cash`), allow
`us-gaap` as a framework, and create the two tax tables a state-and-local sales
tax needs — without changing any existing behaviour for a UK company.

## Why now

Today `us-gaap` is rejected by a database CHECK, and nothing can express "this
company collects sales tax in Ohio". Everything later in F63 (setup, tax
engine, report presentation) reads these fields, so they must exist and be
backfilled before anything else is built.

## Boundaries — must NOT touch

- `api/src/services/vat_math.py`, `vat_service.py`, `mtd_service.py`, the VAT
  9-box return, MTD routes: Phase 2.
- `api/src/validators/invoice.py` rate regex and `invoice_service._calculate_vat`:
  Phase 2.
- `chat-ui/` at all: Phase 1. The form stays UK-only in this iteration.
- Invoice numbering, approval gate, posting paths, Formance postings: untouched.
- No FX, no rates, no conversion.
- No chart-of-accounts templates (Phase 1).

## Interfaces (exact)

Migration **`036_jurisdiction_and_tax`** (`down_revision = "035"`), following the
style of `035_bug_reports.py`:

```
entities
  + jurisdiction        CHAR(2)      NOT NULL DEFAULT 'GB'      -- ISO 3166-1 alpha-2
  + tax_system          VARCHAR(16)  NOT NULL DEFAULT 'vat'     -- vat|sales_tax|none
  + accounting_basis    VARCHAR(8)   NOT NULL DEFAULT 'accrual' -- accrual|cash
  framework CHECK dropped and recreated to allow: uk-gaap|ifrs|us-gaap

tax_jurisdictions
  id            uuid pk default gen_random_uuid()
  country       CHAR(2)      NOT NULL
  state         VARCHAR(8)   NULL          -- e.g. 'OH'; NULL for a country-level rate
  locality      VARCHAR(64)  NULL          -- e.g. 'Columbus'
  label         VARCHAR(120) NOT NULL      -- 'Ohio state + local (blended)'
  rate_bp       INTEGER      NOT NULL      -- basis points: 2000 = 20%, 825 = 8.25%
  recoverable   BOOLEAN      NOT NULL DEFAULT false
  created_at    timestamptz  NOT NULL default now()
  UNIQUE (country, state, locality)

entity_tax_registrations
  id                uuid pk default gen_random_uuid()
  entity_id         uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE
  tax_jurisdiction_id uuid NOT NULL REFERENCES tax_jurisdictions(id) ON DELETE RESTRICT
  registration_number VARCHAR(64) NULL
  is_active         BOOLEAN NOT NULL DEFAULT true
  created_at        timestamptz NOT NULL default now()
  UNIQUE (entity_id, tax_jurisdiction_id)
```

Backfill: existing rows get `GB` / `vat` / `accrual`. The migration must be
safe on a table with rows.

Python surface:

- `api/src/models/entity.py`: `VALID_FRAMEWORKS = ("uk-gaap", "ifrs", "us-gaap")`,
  `VALID_TAX_SYSTEMS`, `VALID_ACCOUNTING_BASES`, new mapped columns, CHECKs.
- `api/src/models/tax.py` (new): `TaxJurisdiction`, `EntityTaxRegistration`.
- `api/src/validators/entity.py`: the three fields on Create/Update/Response,
  validated against the allowed values (422, not a 500 from the database).
- `api/src/services/entity_service.py`: pass-through on create and update.
  **Updating `country` must no longer force "United Kingdom"**; it stays free
  text for the printed address. `jurisdiction` is the new scoping field.
- `api/src/models/__init__.py`: export the two models.

## Success criteria (all testable)

1. `alembic upgrade head` from 035 creates both tables and backfills an
   existing entity to `GB`/`vat`/`accrual`; `downgrade` returns to 035 cleanly.
2. Creating an entity with `framework="us-gaap"` succeeds and round-trips.
3. Creating an entity with `framework="frs-102"` is a **validated 422**, not a
   500 from the CHECK constraint.
4. Omitting the three new fields yields `GB`/`vat`/`accrual` — an existing
   client keeps working unchanged.
5. `jurisdiction` must be a 2-letter code; an invalid one is a 422.
6. `tax_jurisdictions` refuses a duplicate `(country, state, locality)`.
7. Deleting a `tax_jurisdictions` row that a registration references is
   refused (RESTRICT); deleting an entity removes its registrations (CASCADE).
8. Both suites green: `cd api && ./.venv/bin/python -m pytest -q` (1923 passed
   / 12 skipped baseline, plus the new tests) and
   `cd chat-ui && ../api/.venv/bin/python -m pytest -q tests` (141).
9. No file outside the boundary list is modified.

## Notes for the implementer

- The database is PostgreSQL; tests mock the session, so model/validator tests
  carry the contract and **a migration smoke test** (if the repo has a pattern
  for one) is welcome but not required.
- Follow `035_bug_reports.py` for migration style: docstring explaining why,
  `op.create_table`, named indexes, a real `downgrade`.
- Do not "fix" the UK defaults; adding them as defaults is the point — a UK
  company created by an old client must behave exactly as before.
