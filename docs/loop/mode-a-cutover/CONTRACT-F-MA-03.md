# CONTRACT F-MA-03 — atomic batch commit, rollback and clearing lock

Feature workspace: `docs/loop/mode-a-cutover/` in the product repo.
Implementation repo: `/Users/johnpellew/Projects/ledger-chat-self-hosted`
Branch: `feat/mode-a-cutover` (F-MA-02 committed at `db047d8`).

## Goal

Commit a whole Mode A cutover — opening TB, opening items and future-dated
schedule journals — in **one database transaction**, with a named approval, a
freeze-proof hash, a batch ID, a verify result, a rollback and a clearing
lock. If any part fails, nothing posts.

This closes the eBook's Chapter 7 stop rule: the target can now commit one
atomic batch.

## Boundaries — must NOT touch

- The F-MA-01 posting rules or the F-MA-02 verify definitions, except the
  two flags and the reversed-status inclusion named below.
- Invoice/bill posting, the MCP registry/executor (F-MA-04), `chat-ui/`,
  `gateway/`, frontend, or docs outside this feature workspace.
- Existing default behaviour of every changed service method. A caller that
  does not pass the new flags must behave exactly as before.

Allowed files:

| File | Purpose |
|---|---|
| `api/src/services/transaction_service.py` | add `commit`/`mirror` flags to create/post/reverse only |
| `api/src/services/opening_item_service.py` | add `commit`/`skip_approval` flags |
| `api/src/services/migration_batch_service.py` | new atomic commit/rollback |
| `api/src/services/migration_verify_service.py` | include `reversed` in the batch-scoped sums |
| `api/src/validators/migration.py` | request/response models |
| `api/src/models/migration.py` | `posted_at`, `reversed_at`, `rollback_reason` |
| `api/alembic/versions/050_migration_batch_timestamps.py` | add those three columns |
| `api/src/routes/migration.py` | commit and rollback routes |
| `api/src/index.py` | register the migration router with `_AUTH` |
| `api/tests/integration/test_migration_commit_pg.py` | real-Postgres tests |
| `api/tests/unit/test_migration_batch_rules.py` | optional pure validation tests |
| `docs/loop/mode-a-cutover/CONTRACT-F-MA-03.md` | this contract |

## Transaction-service refactor

Current methods commit internally:

- `create_transaction` commits at the end and refreshes.
- `post_transaction` commits, refreshes, then mirrors to Formance.
- `reverse_transaction` commits and mirrors.

Add keyword-only flags with **defaults preserving today's behaviour**:

```python
create_transaction(..., commit: bool = True)
post_transaction(..., commit: bool = True, mirror: bool = True)
reverse_transaction(..., commit: bool = True, mirror: bool = True)
```

- `commit=False`: use `flush()` only; do not `db.commit()`, do not refresh.
  The caller owns the single commit.
- `mirror=False`: skip `_post_to_formance`; the batch service mirrors after
  the batch commits, best-effort. Mirroring is outside the atomic DB unit.
- `reverse_transaction` must let the caller stamp the reversing transaction:
  accept `migration_batch_id: Optional[uuid.UUID] = None` and set it on the
  reversing row, or return the row so the caller sets it before the commit.
- Default calls must remain byte-for-byte behaviourally identical. The full
  suite (25 pre-existing failures) is the regression guard.

`OpeningItemService.post_item` gains:

```python
post_item(..., commit: bool = True, skip_approval: bool = False)
```

- `commit=False`: create/flush the item, do not commit or refresh.
- `skip_approval=True`: the batch approval is the control; do not call
  `ensure_approved` per item.
- Defaults preserve F-MA-01.

## Schema (migration 050, revises 049)

Add to `migration_batches`:

- `posted_at` DateTime(tz) NULL
- `reversed_at` DateTime(tz) NULL
- `rollback_reason` Text NULL

Model fields match. Downgrade drops the three columns.

## Commit request

`POST /api/v1/migration/batches/{batch_id}/commit`

```json
{
  "opening_tb": {
    "description": "MIG-TB-001",
    "effective_date": "2026-06-30",
    "postings": [
      {"account_code": "1200", "debit_amount": 1120000},
      {"account_code": "3200", "credit_amount": 120000},
      {"account_code": "3200", "debit_amount": 450000},
      {"account_code": "3200", "credit_amount": 200000},
      {"account_code": "3000", "credit_amount": 1250000}
    ]
  },
  "opening_items": [ ... OpeningItemCreate ... ],
  "schedules": [
    {"description": "Depreciation 07/2026", "effective_date": "2026-07-31",
     "postings": [{"account_code": "5000", "debit_amount": 10000},
                  {"account_code": "1500", "credit_amount": 10000}]}
  ],
  "approval": {"name": "A. Accountant", "at": "2026-06-30T17:00:00Z",
               "scope": "entity + batch hash", "hash": "<64 hex>"},
  "freeze_proof_hash": "<64 hex>",
  "statement_balances": {"1200": 1120000}
}
```

Validation:

- Batch status `staged` (or `failed` for a retry); `posted` returns the
  existing result; `reversed` is refused.
- Approval `name`, `scope`, `hash` non-empty; `hash` and `freeze_proof_hash`
  64 lowercase hex.
- `opening_tb.effective_date == batch.cutover_date`; at least two postings;
  balanced; every account exists, active and entity-owned; **no posting to
  AR control `1100` or AP control `2000`** (the TB routes those to clearing).
- Opening items: `issue_date <= cutover_date`; the F-MA-01 validation rules
  apply; bank kinds require a bank account.
- Schedules: `effective_date > cutover_date`; balanced; active accounts.
- At most one entity; the batch already fixes it.
- The clearing account is active at the start.

## Commit behaviour

One database transaction:

1. Load the batch `FOR UPDATE`; check status.
2. Resolve accounts by code; build `PostingCreate` legs.
3. Create and post the opening TB with `commit=False, mirror=False`; set
   `migration_batch_id=batch.id`.
4. For each opening item, call `OpeningItemService.post_item(...,
   commit=False, skip_approval=True)`; it stamps the item journal.
5. For each schedule, create/post with `commit=False, mirror=False`; set
   `migration_batch_id=batch.id`.
6. Set batch `status="posted"`, approval fields, `freeze_proof_hash`,
   `posted_at`, `counts` (tb_lines, ar_items, ap_items, bank_items,
   schedules).
7. Deactivate the clearing account (`is_active=False`). The existing
   `TransactionService._validate_accounts` already refuses an inactive
   account, so this is a real lock, not a UI flag.
8. `await db.commit()` — the only commit.
9. After commit, mirror each transaction best-effort and return
   `MigrationCommitResult` with the `MigrationVerifyService.verify` result
   (pass `statement_balances` through).

Failure: `await db.rollback()`; reload the batch, set `status="failed"` and
commit that separately; re-raise a typed `MigrationBatchError`. No partial
ledger rows may remain. If the failure happens after the single commit, the
batch is already posted; do not mark it failed.

Idempotency: a posted batch returns the same result without posting again.
A failed batch may be retried with the same payload; deterministic
transaction idempotency keys make the retry safe. A reversed batch is
refused.

## Rollback

`POST /api/v1/migration/batches/{batch_id}/rollback`

```json
{"reason": "read-back mismatch", "approval": { ... }}
```

- Batch must be `posted`.
- In one database transaction, for every posted transaction with
  `migration_batch_id == batch.id`, call `reverse_transaction(...,
  commit=False, mirror=False, migration_batch_id=batch.id)`; the reversing
  rows must carry the batch ID so the batch-scoped verify nets them.
- Mark the opening items `status="void"`.
- Set batch `status="reversed"`, `reversed_at`, `rollback_reason`.
- Reactivate the clearing account.
- Commit once; mirror after commit; return the verify result.
- Repeating a rollback on a reversed batch returns the existing result.

`MigrationVerifyService` must include `status IN ('posted','reversed')` in the
batch-scoped sums; otherwise a rollback would exclude the reversed originals
and the verify would not net to zero.

## Response models

```python
class MigrationCommitResult(BaseModel):
    batch_id: uuid.UUID
    status: str
    counts: dict[str, int]
    verify: MigrationVerifyReport

class MigrationRollbackRequest(BaseModel):
    reason: str
    approval: Optional[ApprovalInput] = None
```

The route returns 200 on success, 404 unknown batch, 409 wrong state,
422 validation, 401 unauthenticated.

## Tests

`api/tests/integration/test_migration_commit_pg.py` — real Postgres, skip
unless `MODE_A_TEST_DATABASE_URL`; clean up the rows it writes.

1. **Worked example commits atomically.** Seed user/entity/accounts/contact;
   create a batch; commit the TB + AR invoice/credit + AP bill + bank
   withdrawal + one future schedule. Assert:
   - batch `posted`, `posted_at` set, counts correct;
   - TB + 4 items + 1 schedule = 6 batch-stamped posted transactions;
   - clearing account inactive;
   - verify AR parity 0, AP parity 0, clearing 0, bank identity 0, `ok=True`;
   - no Revenue/VAT/Expense posting on opening items.
2. **Re-commit is idempotent.** Same batch/payload returns the same result;
   no new transactions.
3. **Approval/freeze refusal.** Missing approval or freeze hash -> refused,
   no postings, batch staged.
4. **TB control-account refusal.** A TB line to 1100 or 2000 -> refused, no
   postings.
5. **Atomicity.** A schedule with a missing/invalid account after the TB and
   items -> refused; zero batch transactions/postings/opening items remain;
   batch `failed`; clearing still active.
6. **Rollback.** Commit, then roll back: batch `reversed`; originals
   reversed; reversing rows stamped; items `void`; clearing active; verify
   variance 0; a normal new posting to clearing succeeds afterwards.
7. **Route.** `POST /api/v1/migration/batches/{id}/commit` without auth is
   401; with auth it returns 200 and the result shape. At least one route
   test, using the app's ASGI client and auth override.

Also run the feature regression:

```sh
cd api && . .venv/bin/activate
DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" alembic upgrade head
MODE_A_TEST_DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" \
  python -m pytest tests/integration/test_migration_commit_pg.py \
  tests/integration/test_opening_items_pg.py \
  tests/integration/test_opening_items_aging_pg.py -q
python -m pytest tests/unit/test_opening_item_rules.py \
  tests/unit/test_report_service.py tests/unit/test_report_basis.py \
  tests/unit/test_approval_gate.py -q
```

Full suite: zero new failures versus the 25-failure baseline at
`/tmp/base-fails.txt`.

## Acceptance criteria

1. One commit, one transaction; a failure leaves no partial ledger rows.
2. Approval and freeze proof required; a missing one refuses before any post.
3. TB cannot target 1100/2000; schedules must be after T0.
4. The clearing account is inactive after commit and active after rollback;
   an inactive account is refused by the transaction service.
5. Rollback reverses the batch, voids the items and nets the verify to zero.
6. Re-commit and re-rollback are idempotent.
7. The route is authenticated and returns the typed result.
8. Default transaction-service behaviour unchanged; full suite has zero new
   failures.

## Notes for the generator

- Read `api/src/services/transaction_service.py` (create/post/reverse and
  `_validate_accounts`), `api/src/services/opening_item_service.py`,
  `api/src/services/migration_verify_service.py`, `api/src/routes/transactions.py`,
  `api/src/index.py` and `api/tests/integration/test_cash_basis_pg.py`.
- The single `db.commit()` is the contract. Do not leave an internal commit
  on the `commit=False` path.
- Do not bypass the clearing lock; `_validate_accounts` already refuses an
  inactive account.
- Do not commit; leave the working tree for the verifier.
