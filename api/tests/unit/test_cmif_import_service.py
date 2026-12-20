"""Contract F1 — CMIF importer service: archive, validation and staging.

No database is touched: the service is driven with a session double that
records every ``add``/``commit``/``flush`` so the A1 invariant — only a
``CMIFImportBatch`` is ever written — is asserted directly.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import io
import uuid
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from src.models.cmif import CMIFImportBatch
from src.models.entity import Entity
from src.services.cmif_import_service import (
    CMIFImportError,
    CMIFImportService,
)

CUTOVER = date(2026, 6, 30)

COA_HEADER = "account_code,name,type,source_id"
COA_ROWS = [
    ("1100", "Trade Debtors", "Asset", "src-1100"),
    ("1200", "Bank Current Account", "Asset", "src-1200"),
    ("2000", "Trade Creditors", "Liability", "src-2000"),
    ("3000", "Retained Earnings", "Equity", "src-3000"),
    ("3200", "Opening Clearing", "Equity", "src-3200"),
]
CONTACTS_HEADER = "external_id,name,roles,email,tax_number,currency"
TB_HEADER = "account_code,currency,debit,credit"
AR_HEADER = (
    "external_id,kind,contact_id,document_reference,issue_date,due_date,"
    "currency,amount_minor,tax_code,tax_amount_minor,tax_basis"
)
BANK_HEADER = "external_id,kind,bank_account_code,issue_date,amount_minor"
FIXED_HEADER = (
    "external_id,description,class,acquired_date,cost_minor,"
    "opening_nbv_minor,residual_value_minor,method,useful_life_months,"
    "asset_account,dep_account,currency,schedule_id"
)
SCHEDULED_HEADER = (
    "schedule_id,parent_kind,parent_external_id,sequence,posting_date,"
    "debit_account,credit_account,amount_minor,currency,description,"
    "schedule_total_minor"
)
DIMENSIONS_HEADER = "source_type,source_value,target_dimension,rationale"
STOCK_HEADER = (
    "item_id,description,quantity,unit_cost_minor,valuation_minor,"
    "currency,inventory_unmanaged"
)


def _csv(header: str, rows: list[tuple | list]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header.split(","))
    for row in rows:
        writer.writerow(list(row))
    return buf.getvalue().encode("utf-8")


def _zip(entries: dict[str, bytes | str], *, compression=zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        for name, data in entries.items():
            if isinstance(data, str):
                data = data.encode("utf-8")
            zf.writestr(name, data)
    return buf.getvalue()


def _minimal_files() -> dict[str, bytes]:
    return {
        "coa_accounts.csv": _csv(COA_HEADER, COA_ROWS),
        "contacts.csv": _csv(
            CONTACTS_HEADER,
            [("C1", "Acme Ltd", "customer", "acme@example.com", "", "GBP")],
        ),
        "opening_tb_lines.csv": _csv(
            TB_HEADER,
            [("1200", "GBP", "1000", "0"), ("3200", "GBP", "0", "1000")],
        ),
        "open_ar_items.csv": _csv(
            AR_HEADER,
            [
                (
                    "AR-1",
                    "ar_invoice",
                    "C1",
                    "INV-1",
                    "2026-06-01",
                    "2026-06-30",
                    "GBP",
                    "500",
                    "VAT20",
                    "100",
                    "accrual",
                )
            ],
        ),
        "open_ap_items.csv": _csv(AR_HEADER, []),
        "uncleared_bank.csv": _csv(BANK_HEADER, []),
    }


class _Result:
    def __init__(self, value=None, rows=None) -> None:
        self._value = value
        self._rows = list(rows or [])

    def scalar_one_or_none(self):
        return self._value

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows

    def scalars(self):
        return self


class _FakeSession:
    """Records every write so the test can prove only the batch is added."""

    def __init__(self, entity=None, existing=None) -> None:
        self.entity = entity if entity is not None else _entity()
        self.existing = existing
        self.added: list = []
        self.statements: list = []
        self.commits = 0
        self.flushes = 0
        self.refreshed: list = []

    async def get(self, model, ident, **kwargs):
        if model is Entity:
            if self.entity is not None and self.entity.id == ident:
                return self.entity
            return None
        return None

    async def execute(self, statement):
        self.statements.append(statement)
        if self.existing is not None:
            return _Result(rows=[self.existing])
        return _Result()

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj) -> None:
        self.refreshed.append(obj)
        if isinstance(obj, CMIFImportBatch) and getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()


def _entity(*, active: bool = True):
    return SimpleNamespace(
        id=uuid.uuid4(),
        is_active=active,
        migration_mode=False,
    )


async def _run(
    files: dict[str, bytes | str] | None,
    *,
    session: _FakeSession | None = None,
    entity=None,
    **overrides,
):
    db = session or _FakeSession(entity=entity)
    kwargs = dict(
        bundle_bytes=_zip(files if files is not None else _minimal_files()),
        entity_id=db.entity.id,
        source_platform="xero",
        cutover_date=CUTOVER,
        currency="GBP",
    )
    kwargs.update(overrides)
    return db, await CMIFImportService.import_bundle(db, **kwargs)


def _codes(exc: CMIFImportError) -> list[str]:
    return [err["code"] for err in exc.details["errors"]]


# ---------------------------------------------------------------------------
# Happy path and staging
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_valid_minimal_bundle_stages_exactly_one_batch_and_nothing_else() -> None:
    db, (batch, reused) = await _run(None, source_platform="  xero  ", currency=" gbp ")

    assert reused is False
    assert db.added == [batch]
    assert isinstance(batch, CMIFImportBatch)
    assert batch.status == "staged"
    assert batch.entity_id == db.entity.id
    assert batch.source_platform == "xero"
    assert batch.currency == "GBP"
    assert batch.cutover_date == CUTOVER
    assert batch.manifest_hash is None
    assert batch.freeze_proof_hash is None
    assert len(batch.bundle_sha256) == 64
    assert batch.created_by is None
    assert db.flushes == 1
    assert db.commits == 1
    assert db.refreshed == [batch]
    assert batch.id is not None
    assert batch.created_by is None

    assert batch.counts == {
        "files": {
            "coa_accounts.csv": 5,
            "contacts.csv": 1,
            "opening_tb_lines.csv": 2,
            "open_ar_items.csv": 1,
            "open_ap_items.csv": 0,
            "uncleared_bank.csv": 0,
        },
        "coa_accounts": 5,
        "contacts": 1,
        "tb_lines": 2,
        "open_ar_items": 1,
        "open_ap_items": 0,
        "uncleared_bank": 0,
        "fixed_assets": 0,
        "scheduled_postings": 0,
        "dimensions": 0,
        "stock_valuation": 0,
        "tax_codes": 0,
        "inventory_unmanaged": False,
    }
    files = batch.staged_bundle["files"]
    assert set(files) == {
        "coa_accounts.csv",
        "contacts.csv",
        "opening_tb_lines.csv",
        "open_ar_items.csv",
        "open_ap_items.csv",
        "uncleared_bank.csv",
    }
    assert files["open_ar_items.csv"][0]["external_id"] == "AR-1"
    assert files["open_ar_items.csv"][0]["amount_minor"] == "500"
    assert files["open_ap_items.csv"] == []
    # A batch with an actor records it.
    db2 = _FakeSession()
    actor = uuid.uuid4()
    _, (batch2, _) = await _run(None, session=db2, actor_id=actor)
    assert batch2.created_by == actor


@pytest.mark.asyncio
async def test_bundle_sha256_is_independent_of_zip_entry_order() -> None:
    files = _minimal_files()
    reversed_files = dict(reversed(list(files.items())))
    db1, (first, _) = await _run(files)
    db2, (second, _) = await _run(reversed_files, entity=_entity())
    assert first.bundle_sha256 == second.bundle_sha256
    assert len(first.bundle_sha256) == 64

    changed = dict(files)
    changed["coa_accounts.csv"] = _csv(
        COA_HEADER, COA_ROWS + [("1300", "Other Bank", "Asset", "src-1300")]
    )
    _, (third, _) = await _run(changed, entity=_entity())
    assert third.bundle_sha256 != first.bundle_sha256


@pytest.mark.asyncio
async def test_replay_returns_the_existing_row_without_writing() -> None:
    entity = _entity()
    files = _minimal_files()
    db1 = _FakeSession(entity=entity)
    _, (first, reused1) = await _run(files, session=db1)
    assert reused1 is False
    assert db1.added == [first]

    db2 = _FakeSession(entity=entity, existing=first)
    before_added = list(db2.added)
    _, (second, reused2) = await _run(files, session=db2)
    assert reused2 is True
    assert second is first
    assert db2.added == before_added == []
    assert db2.commits == 0
    assert db2.flushes == 0


@pytest.mark.asyncio
async def test_get_import_scopes_by_entity_and_answers_404() -> None:
    entity = _entity()
    batch = CMIFImportBatch(
        id=uuid.uuid4(),
        entity_id=entity.id,
        status="staged",
        source_platform="xero",
        cutover_date=CUTOVER,
        currency="GBP",
        bundle_sha256="a" * 64,
        counts={},
        staged_bundle={"files": {}},
    )

    class _GetSession:
        async def get(self, model, ident):
            if model is CMIFImportBatch and ident == batch.id:
                return batch
            return None

    loaded = await CMIFImportService.get_import(_GetSession(), batch.id)
    assert loaded is batch
    scoped = await CMIFImportService.get_import(
        _GetSession(), batch.id, entity_id=entity.id
    )
    assert scoped is batch
    with pytest.raises(CMIFImportError) as exc:
        await CMIFImportService.get_import(
            _GetSession(), batch.id, entity_id=uuid.uuid4()
        )
    assert exc.value.error_type == "cmif_import_not_found"
    assert exc.value.status_code == 404
    with pytest.raises(CMIFImportError) as miss:
        await CMIFImportService.get_import(_GetSession(), uuid.uuid4())
    assert miss.value.status_code == 404


# ---------------------------------------------------------------------------
# Archive rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_zip_is_refused() -> None:
    db = _FakeSession()
    with pytest.raises(CMIFImportError) as exc:
        await CMIFImportService.import_bundle(
            db,
            bundle_bytes=b"not a zip archive",
            entity_id=db.entity.id,
            source_platform="xero",
            cutover_date=CUTOVER,
            currency="GBP",
        )
    assert exc.value.error_type == "cmif_invalid_archive"
    assert exc.value.status_code == 422
    assert db.added == []


@pytest.mark.asyncio
async def test_path_traversal_and_absolute_entries_are_refused() -> None:
    files = _minimal_files()
    for evil_name in ("../evil.csv", "cmif/../../evil.csv", "/etc/passwd"):
        entries = dict(files)
        entries[evil_name] = b"x"
        db = _FakeSession()
        with pytest.raises(CMIFImportError) as exc:
            await _run(entries, session=db)
        assert exc.value.error_type == "cmif_invalid_archive"
        assert db.added == []


@pytest.mark.asyncio
async def test_archive_limits_are_enforced() -> None:
    files = _minimal_files()
    # More than 200 entries.
    many = dict(files)
    for i in range(200):
        many[f"note-{i}.txt"] = b"ok"
    with pytest.raises(CMIFImportError) as exc:
        await _run(many)
    assert exc.value.error_type == "cmif_archive_too_large"

    # A single file over 5 MiB (ignored non-CSV entry still counts).
    big = dict(files)
    big["blob.bin"] = b"0" * (5 * 1024 * 1024 + 1)
    with pytest.raises(CMIFImportError) as exc:
        await _run(big)
    assert exc.value.error_type == "cmif_archive_too_large"

    # Total uncompressed over 20 MiB via several ignored files.
    bulky = dict(files)
    for i in range(5):
        bulky[f"chunk-{i}.bin"] = b"0" * (4 * 1024 * 1024 + 1)
    with pytest.raises(CMIFImportError) as exc:
        await _run(bulky)
    assert exc.value.error_type == "cmif_archive_too_large"


@pytest.mark.asyncio
async def test_duplicate_basename_inside_archive_is_refused() -> None:
    files = _minimal_files()
    entries = {"one/" + name: data for name, data in files.items()}
    entries["two/coa_accounts.csv"] = files["coa_accounts.csv"]
    with pytest.raises(CMIFImportError) as exc:
        await _run(entries)
    assert exc.value.error_type == "cmif_duplicate_file"
    assert exc.value.details["file"] == "coa_accounts.csv"


@pytest.mark.asyncio
async def test_missing_required_file_is_refused_with_one_error_each() -> None:
    files = _minimal_files()
    del files["open_ap_items.csv"]
    del files["uncleared_bank.csv"]
    db = _FakeSession()
    with pytest.raises(CMIFImportError) as exc:
        await _run(files, session=db)
    assert exc.value.error_type == "cmif_missing_file"
    assert exc.value.status_code == 422
    assert exc.value.details["missing_files"] == [
        "open_ap_items.csv",
        "uncleared_bank.csv",
    ]
    assert [err["file"] for err in exc.value.details["errors"]] == [
        "open_ap_items.csv",
        "uncleared_bank.csv",
    ]
    assert all(
        err["code"] == "cmif_missing_file" for err in exc.value.details["errors"]
    )
    assert db.added == []


@pytest.mark.asyncio
async def test_unknown_csv_entry_is_refused() -> None:
    files = _minimal_files()
    files["surprise.csv"] = _csv("a,b", [("1", "2")])
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    assert exc.value.error_type == "cmif_unknown_file"
    assert "surprise.csv" in exc.value.message
    assert exc.value.details["file"] == "surprise.csv"


@pytest.mark.asyncio
async def test_wrapped_cmif_folder_and_ignored_non_csv_are_accepted() -> None:
    files = {
        f"export/cmif/{name}": data for name, data in _minimal_files().items()
    }
    files["export/README.txt"] = "ignore me"
    db, (batch, reused) = await _run(files, session=_FakeSession())
    assert reused is False
    assert db.commits == 1
    assert batch.counts["coa_accounts"] == 5


@pytest.mark.asyncio
async def test_bad_header_names_missing_and_extra_columns() -> None:
    files = _minimal_files()
    files["coa_accounts.csv"] = _csv(
        "account_code,name,type,extra_column", [("1100", "A", "Asset", "x")]
    )
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    assert exc.value.error_type == "cmif_bad_header"
    assert exc.value.details["file"] == "coa_accounts.csv"
    assert exc.value.details["missing_columns"] == ["source_id"]
    assert exc.value.details["unexpected_columns"] == ["extra_column"]

    missing_only = _minimal_files()
    missing_only["contacts.csv"] = _csv(
        "external_id,name,roles,email,tax_number",
        [("C1", "Acme", "customer", "a@example.com", "")],
    )
    with pytest.raises(CMIFImportError) as exc:
        await _run(missing_only)
    assert exc.value.error_type == "cmif_bad_header"
    assert exc.value.details["missing_columns"] == ["currency"]
    assert exc.value.details["unexpected_columns"] == []


@pytest.mark.asyncio
async def test_manifest_json_hash_is_used_and_checked() -> None:
    files = _minimal_files()
    manifest = b'{"tool": "cmif", "version": 1}'
    files["cmif/manifest.json"] = manifest
    digest = hashlib.sha256(manifest).hexdigest()

    _, (batch, _) = await _run(files)
    assert batch.manifest_hash == digest

    _, (supplied_ok, _) = await _run(
        files, entity=_entity(), manifest_hash=digest
    )
    assert supplied_ok.manifest_hash == digest

    with pytest.raises(CMIFImportError) as exc:
        await _run(files, entity=_entity(), manifest_hash="0" * 64)
    assert exc.value.error_type == "cmif_manifest_hash_mismatch"
    assert exc.value.status_code == 422

    # No manifest: the supplied hash is recorded as-is, or null when absent.
    _, (no_manifest, _) = await _run(
        _minimal_files(), entity=_entity(), manifest_hash="b" * 64
    )
    assert no_manifest.manifest_hash == "b" * 64


# ---------------------------------------------------------------------------
# Row validation — amounts, dates, enums, keys and references
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_float_and_negative_amounts_are_rejected() -> None:
    files = _minimal_files()
    files["opening_tb_lines.csv"] = _csv(
        TB_HEADER,
        [
            ("1200", "GBP", "1000.5", "0"),
            ("3200", "GBP", "0", "-1000"),
        ],
    )
    db = _FakeSession()
    with pytest.raises(CMIFImportError) as exc:
        await _run(files, session=db)
    assert exc.value.error_type == "cmif_invalid_amount"
    errors = exc.value.details["errors"]
    assert all(err["code"] == "cmif_invalid_amount" for err in errors)
    assert {err["row"] for err in errors} == {1, 2}
    assert db.added == []


@pytest.mark.asyncio
async def test_unbalanced_tb_is_refused() -> None:
    files = _minimal_files()
    files["opening_tb_lines.csv"] = _csv(
        TB_HEADER,
        [("1200", "GBP", "1000", "0"), ("3200", "GBP", "0", "900")],
    )
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    assert exc.value.error_type == "cmif_tb_unbalanced"
    err = exc.value.details["errors"][0]
    assert err["code"] == "cmif_tb_unbalanced"
    assert err["file"] == "opening_tb_lines.csv"


@pytest.mark.asyncio
async def test_duplicate_external_id_across_ar_ap_and_bank_is_refused() -> None:
    files = _minimal_files()
    files["open_ar_items.csv"] = _csv(
        AR_HEADER,
        [
            (
                "DUP-1",
                "ar_invoice",
                "C1",
                "INV-1",
                "2026-06-01",
                "2026-06-30",
                "GBP",
                "500",
                "VAT20",
                "0",
                "accrual",
            )
        ],
    )
    files["open_ap_items.csv"] = _csv(
        AR_HEADER,
        [
            (
                "DUP-1",
                "ap_bill",
                "C1",
                "BILL-1",
                "2026-06-01",
                "2026-06-30",
                "GBP",
                "200",
                "VAT20",
                "0",
                "accrual",
            )
        ],
    )
    files["uncleared_bank.csv"] = _csv(
        BANK_HEADER,
        [("DUP-1", "bank_withdrawal", "1200", "2026-06-01", "100")],
    )
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    dupes = [e for e in exc.value.details["errors"] if e["code"] == "cmif_duplicate_key"]
    assert {(e["file"], e["row"]) for e in dupes} == {
        ("open_ap_items.csv", 1),
        ("uncleared_bank.csv", 1),
    }


@pytest.mark.asyncio
async def test_unresolved_contact_and_account_are_collected() -> None:
    files = _minimal_files()
    files["opening_tb_lines.csv"] = _csv(
        TB_HEADER,
        [("9999", "GBP", "1000", "0"), ("3200", "GBP", "0", "1000")],
    )
    files["open_ar_items.csv"] = _csv(
        AR_HEADER,
        [
            (
                "AR-1",
                "ar_invoice",
                "NO-SUCH-CONTACT",
                "INV-1",
                "2026-06-01",
                "2026-06-30",
                "GBP",
                "500",
                "VAT20",
                "0",
                "accrual",
            )
        ],
    )
    files["uncleared_bank.csv"] = _csv(
        BANK_HEADER,
        [("BANK-1", "bank_withdrawal", "MISSING", "2026-06-01", "100")],
    )
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    unresolved = [
        e for e in exc.value.details["errors"]
        if e["code"] == "cmif_unresolved_reference"
    ]
    assert {(e["file"], e["row"]) for e in unresolved} == {
        ("opening_tb_lines.csv", 1),
        ("open_ar_items.csv", 1),
        ("uncleared_bank.csv", 1),
    }


@pytest.mark.asyncio
async def test_issue_date_after_cutover_and_due_before_issue() -> None:
    files = _minimal_files()
    files["open_ar_items.csv"] = _csv(
        AR_HEADER,
        [
            (
                "AR-1",
                "ar_invoice",
                "C1",
                "INV-1",
                "2026-07-01",
                "2026-07-31",
                "GBP",
                "500",
                "VAT20",
                "0",
                "accrual",
            ),
            (
                "AR-2",
                "ar_invoice",
                "C1",
                "INV-2",
                "2026-06-01",
                "2026-05-01",
                "GBP",
                "500",
                "VAT20",
                "0",
                "accrual",
            ),
        ],
    )
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    errors = exc.value.details["errors"]
    codes_by_row = {(e["code"], e["row"]) for e in errors}
    assert ("cmif_date_after_cutover", 1) in codes_by_row
    assert ("cmif_invalid_date", 2) in codes_by_row


@pytest.mark.asyncio
async def test_bad_enums_and_blank_required_text_are_refused() -> None:
    files = _minimal_files()
    files["open_ar_items.csv"] = _csv(
        AR_HEADER,
        [
            (
                "AR-1",
                "invoice",
                "C1",
                "",
                "2026-06-01",
                "2026-06-30",
                "GBP",
                "500",
                "",
                "0",
                "whenever",
            )
        ],
    )
    files["uncleared_bank.csv"] = _csv(
        BANK_HEADER,
        [("BANK-1", "bank_transfer", "1200", "2026-06-01", "100")],
    )
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    errors = exc.value.details["errors"]
    enum_errors = [e for e in errors if e["code"] == "cmif_invalid_enum"]
    assert len(enum_errors) == 3
    assert {e["file"] for e in enum_errors} == {
        "open_ar_items.csv",
        "uncleared_bank.csv",
    }
    missing_fields = [e for e in errors if e["code"] == "cmif_missing_field"]
    assert {e["row"] for e in missing_fields} == {1}


@pytest.mark.asyncio
async def test_tax_amount_negative_and_amount_zero_are_refused() -> None:
    files = _minimal_files()
    files["open_ar_items.csv"] = _csv(
        AR_HEADER,
        [
            (
                "AR-1",
                "ar_invoice",
                "C1",
                "INV-1",
                "2026-06-01",
                "2026-06-30",
                "GBP",
                "0",
                "VAT20",
                "-5",
                "accrual",
            )
        ],
    )
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    bad_amounts = [
        e for e in exc.value.details["errors"]
        if e["code"] == "cmif_invalid_amount"
    ]
    assert len(bad_amounts) == 2


@pytest.mark.asyncio
async def test_duplicate_keys_within_files_are_refused() -> None:
    files = _minimal_files()
    files["coa_accounts.csv"] = _csv(
        COA_HEADER,
        COA_ROWS + [("1100", "Duplicate Debtors", "Asset", "src-dup")],
    )
    files["contacts.csv"] = _csv(
        CONTACTS_HEADER,
        [
            ("C1", "Acme", "customer", "a@example.com", "", "GBP"),
            ("C1", "Acme Two", "customer", "b@example.com", "", "GBP"),
        ],
    )
    files["opening_tb_lines.csv"] = _csv(
        TB_HEADER,
        [
            ("1200", "GBP", "1000", "0"),
            ("3200", "GBP", "0", "1000"),
        ],
    )
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    dups = [e for e in exc.value.details["errors"] if e["code"] == "cmif_duplicate_key"]
    assert {(e["file"], e["row"]) for e in dups} == {
        ("coa_accounts.csv", 6),
        ("contacts.csv", 2),
    }


@pytest.mark.asyncio
async def test_repeated_opening_tb_lines_for_one_account_are_accepted() -> None:
    """The extractor emits several clearing lines (AR/AP counter-legs,
    bank offsets); repeated account_code/currency rows are postings, not
    duplicate keys, and still count toward the TB balance."""
    files = _minimal_files()
    files["opening_tb_lines.csv"] = _csv(
        TB_HEADER,
        [
            ("1200", "GBP", "1000", "0"),
            ("3200", "GBP", "0", "600"),
            ("3200", "GBP", "0", "400"),
        ],
    )
    db = _FakeSession()
    _, (batch, reused) = await _run(files, session=db)
    assert reused is False
    assert batch.counts["tb_lines"] == 3
    assert len(db.added) == 1


@pytest.mark.asyncio
async def test_validation_errors_are_capped_at_100() -> None:
    files = _minimal_files()
    files["coa_accounts.csv"] = _csv(
        COA_HEADER, [("", "Blank", "Asset", "src") for _ in range(150)]
    )
    # Keep the TB accounts resolvable so the only errors are the 150 rows +
    # any downstream references; the cap is what matters.
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    details = exc.value.details
    assert len(details["errors"]) == 100
    assert details["total_errors"] >= 150
    assert details["truncated"] is True


@pytest.mark.asyncio
async def test_bad_import_arguments_and_unknown_entity_are_refused() -> None:
    with pytest.raises(CMIFImportError) as exc:
        await _run(_minimal_files(), source_platform="   ")
    assert exc.value.error_type == "cmif_validation_error"
    assert exc.value.status_code == 422

    with pytest.raises(CMIFImportError) as exc:
        await _run(_minimal_files(), currency="GB1")
    assert exc.value.error_type == "cmif_validation_error"

    inactive = _entity(active=False)
    db = _FakeSession(entity=inactive)
    with pytest.raises(CMIFImportError) as exc:
        await _run(_minimal_files(), session=db)
    assert exc.value.error_type == "cmif_entity_not_found"
    assert exc.value.status_code == 404
    assert db.added == []

    db = _FakeSession(entity=None)
    db.entity = inactive  # id does not match the requested id below
    with pytest.raises(CMIFImportError) as exc:
        await CMIFImportService.import_bundle(
            db,
            bundle_bytes=_zip(_minimal_files()),
            entity_id=uuid.uuid4(),
            source_platform="xero",
            cutover_date=CUTOVER,
            currency="GBP",
        )
    assert exc.value.status_code == 404


# ---------------------------------------------------------------------------
# Optional Tier B files
# ---------------------------------------------------------------------------


def _tier_b_files() -> dict[str, bytes]:
    files = _minimal_files()
    files["coa_accounts.csv"] = _csv(
        COA_HEADER,
        COA_ROWS
        + [
            ("1500", "Fixed Assets Cost", "Asset", "src-1500"),
            ("1501", "Accumulated Depreciation", "Asset", "src-1501"),
            ("5000", "Depreciation Expense", "Expense", "src-5000"),
        ],
    )
    files["fixed_assets.csv"] = _csv(
        FIXED_HEADER,
        [
            (
                "FA-1",
                "Laptop",
                "IT",
                "2025-01-15",
                "100000",
                "60000",
                "0",
                "straight_line",
                "36",
                "1500",
                "1501",
                "GBP",
                "SCH-1",
            )
        ],
    )
    files["scheduled_postings.csv"] = _csv(
        SCHEDULED_HEADER,
        [
            (
                "SCH-1",
                "fixed_asset",
                "FA-1",
                "1",
                "2026-07-31",
                "5000",
                "1501",
                "1000",
                "GBP",
                "Depreciation",
                "36000",
            )
        ],
    )
    files["dimensions.csv"] = _csv(
        DIMENSIONS_HEADER,
        [("department", "Sales", "dept", "sales team")],
    )
    files["stock_valuation.csv"] = _csv(
        STOCK_HEADER,
        [("ITEM-1", "Widget", "10.5", "200", "2100", "GBP", "Yes")],
    )
    files["tax_codes.csv"] = _csv(
        "code,name,rate", [("VAT20", "VAT 20%", "20")]
    )
    return files


@pytest.mark.asyncio
async def test_optional_tier_b_files_are_counted_and_inventory_qualified() -> None:
    db, (batch, _) = await _run(_tier_b_files())
    assert db.commits == 1
    counts = batch.counts
    assert counts["fixed_assets"] == 1
    assert counts["scheduled_postings"] == 1
    assert counts["dimensions"] == 1
    assert counts["stock_valuation"] == 1
    assert counts["tax_codes"] == 1
    assert counts["inventory_unmanaged"] is True
    assert counts["files"]["fixed_assets.csv"] == 1
    assert counts["files"]["tax_codes.csv"] == 1
    staged_files = batch.staged_bundle["files"]
    assert staged_files["stock_valuation.csv"][0]["item_id"] == "ITEM-1"
    assert staged_files["fixed_assets.csv"][0]["method"] == "straight_line"
    assert staged_files["tax_codes.csv"][0]["code"] == "VAT20"


@pytest.mark.asyncio
async def test_tier_b_validation_rules() -> None:
    files = _tier_b_files()
    files["stock_valuation.csv"] = _csv(
        STOCK_HEADER,
        [("ITEM-1", "Widget", "0", "200", "2100", "GBP", "false")],
    )
    files["dimensions.csv"] = _csv(
        DIMENSIONS_HEADER,
        [
            ("not_a_type", "Sales", "dept", "bad enum"),
            ("department", "Sales", "dept", "dup"),
            ("department", "Sales", "dept", "dup again"),
        ],
    )
    files["fixed_assets.csv"] = _csv(
        FIXED_HEADER,
        [
            (
                "FA-1",
                "Laptop",
                "IT",
                "2026-07-01",
                "100000",
                "60000",
                "0",
                "",
                "36",
                "9999",
                "1501",
                "GBP",
                "SCH-1",
            )
        ],
    )
    files["scheduled_postings.csv"] = _csv(
        SCHEDULED_HEADER,
        [
            (
                "SCH-1",
                "not_a_kind",
                "FA-1",
                "1",
                "2026-06-30",
                "5000",
                "9999",
                "1000",
                "GBP",
                "Depreciation",
                "36000",
            )
        ],
    )
    with pytest.raises(CMIFImportError) as exc:
        await _run(files)
    errors = exc.value.details["errors"]
    codes = {e["code"] for e in errors}
    assert {
        "cmif_invalid_amount",
        "inventory_qualification_missing",
        "cmif_invalid_enum",
        "cmif_duplicate_key",
        "cmif_date_after_cutover",
        "cmif_unresolved_reference",
    } <= codes


# ---------------------------------------------------------------------------
# Model + migration 064 shape
# ---------------------------------------------------------------------------


def test_cmif_import_batch_model_matches_contract() -> None:
    table = CMIFImportBatch.__table__
    assert table.name == "cmif_import_batches"
    assert table.c.id.primary_key is True
    assert table.c.entity_id.nullable is False
    assert {
        (fk.target_fullname, fk.ondelete)
        for fk in table.c.entity_id.foreign_keys
    } == {("entities.id", "RESTRICT")}
    assert table.c.status.nullable is False
    assert isinstance(table.c.status.type, sa.String)
    assert table.c.status.type.length == 10
    assert table.c.source_platform.nullable is False
    assert table.c.source_platform.type.length == 30
    assert table.c.cutover_date.nullable is False
    assert isinstance(table.c.cutover_date.type, sa.Date)
    assert table.c.currency.nullable is False
    assert table.c.currency.type.length == 3
    assert table.c.manifest_hash.nullable is True
    assert table.c.freeze_proof_hash.nullable is True
    assert table.c.bundle_sha256.nullable is False
    assert table.c.counts.nullable is True
    assert table.c.staged_bundle.nullable is False
    assert table.c.created_by.nullable is True
    assert {
        (fk.target_fullname, fk.ondelete)
        for fk in table.c.created_by.foreign_keys
    } == {("users.id", "SET NULL")}
    assert table.c.created_at.nullable is False
    assert table.c.updated_at.nullable is False

    unique = next(
        c
        for c in table.constraints
        if isinstance(c, sa.UniqueConstraint)
        and c.name == "uq_cmif_import_batches_entity_bundle"
    )
    assert [col.name for col in unique.columns] == [
        "entity_id",
        "bundle_sha256",
    ]
    status_check = next(
        c
        for c in table.constraints
        if isinstance(c, sa.CheckConstraint)
        and c.name == "ck_cmif_import_batches_status"
    )
    assert "status = ANY(ARRAY['staged', 'failed'])" in str(
        status_check.sqltext
    )
    assert {idx.name for idx in table.indexes} == {
        "ix_cmif_import_batches_entity_id",
        "ix_cmif_import_batches_created_at",
    }

    entity_table = Entity.__table__
    flag = entity_table.c.migration_mode
    assert flag.nullable is False
    assert isinstance(flag.type, sa.Boolean)
    assert flag.default is not None
    assert flag.default.arg is False
    assert str(flag.server_default.arg) == "false"


class _RecordingOp:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def add_column(self, table, column):
        self.calls.append(("add_column", table, column))

    def drop_column(self, table, name):
        self.calls.append(("drop_column", table, name))

    def create_table(self, name, *items, **kw):
        self.calls.append(("create_table", name, list(items), kw))

    def drop_table(self, name, **kw):
        self.calls.append(("drop_table", name))

    def create_index(self, name, table, columns, unique=False, **kw):
        self.calls.append(
            ("create_index", name, table, list(columns), unique, kw)
        )

    def drop_index(self, name, table_name, **kw):
        self.calls.append(("drop_index", name, table_name))


def _load_migration_064():
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "064_cmif_import_and_migration_mode.py"
    )
    spec = importlib.util.spec_from_file_location("migration_064", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_migration_064_sits_on_063_and_downgrade_is_reverse() -> None:
    migration = _load_migration_064()
    assert migration.revision == "064"
    assert migration.down_revision == "063"

    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()
    calls = recorder.calls
    assert calls[0][0] == "add_column"
    assert calls[0][1] == "entities"
    assert calls[0][2].name == "migration_mode"
    assert calls[0][2].nullable is False
    created = [call for call in calls if call[0] == "create_table"]
    assert [call[1] for call in created] == ["cmif_import_batches"]
    indexes = {
        call[1]
        for call in calls
        if call[0] == "create_index"
    }
    assert indexes == {
        "ix_cmif_import_batches_entity_id",
        "ix_cmif_import_batches_created_at",
    }

    recorder = _RecordingOp()
    migration.op = recorder
    migration.downgrade()
    down = recorder.calls
    assert [call[0] for call in down] == [
        "drop_index",
        "drop_index",
        "drop_table",
        "drop_column",
    ]
    assert down[-1] == ("drop_column", "entities", "migration_mode")
