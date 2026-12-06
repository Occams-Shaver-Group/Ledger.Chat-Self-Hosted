# CONTRACT F-MA-02 — AR/AP ageing and cutover verification

Feature workspace: `docs/loop/mode-a-cutover/` in the product repo.
Implementation repo: `/Users/johnpellew/Projects/ledger-chat-self-hosted`
Branch: `feat/mode-a-cutover` (F-MA-01 committed at `c980376`).

## Goal

Make the F-MA-01 opening items visible in the AR and AP ageing reports, and
add a verify service that proves the cutover from the batch's own postings:
target TB, AR parity, AP parity, clearing zero and bank identity.

No schema change. No route, MCP tool or frontend change. F-MA-03 owns the
atomic commit that stamps the opening TB journal; F-MA-02 must work with any
transaction already stamped `migration_batch_id`.

## Boundaries — must NOT touch

- `api/src/services/opening_item_service.py`, the models, migration 049, or
  the MCP registry/executor.
- `api/src/routes/`, `chat-ui/`, `gateway/`, `docs/` outside this feature
  workspace.
- Existing report behaviour for non-migration invoices/bills must stay the
  same; the full suite is the guard.

Allowed files (create or edit only these):

| File | Purpose |
|---|---|
| `api/src/validators/report.py` | extend `AgedARLine` / `AgedAPLine` |
| `api/src/validators/migration.py` | add `MigrationVerifyReport` |
| `api/src/services/report_service.py` | `run_ar_aging`, `run_ap_aging` only |
| `api/src/services/migration_verify_service.py` | new verify service |
| `api/tests/integration/test_opening_items_aging_pg.py` | real-Postgres tests |
| `api/tests/unit/test_aging_signs.py` | optional pure sign/bucket tests |
| `docs/loop/mode-a-cutover/CONTRACT-F-MA-02.md` | this contract |

## Ageing changes

### Shared rules

- Opening items are scoped to the report's `entity_id`; `status == "open"`.
- AR/AP opening lines use `due_date` for `days_overdue` and the bucket.
  Legacy AP bills have no due date; use `effective_date` as their due date.
- A credit reduces the total: `ar_credit` / `ap_credit` lines carry a
  **negative** `outstanding`. Do not treat an AP credit as a payment.
- Do not double count: the AP ageing's legacy query must exclude transactions
  with `Transaction.migration_batch_id IS NOT NULL`; the opening AP items are
  the only representation of those batch journals. AR ageing reads invoices
  and opening items, which do not overlap.

### `AgedARLine` (backward-compatible)

Add:

```python
source: str = "invoice"                 # invoice | opening_item
opening_item_id: Optional[uuid.UUID] = None
```

Make `invoice_id: Optional[uuid.UUID] = None` (an opening item has no
invoice). Keep `invoice_reference`, `contact_name`, `due_date`,
`days_overdue`, `bucket`, `outstanding`.

`run_ar_aging` adds one line per open `ar_invoice` / `ar_credit`:

- `source="opening_item"`, `opening_item_id=item.id`, `invoice_id=None`
- `invoice_reference=item.document_reference`
- `contact_name` from the item's contact
- `due_date=item.due_date`
- `outstanding=item.outstanding_minor` for `ar_invoice`;
  `-item.outstanding_minor` for `ar_credit`
- same bucket calculation as invoices.

### `AgedAPLine` (backward-compatible)

Add:

```python
source: str = "transaction"             # transaction | opening_item
opening_item_id: Optional[uuid.UUID] = None
contact_name: Optional[str] = None
due_date: Optional[date] = None
```

Keep `transaction_id`, `transaction_reference`, `account_name`,
`effective_date`, `days_overdue`, `bucket`, `outstanding`.

`run_ap_aging`:

- Legacy query: add `Transaction.migration_batch_id.is_(None)` to the
  transaction filter. Keep the existing 2000-credit/FIFO-payment behaviour.
- Legacy lines: `source="transaction"`, `contact_name` from
  `Transaction.contact_id` (join/load), `due_date=effective_date`.
- Opening lines: `source="opening_item"`, `opening_item_id=item.id`,
  `transaction_id=item.transaction_id`, `transaction_reference` from the
  linked transaction's reference (or `MIG-{kind}-{external_id}`),
  `account_name="Trade Creditors"`, `effective_date=item.issue_date`,
  `due_date=item.due_date`, `contact_name` from the item's contact,
  `outstanding=item.outstanding_minor` for `ap_bill`;
  `-item.outstanding_minor` for `ap_credit`.
- `days_overdue` and bucket use `due_date`.

## Verify service

`api/src/services/migration_verify_service.py`:

```python
class MigrationVerifyService:
    @staticmethod
    async def verify(
        db,
        batch: MigrationBatch,
        *,
        statement_balances: Optional[dict[str, int]] = None,
    ) -> MigrationVerifyReport
```

Definitions (all amounts integer pence; batch-scoped unless stated):

- `target_tb`: `ReportService.run_tb` for the entity as at
  `batch.cutover_date` (`start_date=date(1900, 1, 1)`); the full target TB.
- `ar_control_balance`: `debit - credit` on account `1100` across the batch's
  **posted** transactions (`Transaction.migration_batch_id == batch.id`).
- `ar_opening_net`: `sum(ar_invoice outstanding) - sum(ar_credit outstanding)`
  for the batch's open items.
- `ar_parity = ar_control_balance - ar_opening_net`.
- `ap_control_balance`: `credit - debit` on account `2000` across the batch's
  posted transactions.
- `ap_opening_net`: `sum(ap_bill) - sum(ap_credit)`.
- `ap_parity = ap_control_balance - ap_opening_net`.
- `clearing_balance`: `debit - credit` on the batch's clearing account across
  the batch's posted transactions; must be `0`.
- Bank, when `statement_balances` is supplied (keyed by COA code):
  - `bank_book_balance` per code = `debit - credit` on that account across
    the batch's posted transactions.
  - `deposits = sum(bank_deposit)`, `withdrawals = sum(bank_withdrawal)` for
    that code.
  - `bank_identity = sum(book - (statement + deposits - withdrawals))` over
    the supplied codes; must be `0`.
  - When not supplied: `bank_identity=None` and bank is not part of `ok`.
- `variance = abs(ar_parity) + abs(ap_parity) + abs(clearing_balance) +
  (abs(bank_identity) if bank_identity is not None else 0)`.
- `ok = variance == 0`.

`MigrationVerifyReport` fields:

```python
batch_id: uuid.UUID
entity_id: uuid.UUID
as_of_date: date
target_tb: TrialBalanceReport
ar_control_balance: int
ar_opening_net: int
ar_parity: int
ap_control_balance: int
ap_opening_net: int
ap_parity: int
clearing_balance: int
bank_book_balance: Optional[int]
bank_uncleared_net: Optional[int]
bank_identity: Optional[int]
variance: int
ok: bool
```

## Tests

`api/tests/integration/test_opening_items_aging_pg.py` — real Postgres,
following `test_cash_basis_pg.py`; skip unless `MODE_A_TEST_DATABASE_URL`
is set. Use the scratch DB; clean up the rows the test writes.

1. **Worked example** (the eBook's numbers). Seed user, entity, accounts
   `1100` (Asset/CurrentAsset), `2000` (Liability/CurrentLiability), `3200`
   (Equity/Equity), `1200` (Asset/Bank), `4000` (Revenue), `5000` (Expense),
   `3000` (Equity), and a contact.
   - Post the opening TB journal stamped with the batch:
     DR bank 1,120,000; DR clearing 450,000; CR clearing 200,000;
     CR clearing 120,000; CR retained earnings 1,250,000 (balance to
     1,570,000 each side).
   - Post opening items: AR invoice 500,000; AR credit 50,000; AP bill
     200,000; bank withdrawal 120,000.
   - `run_ar_aging` as at T0+30: two opening lines, 500,000 and -50,000,
     total 450,000; `source="opening_item"`; contact and due date present.
   - `run_ap_aging`: one opening line, 200,000; `source="opening_item"`;
     contact and due date present.
   - `verify(statement_balances={"1200": 1_120_000})`: AR parity 0,
     AP parity 0, clearing 0, bank identity 0, `ok=True`.
2. **No double count + legacy union.** Add a legacy invoice (status `sent`,
   total 100,000) and a legacy 2000 bill transaction (`migration_batch_id`
   NULL, DR expense / CR 2000, 80,000). Re-run both reports:
   - AR includes the legacy invoice and the opening lines; total 550,000.
   - AP includes the legacy bill and the opening bill; total 280,000.
   - The batch-stamped AP journal is not counted twice.
3. **Residual fails.** Omit the bank withdrawal (or change one opening
   amount): clearing and bank identity are non-zero; `ok=False`;
   `variance > 0`.
4. **Credit sign.** An `ap_credit` line is negative and does not reduce the
   2000 payments pool.

Run:

```sh
cd api
. .venv/bin/activate
DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" alembic upgrade head
MODE_A_TEST_DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" \
  python -m pytest tests/integration/test_opening_items_aging_pg.py -q
python -m pytest tests/unit/test_opening_item_rules.py tests/integration/test_opening_items_pg.py \
  tests/unit/test_report_service.py tests/unit/test_report_basis.py -q
```

## Acceptance criteria

1. AR ageing includes open AR items with `source`, contact, due date and the
   correct positive/negative outstanding; existing invoice lines unchanged.
2. AP ageing includes open AP items with `source`, contact, due date and the
   correct sign; legacy 2000 bills are unchanged; batch journals are excluded
   so nothing is double counted.
3. `MigrationVerifyService.verify` returns the target TB and zero AR parity,
   AP parity, clearing and bank identity for the worked example; `ok=True`.
4. A residual makes `ok=False` with a positive `variance`.
5. No schema change, no route/MCP/frontend change.
6. The feature tests pass; the specified regression report tests pass; the
   full suite has no new failures versus the 25-failure baseline.

## Notes for the generator

- Read `api/src/services/report_service.py` (both ageing methods and
  `run_tb`), `api/src/validators/report.py`, `api/src/models/invoice.py`,
  `api/src/models/bank_account.py`, `api/src/models/migration.py`,
  `api/src/services/opening_item_service.py` and
  `api/tests/integration/test_cash_basis_pg.py` before writing.
- Use the same `selectinload` patterns as the existing methods.
- Do not change the invoice/bill posting logic.
- Do not commit; leave the working tree for the verifier.
