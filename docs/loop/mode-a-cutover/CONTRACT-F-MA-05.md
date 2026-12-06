# CONTRACT F-MA-05 — end-to-end worked example and evidence pack

Feature workspace: `docs/loop/mode-a-cutover/` in the product repo.
Implementation repo: `/Users/johnpellew/Projects/ledger-chat-self-hosted`
Branch: `feat/mode-a-cutover` (F-MA-04 committed at `7704955`).

## Goal

Prove the eBook's Mode A cutover end to end through the **MCP tool surface**
using the worked example, emit an evidence pack that verifies offline, and
prove the migration skill's probe condition: the five migration tools and the
required reads are present, so the skill enters full mode.

This is a proof feature. Do not change the commit/verify/rollback semantics.
If the proof finds a real defect, fix it only inside the service that owns the
defect and record it in the result.

## Boundaries — must NOT touch

- The registry schemas, the generated docs, the routes, models/migrations,
  invoice/bill posting or the frontend.
- The F-MA-01..04 tests (do not weaken or delete them).
- Any live external service.

Allowed files:

| File | Purpose |
|---|---|
| `api/tests/integration/test_mode_a_end_to_end_pg.py` | worked-example proof + evidence pack |
| `api/tests/unit/test_mode_a_probe_contract.py` | probe full-mode contract |
| `docs/loop/mode-a-cutover/EVIDENCE.md` | commands, schema, expected results |
| `docs/loop/mode-a-cutover/CONTRACT-F-MA-05.md` | this contract |

The co-break fix below additionally allows `api/src/models/migration.py`,
`api/src/services/opening_item_service.py`,
`api/alembic/versions/051_opening_items_void_reuse.py` and
`api/tests/integration/test_opening_items_pg.py`.

No other product code change expected. If one is unavoidable, name it in the
generator result and keep it minimal.

## End-to-end proof

`api/tests/integration/test_mode_a_end_to_end_pg.py` — real Postgres, skip
unless `MODE_A_TEST_DATABASE_URL`; clean up the rows it writes.

Use `ToolExecutor.execute(db, tool_id, params, user_id)` for every step, so
the proof is the same path the MCP gateway calls. Seed a fresh entity, user,
accounts `1100` (Asset/CurrentAsset), `2000` (Liability/CurrentLiability),
`3200` (Equity/Equity), `1200` (Asset/Bank), `4000` (Revenue), `5000`
(Expense), `3000` (Equity), and a contact.

1. `migration.capabilities` — success; atomic/schedules/opening_items true,
   dimensions/inventory false.
2. `migration.stage_bundle` — creates the batch; returns `job_id`.
3. `migration.validate` — the worked-example payload is valid.
4. `migration.commit` — the worked-example payload with the approval and
   freeze proof posts:
   - TB: DR bank 1,120,000; DR clearing 450,000; CR clearing 200,000;
     CR clearing 120,000; CR retained earnings 1,250,000.
   - Items: AR invoice 500,000; AR credit 50,000; AP bill 200,000; bank
     withdrawal 120,000.
   - One future schedule (e.g. depreciation 10,000, date > T0).
   Assert `status="posted"`, counts, `verify.ok=True`, AR parity 0, AP parity
   0, clearing 0, bank identity 0, target TB balanced, clearing inactive.
5. **Evidence pack.** Build a JSON pack with:
   - `schema`: `ledgerchat.mode-a.evidence/v1`
   - `batch_id`, `entity_id`, `source`, `cutover_date`, `currency`
   - `approval`, `freeze_proof_hash`
   - `counts`, `verify`, `target_tb`
   - `ar_lines`, `ap_lines` (the F-MA-02 ageing output for the batch)
   Canonicalise with `json.dumps(..., sort_keys=True, separators=(",", ":"))`,
   hash with SHA-256, and write `pack.json` + `manifest.json` to
   `tmp_path`. A stdlib verifier recomputes the hash and returns True.
   Tamper one byte of `pack.json` and assert the verifier returns False.
   The test prints the digest; it does not commit the pack.
6. `migration.verify` — success, `ok=True`.
7. `migration.rollback` — `status="reversed"`, zero variance, clearing
   active; `migration.verify` after rollback still nets to zero.
8. **Re-commit after rollback.** Create a new batch with a new idempotency
   key, commit the same worked-example payload, and assert it posts and
   verifies. This proves the clearing lock is released and the path is
   reusable.
9. **Anonymous commit refused.** `migration.commit` with `user_id=None` is a
   refusal with no postings.

The pack must not contain secrets (no tokens, no passwords). It is an
evidence artefact, not a live-system export.

## Re-commit after rollback (co-break fix, required)

The current unconditional unique constraint
`uq_opening_items_entity_source_external` blocks the same source document
from being carried again after a rollback has voided the first item. The
proof step 8 must work, so this feature includes the minimal fix:

- Migration `051_opening_items_void_reuse.py` (revises `050`): drop the
  unique constraint and create a **partial unique index** on
  `(entity_id, source_system, external_id)` with
  `postgresql_where=text("status <> 'void'")`, named
  `uq_opening_items_entity_source_external_active`. The downgrade drops the
  partial index and re-creates the old constraint.
- `OpeningItem.__table_args__` uses the same partial `Index` instead of the
  `UniqueConstraint`.
- `OpeningItemService._find_item` ignores `status = 'void'` rows, so a new
  attempt sees no active duplicate and inserts a fresh item; an open/settled
  duplicate is still refused.
- Add a test to `api/tests/integration/test_opening_items_pg.py`: a voided
  item allows a new item with the same source keys; an open duplicate is
  still refused.

Allowed files extend to `api/src/models/migration.py`,
`api/src/services/opening_item_service.py`,
`api/alembic/versions/051_opening_items_void_reuse.py` and
`api/tests/integration/test_opening_items_pg.py`. No other product change.

## Probe full-mode contract

`api/tests/unit/test_mode_a_probe_contract.py`:

- Load `skills/registry.yaml` (the gateway copy) and
  `api/src/skills/registry.yaml`.
- Assert both contain the five tools the skill probe requires:
  `migration.capabilities`, `migration.stage_bundle`, `migration.validate`,
  `migration.commit`, `migration.verify`; and `migration.rollback` is present
  for Chapter 7.
- Assert both contain the required reads `coa.list` and `report.run`.
- Assert the capabilities handler (direct call or `_HANDLERS` entry) returns
  `supports_atomic_commit=True`.
- This is the full-mode condition; it must be true without a live gateway.

## Documentation

`docs/loop/mode-a-cutover/EVIDENCE.md`:

- The exact commands to run the end-to-end proof.
- The evidence-pack schema and the offline verify recipe.
- The expected result: clearing 0, AR/AP parity 0, bank identity 0, target TB
  balanced, `ok=True`.
- The probe condition and what it means for the skill (full mode).
- A short statement that Mode B/historical replay is not involved.

Do not paste a fixed digest; the pack is per-run.

## Tests

```sh
cd api && . .venv/bin/activate
DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" alembic upgrade head
MODE_A_TEST_DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" \
  python -m pytest tests/integration/test_mode_a_end_to_end_pg.py -q
python -m pytest tests/unit/test_mode_a_probe_contract.py -q
python -m pytest tests/unit/test_migration_tools.py tests/unit/test_mcp_surface.py -q
```

Full suite: zero new failures versus `/tmp/base-fails.txt` (25 pre-existing).

## Acceptance criteria

1. The full worked example runs through `ToolExecutor.execute`:
   capabilities → stage → validate → commit → verify → rollback → re-commit.
2. The commit result is `ok=True` with clearing 0, AR parity 0, AP parity 0
   and bank identity 0; the target TB balances.
3. The evidence pack verifies offline, and a one-byte tamper fails.
4. The probe contract proves the five required tools, `coa.list`/`report.run`,
   and `supports_atomic_commit=True` in both registries.
5. No secret appears in the pack.
6. No product semantics changed; the F-MA-01..04 tests still pass.
7. The full suite has zero new failures.

## Notes for the generator

- Read `api/tests/integration/test_migration_commit_pg.py` for the seed and
  the worked example; reuse its helpers where sensible, but keep this file
  self-contained.
- Use `ToolExecutor.execute` with a real user id; the commit/rollback tools
  are user-aware.
- Use `hashlib`/`json` from the stdlib for the pack; do not add a dependency.
- Do not commit; leave the working tree for the verifier.
