# F-MA-05 — Mode A cutover: end-to-end evidence

This is the executable proof of the eBook's Mode A cutover through the MCP
tool surface. It uses the worked example, writes an evidence pack that
verifies offline, and pins the migration skill's full-mode probe.

Mode B / historical replay is not involved: the proof carries only the
opening TB, the open AR/AP/bank sub-ledger and one future schedule.

## Run the proof

From the repository root:

```sh
cd api && . .venv/bin/activate
DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" \
  alembic upgrade head
MODE_A_TEST_DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" \
  python -m pytest tests/integration/test_mode_a_end_to_end_pg.py -q
python -m pytest tests/unit/test_mode_a_probe_contract.py -q
```

The integration file skips unless `MODE_A_TEST_DATABASE_URL` is set. It seeds
a fresh entity, user, chart of accounts and contact; deletes only that
entity's rows afterwards; and drives every step through
`ToolExecutor.execute(db, tool_id, params, user_id)` — the same path the MCP
gateway calls:

```text
migration.capabilities
  -> migration.stage_bundle
  -> migration.validate
  -> migration.commit
  -> migration.verify
  -> migration.rollback
  -> migration.verify (after rollback)
  -> migration.stage_bundle (new batch, same source keys)
  -> migration.commit (same source keys)
```

The second commit is the re-commit proof. A rollback voids the first batch's
opening items; migration `051_opening_items_void_reuse.py` replaces the
unconditional unique constraint with a partial unique index on
`(entity_id, source_system, external_id) WHERE status <> 'void'`, the model
uses the same partial index, and `OpeningItemService._find_item` ignores void
rows. An open duplicate is still refused.

## Worked-example amounts (pence)

```text
Opening TB (stamped with the batch)          DR        CR
  bank 1200                              1,120,000
  clearing 3200                            450,000
  clearing 3200                                        200,000
  clearing 3200                                        120,000
  retained earnings 3000                             1,250,000

Opening items (each its own two-leg clearing journal)
  ar_invoice      500,000   Dr 1100 / Cr 3200
  ar_credit        50,000   Dr 3200 / Cr 1100
  ap_bill         200,000   Dr 3200 / Cr 2000
  bank_withdrawal 120,000   Dr 3200 / Cr 1200

Future schedule
  depreciation 07/2026      10,000   Dr 5000 / Cr 1500
```

## Expected result

The commit returns `status="posted"` and:

```text
counts:            tb_lines 5, ar_items 2, ap_items 1, bank_items 1, schedules 1
clearing balance:  0
AR parity:         0
AP parity:         0
bank identity:     0
target TB:         balanced
variance:          0
ok:                true
```

The clearing account `3200` is inactive after the commit and active again
after the rollback. The rollback returns `status="reversed"`, `variance=0`
and `ok=true`; a verify after rollback still nets to zero. The re-commit then
posts, verifies and locks the clearing account again with the same four
source keys.

## Evidence pack

The integration test writes two files to `tmp_path` (it never commits them):

- `pack.json` — canonical JSON, `json.dumps(pack, sort_keys=True,
  separators=(",", ":"))`, UTF-8 bytes.
- `manifest.json` — the `pack.json` file name, byte length, SHA-256 digest and
  canonicalisation rule.

Pack schema:

```json
{
  "schema": "ledgerchat.mode-a.evidence/v1",
  "batch_id": "<uuid>",
  "entity_id": "<uuid>",
  "source": "sage",
  "cutover_date": "2026-06-30",
  "currency": "GBP",
  "approval": {
    "name": "A. Accountant",
    "at": "2026-06-30T17:00:00+00:00",
    "scope": "entity + batch hash",
    "hash": "<64 lowercase hex>"
  },
  "freeze_proof_hash": "<64 lowercase hex>",
  "counts": {"tb_lines": 5, "ar_items": 2, "ap_items": 1, "bank_items": 1, "schedules": 1},
  "verify": {"...": "the F-MA-02 MigrationVerifyReport"},
  "target_tb": {"...": "verify.target_tb"},
  "ar_lines": ["... F-MA-02 AgedARLine rows for this batch"],
  "ap_lines": ["... F-MA-02 AgedAPLine rows for this batch"]
}
```

The test prints `mode-a evidence pack sha256: <digest>`; the digest is
per-run and is not recorded here.

Offline verify recipe (standard library only):

```python
import hashlib, json
from pathlib import Path

pack = Path("pack.json").read_bytes()
manifest = json.loads(Path("manifest.json").read_text())
assert manifest["schema"] == "ledgerchat.mode-a.evidence.manifest/v1"
assert manifest["algorithm"] == "sha256"
assert manifest["file"] == "pack.json"
assert manifest["bytes"] == len(pack)
assert manifest["sha256"] == hashlib.sha256(pack).hexdigest()
```

The test proves the verifier by changing one byte of `pack.json` and asserting
the same check returns `False`, then restoring the canonical bytes and
asserting `True`. The pack is evidence, not a live-system export: it contains
no tokens, passwords, API keys or authorisation headers.

## Probe condition — full mode

`api/tests/unit/test_mode_a_probe_contract.py` loads both registries —
`skills/registry.yaml` (the gateway copy) and `api/src/skills/registry.yaml`
(the source) — and asserts each carries:

- the five atomic tools: `migration.capabilities`, `migration.stage_bundle`,
  `migration.validate`, `migration.commit`, `migration.verify`;
- `migration.rollback` for Chapter 7;
- the required reads `coa.list` and `report.run`;
- identical definitions in the gateway and API copies; and
- a capabilities handler that answers `supports_atomic_commit=True`.

When all of that holds, the migration skill enters **full mode**: it runs the
atomic cutover instead of its reduced fallback, and Chapter 7's rollback is
available. The probe needs no live gateway and no database.

## Regression run

```sh
python -m pytest tests/unit/test_migration_tools.py tests/unit/test_mcp_surface.py -q
MODE_A_TEST_DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test_db" \
  python -m pytest tests/integration/test_migration_commit_pg.py \
  tests/integration/test_opening_items_aging_pg.py -q
```

F-MA-01..04 keep their semantics: the commit, verify and rollback paths are
unchanged, and only the opening-item source-key uniqueness rule became
void-aware (the co-break fix above).
