# CONTRACT F-MA-01 — opening-item model and posting service

Feature workspace: `docs/loop/mode-a-cutover/` in the product repo.
Implementation repo: `/Users/johnpellew/Projects/ledger-chat-self-hosted`
Branch: `feat/mode-a-cutover` (base `3728249`).

## Goal

Add the migration-only `migration_batches` and `opening_items` tables and a
service that records one opening item and posts its clearing journal, for
AR invoice/credit, AP bill/credit and bank withdrawal/deposit — without ever
posting Revenue or VAT.

This is the first slice of the Mode A cutover. It does not add a route, MCP
tool, report change or batch atomicity; those are F-MA-02..F-MA-04.

## Boundaries — must NOT touch

- `api/src/services/invoice_service.py`, `api/src/services/report_service.py`,
  `api/src/services/transaction_service.py` (except importing it), the MCP
  registry/executor, `api/src/index.py`, or any frontend file.
- No `api/src/routes/migration.py`, no `api/src/skills/` change, no
  `backlog/` change, no `docs/` change outside this feature workspace.
- No Revenue or VAT posting. No historical replay. No `migration_mode`.
- Do not modify existing migrations 001–048.

Co-break fix permitted (test-only): adding `transactions.migration_batch_id`
required adding the column to the hand-written SQLite `transactions` DDL in
the existing test files. A one-line `migration_batch_id CHAR(36),` insertion
inside those DDL blocks is allowed; no other change to those test files.

Allowed files (create or edit only these):

| File | Purpose |
|---|---|
| `api/src/models/migration.py` | `MigrationBatch`, `OpeningItem` |
| `api/src/models/__init__.py` | import/export the new models |
| `api/src/models/transaction.py` | add `migration_batch_id` column/relationship only |
| `api/alembic/versions/049_migration_opening_items.py` | schema |
| `api/src/validators/migration.py` | Pydantic inputs |
| `api/src/services/opening_item_service.py` | batch + item posting |
| `api/tests/unit/test_opening_item_rules.py` | pure posting-rule tests |
| `api/tests/integration/test_opening_items_pg.py` | real-Postgres tests |

## Data model

Follow the existing model style (`Mapped[...]`, `mapped_column`, server
defaults, check constraints, `postgresql.UUID(as_uuid=True)`,
`gen_random_uuid()`). Use `Integer` for pence like `Posting`.

### `migration_batches`

| Column | Type | Rules |
|---|---|---|
| `id` | UUID | PK, `gen_random_uuid()` |
| `entity_id` | UUID | FK `entities.id` ON DELETE RESTRICT, NOT NULL |
| `status` | String(10) | NOT NULL default `staged`; CHECK in (`staged`,`posted`,`reversed`,`failed`) |
| `source_platform` | String(30) | NOT NULL |
| `cutover_date` | Date | NOT NULL |
| `currency` | String(3) | NOT NULL |
| `tax_basis` | String(10) | NULL; CHECK in (`accrual`,`cash`) |
| `manifest_hash` | String(64) | NULL |
| `freeze_proof_hash` | String(64) | NULL |
| `approval_name` | String(255) | NULL |
| `approval_at` | DateTime(tz) | NULL |
| `approval_scope` | Text | NULL |
| `approval_hash` | String(64) | NULL |
| `clearing_account_id` | UUID | FK `accounts.id` ON DELETE RESTRICT, NOT NULL |
| `counts` | JSON | NULL |
| `idempotency_key` | UUID | NOT NULL, UNIQUE |
| `created_at` / `updated_at` | DateTime(tz) | NOT NULL, server default `now()`; `updated_at` onupdate |

### `opening_items`

| Column | Type | Rules |
|---|---|---|
| `id` | UUID | PK, `gen_random_uuid()` |
| `entity_id` | UUID | FK `entities.id` ON DELETE RESTRICT, NOT NULL |
| `batch_id` | UUID | FK `migration_batches.id` ON DELETE CASCADE, NOT NULL |
| `kind` | String(20) | NOT NULL; CHECK in (`ar_invoice`,`ar_credit`,`ap_bill`,`ap_credit`,`bank_withdrawal`,`bank_deposit`) |
| `source_system` | String(30) | NOT NULL |
| `external_id` | String(128) | NOT NULL |
| `contact_id` | UUID | FK `contacts.id` ON DELETE RESTRICT, NULL |
| `document_reference` | String(64) | NULL |
| `issue_date` | Date | NOT NULL |
| `due_date` | Date | NULL |
| `currency` | String(3) | NOT NULL |
| `exchange_rate_e8` | BigInteger | NULL |
| `amount_minor` | Integer | NOT NULL; CHECK > 0 |
| `base_amount_minor` | Integer | NOT NULL; CHECK > 0 |
| `outstanding_minor` | Integer | NOT NULL; CHECK >= 0 |
| `tax_code` | String(32) | NULL |
| `tax_amount_minor` | Integer | NULL; CHECK >= 0 |
| `tax_basis` | String(10) | NULL; CHECK in (`accrual`,`cash`) |
| `bank_account_id` | UUID | FK `accounts.id` ON DELETE RESTRICT, NULL |
| `transaction_id` | UUID | FK `transactions.id` ON DELETE SET NULL, NULL |
| `status` | String(10) | NOT NULL default `open`; CHECK in (`open`,`settled`,`void`) |
| `created_at` / `updated_at` | DateTime(tz) | NOT NULL, server default `now()`; `updated_at` onupdate |

Constraints/indexes:

- `UNIQUE (entity_id, source_system, external_id)`.
- `INDEX (entity_id, kind, due_date)`, `INDEX (entity_id, contact_id)`,
  `INDEX (batch_id)`.
- `transactions.migration_batch_id` UUID FK `migration_batches.id` ON DELETE
  SET NULL, NULL, indexed. Add the `Transaction` model column.

Migration `049` revises `048`; upgrade creates `migration_batches`, then
`opening_items`, then adds `transactions.migration_batch_id` and its index.
Downgrade is the reverse. The migration must run on the scratch Postgres.

## Posting rules

`OpeningItemService.postings_for(kind, amount_minor, *, ar_account_id,
ap_account_id, clearing_account_id, bank_account_id)` returns two
`PostingCreate` legs:

| Kind | Debit | Credit |
|---|---|---|
| `ar_invoice` | 1100 AR control | clearing |
| `ar_credit` | clearing | 1100 AR control |
| `ap_bill` | clearing | 2000 AP control |
| `ap_credit` | 2000 AP control | clearing |
| `bank_withdrawal` | clearing | bank account |
| `bank_deposit` | bank account | clearing |

- Amount is the **base-currency gross** (`base_amount_minor`).
- No VATLine, no Revenue account, no Expense account.
- AR/AP control codes: `1100` / `2000`. Clearing code comes from the batch
  input (default `3200`). Bank code comes from the item input.
- Resolve every account with `CoaService.get_account_by_code(db, code,
  entity_id=batch.entity_id)`. Missing, inactive, or wrong-entity is a typed
  `OpeningItemError("account_missing", ...)`.
- Clearing must exist and be `category == "Equity"`; AR `1100` must be
  `Asset`; AP `2000` must be `Liability`. Refuse otherwise.

## Service interface

`api/src/services/opening_item_service.py`:

```python
class OpeningItemError(Exception):
    status_code: int = 422
    error_type: str = "opening_item_invalid"

class OpeningItemService:
    @staticmethod
    async def create_batch(db, data: MigrationBatchCreate) -> MigrationBatch
    @staticmethod
    async def post_item(db, batch: MigrationBatch, data: OpeningItemCreate,
                        user_id: uuid.UUID | None = None) -> OpeningItem
    @staticmethod
    def postings_for(kind, amount_minor, *, ar_account_id, ap_account_id,
                     clearing_account_id, bank_account_id) -> list[PostingCreate]
    @staticmethod
    def base_amount(amount_minor, currency, batch_currency,
                    exchange_rate) -> tuple[int, int | None]
```

`create_batch`:

- Resolve the clearing account by code and entity; validate Equity.
- Create a `MigrationBatch(status="staged")`, `db.add`, `db.flush`; return it.
  Do not commit in `create_batch` (the caller/tests commit).
- The `idempotency_key` is required; a duplicate is a typed error.

`post_item`:

1. Validate the input (below).
2. Read the batch's clearing account; resolve AR/AP/bank accounts.
3. Compute `base_amount_minor` and `exchange_rate_e8`.
4. Build a `TransactionCreate`:
   - `description = f"MIG-{kind.upper()}-{external_id}"` (trim to a sensible
     length; keep the external id in the opening item).
   - `contact_id`, `document_reference`, `effective_date=issue_date`,
     `currency=batch.currency` (base; the journal is base), `postings`.
   - `idempotency_key = uuid.uuid5(uuid.NAMESPACE_URL,
     f"{batch.id}:{kind}:{external_id}")`.
5. `TransactionService.create_transaction(db, tx_data,
   entity_id=batch.entity_id)`.
6. `ensure_approved(db, tx.id, user_id)`; if it raises
   `ApprovalRequiredError`, leave the transaction draft and raise
   `OpeningItemError("approval_required", ...)` with the transaction id.
7. `TransactionService.post_transaction(db, tx.id,
   entity_id=batch.entity_id)`.
8. Create the `OpeningItem` row with `transaction_id`, `batch_id`,
   `status="open"`, `outstanding_minor=base_amount_minor`; `db.add`,
   `db.commit`, `db.refresh`; return it.

Idempotency: the deterministic `idempotency_key` means a retry hits
`IdempotencyConflictError`; catch it and return the existing item if it
matches this batch/kind/external id, otherwise raise a typed error.

## Input validation

`MigrationBatchCreate`: `entity_id`, `source_platform`, `cutover_date`,
`currency` (3 uppercase), `clearing_account_code` default `"3200"`,
`idempotency_key`, optional `tax_basis` / hashes.

`OpeningItemCreate`:

- `kind` enum; `source_system`; `external_id`; `issue_date`;
  `amount_minor > 0`; `currency` (3 uppercase).
- AR/AP: `contact_id` required, `document_reference` required,
  `due_date` required, `tax_code` required, `tax_amount_minor` required
  (0 allowed), `tax_basis` required or inherited from the batch.
- Bank: `bank_account_code` required; contact/doc/due/tax optional.
- If `currency != batch.currency`: `exchange_rate` is required and > 0;
  base = `Decimal(amount) * rate`, quantized to 1 with `ROUND_HALF_UP`;
  `exchange_rate_e8 = int(rate * 100_000_000)`. If same currency: base =
  amount; rate must be absent or 1.
- `entity_id` comes from the batch; a mismatched entity is a typed error.
- Reject an `external_id` duplicate with a typed `duplicate` error; do not
  silently return a different item.

## Tests

`api/tests/unit/test_opening_item_rules.py` — no DB:

- `postings_for` for all six kinds: two legs, balanced, correct side.
- `base_amount`: same currency; foreign rate 0.85; rounding half-up;
  missing/zero rate refused.

`api/tests/integration/test_opening_items_pg.py` — real Postgres, following
the `test_cash_basis_pg.py` pattern:

- Skip unless `MODE_A_TEST_DATABASE_URL` is set.
- Seed user, entity, accounts `1100` (Asset/CurrentAsset), `2000`
  (Liability/CurrentLiability), `3200` (Equity/Equity), `1200` (Asset/Bank),
  and one contact. Use the scratch DB; delete the rows the test writes.
- Create a batch; post each of the six kinds; assert:
  - transaction `status == "posted"`, two postings, balanced;
  - the AR/AP/bank/clearing legs match the table above;
  - no `VATLine` rows and no Revenue/Expense account postings;
  - `OpeningItem.transaction_id` is set and `outstanding_minor` equals
    `base_amount_minor`;
  - tax/currency/rate metadata is stored.
- Assert refusals: missing contact/doc/due/tax for AR/AP; missing bank for
  bank kinds; missing/inactive/wrong-category accounts; duplicate
  `external_id`; duplicate batch idempotency key; entity mismatch.
- Assert foreign currency: `currency="EUR"`, `exchange_rate="0.85"`,
  `amount_minor=10000` -> `base_amount_minor=8500`,
  `exchange_rate_e8=85000000`.

Run:

```sh
cd api
. .venv/bin/activate
DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" alembic upgrade head
MODE_A_TEST_DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" \
  python -m pytest tests/unit/test_opening_item_rules.py \
  tests/integration/test_opening_items_pg.py -q
python -m pytest tests/unit/test_approval_gate.py tests/integration/test_bank_import.py -q
```

## Acceptance criteria

1. Migration `049` upgrades and downgrades cleanly on the scratch Postgres.
2. Six kinds post the correct two-leg journal; every journal balances.
3. No Revenue or VAT posting; no `VATLine`; no Expense posting.
4. Opening-item metadata (contact, document, dates, currency/rate, tax,
   base/outstanding) is stored; uniqueness holds.
5. Refusals are typed and tested.
6. The two test commands pass; existing approval/bank tests still pass.
7. `git diff --stat` shows only the allowed files (plus this contract's
   feature workspace if the generator touches it).
8. No route, MCP, report or frontend change.

## Notes for the generator

- Read `api/src/models/transaction.py`, `api/src/services/transaction_service.py`,
  `api/src/services/coa_service.py`, `api/src/validators/transaction.py`,
  `api/alembic/versions/048_sandbox_redemptions.py` and
  `api/tests/integration/test_cash_basis_pg.py` before writing.
- Use `from __future__ import annotations`; follow the repo's 100-column style.
- Do not use floats for money. Use `Decimal` only for the FX conversion.
- Do not commit; leave the working tree for the verifier.
- Report the exact test commands and their output in the structured result.
