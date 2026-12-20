"""CMIF bundle importer and stager (Contract F1 — Migration-CAM A1).

Accepts a CMIF CSV bundle (ZIP) into product staging with deterministic
validation and **zero** writes to the live ledger. The only table this
service inserts into is ``cmif_import_batches``; accounts, transactions,
postings, contacts, migration batches and opening items are never touched.

Error contract
--------------
Every refusal is a :class:`CMIFImportError` with ``status_code``,
``error_type``, ``message`` and optional ``details``:

* Archive/shape refusals use the single code named by the contract
  (``cmif_invalid_archive``, ``cmif_archive_too_large``,
  ``cmif_duplicate_file``, ``cmif_unknown_file``, ``cmif_missing_file``,
  ``cmif_bad_header``, ``cmif_manifest_hash_mismatch``,
  ``cmif_validation_error``, ``cmif_entity_not_found``).
* Row validation collects every error (capped at 100) as
  ``{"code", "file", "row", "message"}`` in ``details["errors"]``. The
  exception's ``error_type`` is the first error's code, so callers can
  branch on the primary refusal while still reading the full list.

``row`` is the 1-based data-row number within its CSV file (the header is
not counted). ``bundle_sha256`` is SHA-256 over the sorted lines
``"<filename>:<sha256(raw file bytes)>\\n"`` for the recognised CSV files,
so it is independent of ZIP entry order.
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
import stat
import uuid
import zipfile
from datetime import date
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.cmif import CMIFImportBatch
from src.models.entity import Entity

logger = logging.getLogger(__name__)

#: Archive limits (Contract F1 §2.1).
MAX_ARCHIVE_ENTRIES = 200
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_VALIDATION_ERRORS = 100

REQUIRED_FILE_HEADERS: dict[str, tuple[str, ...]] = {
    "coa_accounts.csv": ("account_code", "name", "type", "source_id"),
    "contacts.csv": (
        "external_id",
        "name",
        "roles",
        "email",
        "tax_number",
        "currency",
    ),
    "opening_tb_lines.csv": (
        "account_code",
        "currency",
        "debit",
        "credit",
    ),
    "open_ar_items.csv": (
        "external_id",
        "kind",
        "contact_id",
        "document_reference",
        "issue_date",
        "due_date",
        "currency",
        "amount_minor",
        "tax_code",
        "tax_amount_minor",
        "tax_basis",
    ),
    "open_ap_items.csv": (
        "external_id",
        "kind",
        "contact_id",
        "document_reference",
        "issue_date",
        "due_date",
        "currency",
        "amount_minor",
        "tax_code",
        "tax_amount_minor",
        "tax_basis",
    ),
    "uncleared_bank.csv": (
        "external_id",
        "kind",
        "bank_account_code",
        "issue_date",
        "amount_minor",
    ),
}

OPTIONAL_FILE_HEADERS: dict[str, tuple[str, ...]] = {
    "fixed_assets.csv": (
        "external_id",
        "description",
        "class",
        "acquired_date",
        "cost_minor",
        "opening_nbv_minor",
        "residual_value_minor",
        "method",
        "useful_life_months",
        "asset_account",
        "dep_account",
        "currency",
        "schedule_id",
    ),
    "scheduled_postings.csv": (
        "schedule_id",
        "parent_kind",
        "parent_external_id",
        "sequence",
        "posting_date",
        "debit_account",
        "credit_account",
        "amount_minor",
        "currency",
        "description",
        "schedule_total_minor",
    ),
    "dimensions.csv": (
        "source_type",
        "source_value",
        "target_dimension",
        "rationale",
    ),
    "stock_valuation.csv": (
        "item_id",
        "description",
        "quantity",
        "unit_cost_minor",
        "valuation_minor",
        "currency",
        "inventory_unmanaged",
    ),
}

TAX_CODES_FILENAME = "tax_codes.csv"

RECOGNISED_CSV_ORDER: tuple[str, ...] = (
    "coa_accounts.csv",
    "contacts.csv",
    "opening_tb_lines.csv",
    "open_ar_items.csv",
    "open_ap_items.csv",
    "uncleared_bank.csv",
    "fixed_assets.csv",
    "scheduled_postings.csv",
    "dimensions.csv",
    "stock_valuation.csv",
    TAX_CODES_FILENAME,
)

RECOGNISED_CSV_FILES = frozenset(RECOGNISED_CSV_ORDER)

AR_AP_KINDS = frozenset(
    {"ar_invoice", "ar_credit", "ap_bill", "ap_credit"}
)
BANK_KINDS = frozenset({"bank_withdrawal", "bank_deposit"})
TAX_BASES = frozenset({"accrual", "cash"})
FIXED_ASSET_METHODS = frozenset({"straight_line", "reducing_balance"})
PARENT_KINDS = frozenset(
    {"fixed_asset", "prepayment", "deferred_income", "loan"}
)
DIMENSION_SOURCE_TYPES = frozenset(
    {"tracking_category", "class", "location", "job", "department"}
)
UNMANAGED_TRUTHY = frozenset({"true", "yes", "1"})

_INT_RE = re.compile(r"^[+-]?\d+$")
_QUANTITY_RE = re.compile(r"^[+-]?\d+(\.\d{1,4})?$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class CMIFImportError(Exception):
    """A typed refusal from the CMIF importer service."""

    status_code: int = 422
    error_type: str = "cmif_import_invalid"

    def __init__(
        self,
        error_type: str = "cmif_import_invalid",
        message: Optional[str] = None,
        status_code: Optional[int] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.error_type = error_type
        self.message = message or error_type
        self.details = details
        if status_code is not None:
            self.status_code = status_code
        super().__init__(self.message)


class _ErrorCollector:
    """Collects row-validation errors up to the contract's cap."""

    def __init__(self, limit: int = MAX_VALIDATION_ERRORS) -> None:
        self.limit = limit
        self.errors: list[dict[str, Any]] = []
        self.total = 0

    def add(
        self,
        code: str,
        filename: str,
        row: Optional[int],
        message: str,
    ) -> None:
        self.total += 1
        if len(self.errors) < self.limit:
            self.errors.append(
                {
                    "code": code,
                    "file": filename,
                    "row": row,
                    "message": message,
                }
            )


class CMIFImportService:
    """Stateless CMIF ZIP parser, validator and stager."""

    @staticmethod
    async def import_bundle(
        db: AsyncSession,
        *,
        bundle_bytes: bytes,
        entity_id: uuid.UUID,
        source_platform: str,
        cutover_date: date,
        currency: str,
        manifest_hash: Optional[str] = None,
        freeze_proof_hash: Optional[str] = None,
        actor_id: Optional[uuid.UUID] = None,
        commit: bool = True,
    ) -> tuple[CMIFImportBatch, bool]:
        """Validate and stage one CMIF ZIP bundle.

        Returns ``(batch_row, reused)``. A replay of an already-staged
        bundle for the same entity returns the existing row with
        ``reused=True`` and writes nothing. An invalid bundle raises
        :class:`CMIFImportError` before any row is added to the session.
        """
        platform, currency_code = _validate_import_args(
            source_platform, currency
        )
        await _require_active_entity(db, entity_id)

        csv_files, stored_manifest_hash = _read_bundle_archive(
            bundle_bytes, manifest_hash
        )
        bundle_sha256 = _bundle_sha256(csv_files)
        parsed = _parse_all_csv(csv_files)
        collector = _ErrorCollector()
        _validate_rows(parsed, cutover_date, collector)
        if collector.total:
            first = collector.errors[0]
            raise CMIFImportError(
                first["code"],
                f"CMIF bundle failed validation with {collector.total} "
                f"error(s): {first['message']}",
                status_code=422,
                details={
                    "errors": collector.errors,
                    "total_errors": collector.total,
                    "truncated": collector.total > len(collector.errors),
                },
            )

        existing = await _find_existing_staged(
            db, entity_id, bundle_sha256
        )
        if existing is not None:
            return existing, True

        counts = _build_counts(parsed)
        staged_bundle = {
            "files": {
                filename: [dict(row) for _, row in parsed[filename]]
                for filename in RECOGNISED_CSV_ORDER
                if filename in parsed
            }
        }
        freeze_hash = (freeze_proof_hash or "").strip() or None
        batch = CMIFImportBatch(
            entity_id=entity_id,
            status="staged",
            source_platform=platform,
            cutover_date=cutover_date,
            currency=currency_code,
            manifest_hash=stored_manifest_hash,
            freeze_proof_hash=freeze_hash,
            bundle_sha256=bundle_sha256,
            counts=counts,
            staged_bundle=staged_bundle,
            created_by=actor_id,
        )
        db.add(batch)
        await db.flush()
        if commit:
            await db.commit()
        await db.refresh(batch)
        return batch, False

    @staticmethod
    async def get_import(
        db: AsyncSession,
        import_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> CMIFImportBatch:
        """Load one staged import, optionally scoped to an entity."""
        batch = await db.get(CMIFImportBatch, import_id)
        if batch is None or (
            entity_id is not None and batch.entity_id != entity_id
        ):
            raise CMIFImportError(
                "cmif_import_not_found",
                f"CMIF import {import_id} does not exist",
                status_code=404,
            )
        return batch


# ---------------------------------------------------------------------------
# Argument / entity validation
# ---------------------------------------------------------------------------


def _validate_import_args(
    source_platform: str, currency: str
) -> tuple[str, str]:
    platform = (source_platform or "").strip()
    if not platform:
        raise CMIFImportError(
            "cmif_validation_error",
            "source_platform must not be blank",
            status_code=422,
            details={"field": "source_platform"},
        )
    if len(platform) > 30:
        raise CMIFImportError(
            "cmif_validation_error",
            "source_platform must be at most 30 characters",
            status_code=422,
            details={"field": "source_platform"},
        )
    code = (currency or "").strip().upper()
    if not _CURRENCY_RE.fullmatch(code):
        raise CMIFImportError(
            "cmif_validation_error",
            "currency must be a three-letter ISO 4217 code",
            status_code=422,
            details={"field": "currency"},
        )
    return platform, code


async def _require_active_entity(
    db: AsyncSession, entity_id: uuid.UUID
) -> Entity:
    entity = await db.get(Entity, entity_id)
    if entity is None or not getattr(entity, "is_active", False):
        raise CMIFImportError(
            "cmif_entity_not_found",
            f"entity {entity_id} does not exist or is not active",
            status_code=404,
        )
    return entity


async def _find_existing_staged(
    db: AsyncSession,
    entity_id: uuid.UUID,
    bundle_sha256: str,
) -> Optional[CMIFImportBatch]:
    stmt = select(CMIFImportBatch).where(
        CMIFImportBatch.entity_id == entity_id,
        CMIFImportBatch.bundle_sha256 == bundle_sha256,
        CMIFImportBatch.status == "staged",
    )
    result = await db.execute(stmt)
    return result.scalars().first()


# ---------------------------------------------------------------------------
# Archive handling
# ---------------------------------------------------------------------------


def _invalid_archive(message: str, **details: Any) -> CMIFImportError:
    return CMIFImportError(
        "cmif_invalid_archive",
        message,
        status_code=422,
        details=details or None,
    )


def _validate_entry_name(name: str) -> None:
    normalized = (name or "").replace("\\", "/")
    if not normalized:
        raise _invalid_archive("archive contains an entry with an empty name")
    if normalized.startswith("/") or _DRIVE_RE.match(normalized):
        raise _invalid_archive(
            f"archive entry {name!r} is an absolute path",
            file=name,
        )
    if "\x00" in normalized:
        raise _invalid_archive(
            f"archive entry {name!r} contains a NUL byte", file=name
        )
    if any(segment == ".." for segment in normalized.split("/")):
        raise _invalid_archive(
            f"archive entry {name!r} contains a parent-directory segment",
            file=name,
        )


def _read_bundle_archive(
    bundle_bytes: bytes,
    supplied_manifest_hash: Optional[str],
) -> tuple[dict[str, bytes], Optional[str]]:
    """Read and sanity-check the ZIP; return recognised CSV bytes + manifest hash."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(bundle_bytes))
    except Exception as exc:  # noqa: BLE001 — corrupt/unreadable zip
        raise _invalid_archive(
            f"bundle is not a readable ZIP archive: {exc}"
        ) from exc

    with archive:
        try:
            infos = archive.infolist()
        except Exception as exc:  # noqa: BLE001
            raise _invalid_archive(
                f"bundle is not a readable ZIP archive: {exc}"
            ) from exc

        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise CMIFImportError(
                "cmif_archive_too_large",
                f"archive has {len(infos)} entries; the limit is "
                f"{MAX_ARCHIVE_ENTRIES}",
                status_code=422,
                details={"entries": len(infos), "limit": MAX_ARCHIVE_ENTRIES},
            )

        declared_total = 0
        csv_files: dict[str, bytes] = {}
        manifest_bytes: Optional[bytes] = None
        seen_basenames: set[str] = set()

        for info in infos:
            name = info.filename
            _validate_entry_name(name)
            if info.flag_bits & 0x1:
                raise _invalid_archive(
                    f"archive entry {name!r} is encrypted", file=name
                )
            mode = (info.external_attr >> 16) & 0o170000
            if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise _invalid_archive(
                    f"archive entry {name!r} is not a regular file or directory",
                    file=name,
                )
            if info.is_dir() or mode == stat.S_IFDIR:
                continue

            if info.file_size > MAX_FILE_BYTES:
                raise CMIFImportError(
                    "cmif_archive_too_large",
                    f"archive entry {name!r} is {info.file_size} bytes; "
                    f"the per-file limit is {MAX_FILE_BYTES}",
                    status_code=422,
                    details={
                        "file": name,
                        "size": info.file_size,
                        "limit": MAX_FILE_BYTES,
                    },
                )
            declared_total += info.file_size
            if declared_total > MAX_TOTAL_BYTES:
                raise CMIFImportError(
                    "cmif_archive_too_large",
                    f"archive expands to more than {MAX_TOTAL_BYTES} bytes",
                    status_code=422,
                    details={"limit": MAX_TOTAL_BYTES},
                )

            normalized = name.replace("\\", "/")
            basename = normalized.rsplit("/", 1)[-1]
            is_csv = basename.lower().endswith(".csv")
            is_manifest = basename == "manifest.json"
            if not is_csv and not is_manifest:
                continue

            if basename in seen_basenames:
                raise CMIFImportError(
                    "cmif_duplicate_file",
                    f"duplicate file basename in archive: {basename}",
                    status_code=422,
                    details={"file": basename},
                )
            seen_basenames.add(basename)

            if is_csv and basename not in RECOGNISED_CSV_FILES:
                raise CMIFImportError(
                    "cmif_unknown_file",
                    f"unrecognised CSV file in CMIF archive: {name}",
                    status_code=422,
                    details={"file": name, "basename": basename},
                )

            try:
                with archive.open(info) as handle:
                    data = handle.read(MAX_FILE_BYTES + 1)
            except Exception as exc:  # noqa: BLE001 — corrupt/encrypted entry
                raise _invalid_archive(
                    f"archive entry {name!r} could not be read: {exc}",
                    file=name,
                ) from exc
            if len(data) > MAX_FILE_BYTES:
                raise CMIFImportError(
                    "cmif_archive_too_large",
                    f"archive entry {name!r} exceeds the per-file limit "
                    f"of {MAX_FILE_BYTES} bytes",
                    status_code=422,
                    details={
                        "file": name,
                        "limit": MAX_FILE_BYTES,
                    },
                )

            if is_manifest:
                manifest_bytes = data
            else:
                csv_files[basename] = data

        missing = [
            filename
            for filename in REQUIRED_FILE_HEADERS
            if filename not in csv_files
        ]
        if missing:
            errors = [
                {
                    "code": "cmif_missing_file",
                    "file": filename,
                    "row": None,
                    "message": f"missing required CMIF file {filename}",
                }
                for filename in missing
            ]
            raise CMIFImportError(
                "cmif_missing_file",
                f"missing required CMIF file(s): {', '.join(missing)}",
                status_code=422,
                details={"errors": errors, "missing_files": missing},
            )

    actual_manifest_hash = (
        hashlib.sha256(manifest_bytes).hexdigest()
        if manifest_bytes is not None
        else None
    )
    supplied = (supplied_manifest_hash or "").strip() or None
    if actual_manifest_hash is not None:
        if supplied is not None and supplied != actual_manifest_hash:
            raise CMIFImportError(
                "cmif_manifest_hash_mismatch",
                "supplied manifest_hash does not match the archive's "
                "manifest.json",
                status_code=422,
                details={
                    "supplied": supplied,
                    "actual": actual_manifest_hash,
                },
            )
        stored_manifest = supplied or actual_manifest_hash
    else:
        stored_manifest = supplied
    return csv_files, stored_manifest


def _bundle_sha256(csv_files: dict[str, bytes]) -> str:
    lines = sorted(
        f"{filename}:{hashlib.sha256(data).hexdigest()}\n"
        for filename, data in csv_files.items()
    )
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# CSV parsing
# ---------------------------------------------------------------------------


def _is_blank_row(row: dict[Any, Any]) -> bool:
    return all(
        value is None or str(value).strip() == ""
        for value in row.values()
    )


def _expected_header(filename: str) -> Optional[tuple[str, ...]]:
    if filename in REQUIRED_FILE_HEADERS:
        return REQUIRED_FILE_HEADERS[filename]
    if filename in OPTIONAL_FILE_HEADERS:
        return OPTIONAL_FILE_HEADERS[filename]
    return None


def _parse_csv_rows(
    filename: str, raw: bytes
) -> list[tuple[int, dict[str, str]]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CMIFImportError(
            "cmif_invalid_archive",
            f"{filename} is not valid UTF-8 text: {exc}",
            status_code=422,
            details={"file": filename},
        ) from exc

    stream = io.StringIO(text, newline="")
    try:
        reader = csv.DictReader(stream)
        fieldnames = list(reader.fieldnames or [])
    except csv.Error as exc:
        raise CMIFImportError(
            "cmif_invalid_archive",
            f"{filename} is not a readable CSV: {exc}",
            status_code=422,
            details={"file": filename},
        ) from exc

    expected = _expected_header(filename)
    if expected is None:
        # tax_codes.csv: any non-empty header is accepted.
        if not fieldnames or not any(name.strip() for name in fieldnames):
            raise CMIFImportError(
                "cmif_bad_header",
                f"{filename} has no CSV header",
                status_code=422,
                details={"file": filename, "missing_columns": [], "unexpected_columns": []},
            )
    else:
        expected_set = set(expected)
        actual_set = set(fieldnames)
        missing = sorted(expected_set - actual_set)
        unexpected = sorted(actual_set - expected_set)
        duplicates = sorted(
            {name for name in fieldnames if fieldnames.count(name) > 1}
        )
        if (
            not fieldnames
            or missing
            or unexpected
            or len(fieldnames) != len(expected)
        ):
            detail_unexpected = sorted(set(unexpected) | set(duplicates))
            raise CMIFImportError(
                "cmif_bad_header",
                f"{filename} header is invalid: missing "
                f"{missing or []}, unexpected {detail_unexpected or []}",
                status_code=422,
                details={
                    "file": filename,
                    "missing_columns": missing,
                    "unexpected_columns": detail_unexpected,
                },
            )

    rows: list[tuple[int, dict[str, str]]] = []
    try:
        for row in reader:
            if _is_blank_row(row):
                continue
            normalised: dict[str, str] = {}
            for name in fieldnames:
                value = row.get(name)
                normalised[name] = "" if value is None else str(value)
            rows.append((len(rows) + 1, normalised))
    except csv.Error as exc:
        raise CMIFImportError(
            "cmif_invalid_archive",
            f"{filename} is not a readable CSV: {exc}",
            status_code=422,
            details={"file": filename},
        ) from exc
    return rows


def _parse_all_csv(
    csv_files: dict[str, bytes],
) -> dict[str, list[tuple[int, dict[str, str]]]]:
    parsed: dict[str, list[tuple[int, dict[str, str]]]] = {}
    for filename in RECOGNISED_CSV_ORDER:
        if filename in csv_files:
            parsed[filename] = _parse_csv_rows(filename, csv_files[filename])
    return parsed


# ---------------------------------------------------------------------------
# Row validation
# ---------------------------------------------------------------------------


def _text(row: dict[str, str], key: str) -> str:
    value = row.get(key)
    if value is None:
        return ""
    return str(value).strip()


def _parse_int(raw: str) -> Optional[int]:
    text = (raw or "").strip()
    if not _INT_RE.fullmatch(text):
        return None
    return int(text)


def _parse_date(raw: str) -> Optional[date]:
    text = (raw or "").strip()
    if not _DATE_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _normalise_currency(raw: str) -> Optional[str]:
    text = (raw or "").strip().upper()
    if _CURRENCY_RE.fullmatch(text):
        return text
    return None


def _validate_rows(
    parsed: dict[str, list[tuple[int, dict[str, str]]]],
    cutover_date: date,
    collector: _ErrorCollector,
) -> None:
    coa_codes: set[str] = set()
    contact_keys: set[str] = set()
    opening_item_ids: set[str] = set()
    references: list[tuple[str, int, str, str, str]] = []

    # ---- coa_accounts.csv -------------------------------------------------
    seen_codes: set[str] = set()
    for row_num, row in parsed.get("coa_accounts.csv", []):
        code = _text(row, "account_code")
        if not code:
            collector.add(
                "cmif_missing_field",
                "coa_accounts.csv",
                row_num,
                "account_code must not be blank",
            )
            continue
        if code in seen_codes:
            collector.add(
                "cmif_duplicate_key",
                "coa_accounts.csv",
                row_num,
                f"duplicate account_code {code!r}",
            )
        seen_codes.add(code)
        coa_codes.add(code)

    # ---- contacts.csv -----------------------------------------------------
    seen_contacts: set[str] = set()
    for row_num, row in parsed.get("contacts.csv", []):
        external_id = _text(row, "external_id")
        if not external_id:
            collector.add(
                "cmif_missing_field",
                "contacts.csv",
                row_num,
                "external_id must not be blank",
            )
        else:
            if external_id in seen_contacts:
                collector.add(
                    "cmif_duplicate_key",
                    "contacts.csv",
                    row_num,
                    f"duplicate contact external_id {external_id!r}",
                )
            seen_contacts.add(external_id)
            contact_keys.add(external_id)
        currency_raw = _text(row, "currency")
        if currency_raw and _normalise_currency(currency_raw) is None:
            collector.add(
                "cmif_invalid_currency",
                "contacts.csv",
                row_num,
                f"currency {currency_raw!r} must be a three-letter code",
            )

    # ---- opening_tb_lines.csv --------------------------------------------
    tb_debits = 0
    tb_credits = 0
    tb_amounts_valid = True
    seen_tb_keys: set[tuple[str, str]] = set()
    for row_num, row in parsed.get("opening_tb_lines.csv", []):
        code = _text(row, "account_code")
        if not code:
            collector.add(
                "cmif_missing_field",
                "opening_tb_lines.csv",
                row_num,
                "account_code must not be blank",
            )
        else:
            references.append(
                ("opening_tb_lines.csv", row_num, "account_code", code, "account")
            )
        currency_norm = _normalise_currency(_text(row, "currency"))
        if currency_norm is None:
            collector.add(
                "cmif_invalid_currency",
                "opening_tb_lines.csv",
                row_num,
                "currency must be a three-letter code",
            )
        key = (code, currency_norm or _text(row, "currency"))
        if key in seen_tb_keys:
            collector.add(
                "cmif_duplicate_key",
                "opening_tb_lines.csv",
                row_num,
                f"duplicate opening TB line for {key!r}",
            )
        seen_tb_keys.add(key)

        debit = _parse_int(_text(row, "debit"))
        credit = _parse_int(_text(row, "credit"))
        line_valid = True
        if debit is None or debit < 0:
            collector.add(
                "cmif_invalid_amount",
                "opening_tb_lines.csv",
                row_num,
                "debit must be a non-negative integer",
            )
            line_valid = False
        if credit is None or credit < 0:
            collector.add(
                "cmif_invalid_amount",
                "opening_tb_lines.csv",
                row_num,
                "credit must be a non-negative integer",
            )
            line_valid = False
        if line_valid:
            tb_debits += debit
            tb_credits += credit
        else:
            tb_amounts_valid = False

    # ---- open_ar_items.csv / open_ap_items.csv ---------------------------
    for filename in ("open_ar_items.csv", "open_ap_items.csv"):
        for row_num, row in parsed.get(filename, []):
            _validate_ar_ap_row(
                filename,
                row_num,
                row,
                cutover_date,
                collector,
                opening_item_ids,
                references,
            )

    # ---- uncleared_bank.csv ----------------------------------------------
    for row_num, row in parsed.get("uncleared_bank.csv", []):
        external_id = _text(row, "external_id")
        if not external_id:
            collector.add(
                "cmif_missing_field",
                "uncleared_bank.csv",
                row_num,
                "external_id must not be blank",
            )
        else:
            if external_id in opening_item_ids:
                collector.add(
                    "cmif_duplicate_key",
                    "uncleared_bank.csv",
                    row_num,
                    f"duplicate opening item external_id {external_id!r}",
                )
            else:
                opening_item_ids.add(external_id)
        kind = _text(row, "kind")
        if kind not in BANK_KINDS:
            collector.add(
                "cmif_invalid_enum",
                "uncleared_bank.csv",
                row_num,
                f"kind {kind!r} must be one of {sorted(BANK_KINDS)}",
            )
        bank_code = _text(row, "bank_account_code")
        if not bank_code:
            collector.add(
                "cmif_missing_field",
                "uncleared_bank.csv",
                row_num,
                "bank_account_code must not be blank",
            )
        else:
            references.append(
                (
                    "uncleared_bank.csv",
                    row_num,
                    "bank_account_code",
                    bank_code,
                    "account",
                )
            )
        issue_raw = _text(row, "issue_date")
        issue = _parse_date(issue_raw)
        if issue is None:
            collector.add(
                "cmif_invalid_date",
                "uncleared_bank.csv",
                row_num,
                f"issue_date {issue_raw!r} must be YYYY-MM-DD",
            )
        elif issue > cutover_date:
            collector.add(
                "cmif_date_after_cutover",
                "uncleared_bank.csv",
                row_num,
                f"issue_date {issue.isoformat()} is after cutover_date "
                f"{cutover_date.isoformat()}",
            )
        amount = _parse_int(_text(row, "amount_minor"))
        if amount is None or amount <= 0:
            collector.add(
                "cmif_invalid_amount",
                "uncleared_bank.csv",
                row_num,
                "amount_minor must be an integer greater than zero",
            )

    # ---- fixed_assets.csv -------------------------------------------------
    seen_assets: set[str] = set()
    for row_num, row in parsed.get("fixed_assets.csv", []):
        external_id = _text(row, "external_id")
        if not external_id:
            collector.add(
                "cmif_missing_field",
                "fixed_assets.csv",
                row_num,
                "external_id must not be blank",
            )
        else:
            if external_id in seen_assets:
                collector.add(
                    "cmif_duplicate_key",
                    "fixed_assets.csv",
                    row_num,
                    f"duplicate fixed asset external_id {external_id!r}",
                )
            seen_assets.add(external_id)
        acquired_raw = _text(row, "acquired_date")
        if acquired_raw:
            acquired = _parse_date(acquired_raw)
            if acquired is None:
                collector.add(
                    "cmif_invalid_date",
                    "fixed_assets.csv",
                    row_num,
                    f"acquired_date {acquired_raw!r} must be YYYY-MM-DD",
                )
            elif acquired > cutover_date:
                collector.add(
                    "cmif_date_after_cutover",
                    "fixed_assets.csv",
                    row_num,
                    f"acquired_date {acquired.isoformat()} is after "
                    f"cutover_date {cutover_date.isoformat()}",
                )
        for field in (
            "cost_minor",
            "opening_nbv_minor",
            "residual_value_minor",
            "useful_life_months",
        ):
            if _parse_int(_text(row, field)) is None:
                collector.add(
                    "cmif_invalid_amount",
                    "fixed_assets.csv",
                    row_num,
                    f"{field} must be an integer",
                )
        method = _text(row, "method")
        if method not in FIXED_ASSET_METHODS:
            collector.add(
                "cmif_invalid_enum",
                "fixed_assets.csv",
                row_num,
                f"method {method!r} must be one of "
                f"{sorted(FIXED_ASSET_METHODS)}",
            )
        for field in ("asset_account", "dep_account"):
            value = _text(row, field)
            if value:
                references.append(
                    ("fixed_assets.csv", row_num, field, value, "account")
                )
        if _normalise_currency(_text(row, "currency")) is None:
            collector.add(
                "cmif_invalid_currency",
                "fixed_assets.csv",
                row_num,
                "currency must be a three-letter code",
            )

    # ---- scheduled_postings.csv -------------------------------------------
    seen_schedules: set[tuple[str, Any]] = set()
    for row_num, row in parsed.get("scheduled_postings.csv", []):
        schedule_id = _text(row, "schedule_id")
        if not schedule_id:
            collector.add(
                "cmif_missing_field",
                "scheduled_postings.csv",
                row_num,
                "schedule_id must not be blank",
            )
        sequence = _parse_int(_text(row, "sequence"))
        if sequence is None:
            collector.add(
                "cmif_invalid_amount",
                "scheduled_postings.csv",
                row_num,
                "sequence must be an integer",
            )
        schedule_key = (
            schedule_id,
            sequence if sequence is not None else _text(row, "sequence"),
        )
        if schedule_key in seen_schedules:
            collector.add(
                "cmif_duplicate_key",
                "scheduled_postings.csv",
                row_num,
                f"duplicate schedule posting {schedule_key!r}",
            )
        seen_schedules.add(schedule_key)
        parent_kind = _text(row, "parent_kind")
        if parent_kind not in PARENT_KINDS:
            collector.add(
                "cmif_invalid_enum",
                "scheduled_postings.csv",
                row_num,
                f"parent_kind {parent_kind!r} must be one of "
                f"{sorted(PARENT_KINDS)}",
            )
        posting_raw = _text(row, "posting_date")
        posting_date = _parse_date(posting_raw)
        if posting_date is None:
            collector.add(
                "cmif_invalid_date",
                "scheduled_postings.csv",
                row_num,
                f"posting_date {posting_raw!r} must be YYYY-MM-DD",
            )
        elif posting_date <= cutover_date:
            collector.add(
                "cmif_date_after_cutover",
                "scheduled_postings.csv",
                row_num,
                f"posting_date {posting_date.isoformat()} must be after "
                f"cutover_date {cutover_date.isoformat()}",
            )
        for field in ("debit_account", "credit_account"):
            value = _text(row, field)
            if not value:
                collector.add(
                    "cmif_missing_field",
                    "scheduled_postings.csv",
                    row_num,
                    f"{field} must not be blank",
                )
            else:
                references.append(
                    (
                        "scheduled_postings.csv",
                        row_num,
                        field,
                        value,
                        "account",
                    )
                )
        for field in ("amount_minor", "schedule_total_minor"):
            if _parse_int(_text(row, field)) is None:
                collector.add(
                    "cmif_invalid_amount",
                    "scheduled_postings.csv",
                    row_num,
                    f"{field} must be an integer",
                )
        if _normalise_currency(_text(row, "currency")) is None:
            collector.add(
                "cmif_invalid_currency",
                "scheduled_postings.csv",
                row_num,
                "currency must be a three-letter code",
            )

    # ---- dimensions.csv ---------------------------------------------------
    seen_dimensions: set[tuple[str, str]] = set()
    for row_num, row in parsed.get("dimensions.csv", []):
        source_type = _text(row, "source_type")
        if source_type not in DIMENSION_SOURCE_TYPES:
            collector.add(
                "cmif_invalid_enum",
                "dimensions.csv",
                row_num,
                f"source_type {source_type!r} must be one of "
                f"{sorted(DIMENSION_SOURCE_TYPES)}",
            )
        source_value = _text(row, "source_value")
        if not source_value:
            collector.add(
                "cmif_missing_field",
                "dimensions.csv",
                row_num,
                "source_value must not be blank",
            )
        dimension_key = (source_type, source_value)
        if dimension_key in seen_dimensions:
            collector.add(
                "cmif_duplicate_key",
                "dimensions.csv",
                row_num,
                f"duplicate dimension {dimension_key!r}",
            )
        seen_dimensions.add(dimension_key)

    # ---- stock_valuation.csv ---------------------------------------------
    seen_stock: set[str] = set()
    for row_num, row in parsed.get("stock_valuation.csv", []):
        item_id = _text(row, "item_id")
        if not item_id:
            collector.add(
                "cmif_missing_field",
                "stock_valuation.csv",
                row_num,
                "item_id must not be blank",
            )
        else:
            if item_id in seen_stock:
                collector.add(
                    "cmif_duplicate_key",
                    "stock_valuation.csv",
                    row_num,
                    f"duplicate stock_valuation item_id {item_id!r}",
                )
            seen_stock.add(item_id)
        quantity_raw = _text(row, "quantity")
        quantity_ok = False
        if _QUANTITY_RE.fullmatch(quantity_raw):
            try:
                quantity_ok = Decimal(quantity_raw) > 0
            except Exception:  # noqa: BLE001 — regex already constrains shape
                quantity_ok = False
        if not quantity_ok:
            collector.add(
                "cmif_invalid_amount",
                "stock_valuation.csv",
                row_num,
                "quantity must be a positive number with at most 4 "
                "decimal places",
            )
        for field in ("unit_cost_minor", "valuation_minor"):
            value = _parse_int(_text(row, field))
            if value is None or value < 0:
                collector.add(
                    "cmif_invalid_amount",
                    "stock_valuation.csv",
                    row_num,
                    f"{field} must be a non-negative integer",
                )
        if _normalise_currency(_text(row, "currency")) is None:
            collector.add(
                "cmif_invalid_currency",
                "stock_valuation.csv",
                row_num,
                "currency must be a three-letter code",
            )
        unmanaged = _text(row, "inventory_unmanaged").lower()
        if unmanaged not in UNMANAGED_TRUTHY:
            collector.add(
                "inventory_qualification_missing",
                "stock_valuation.csv",
                row_num,
                "inventory_unmanaged must be true, yes or 1 to qualify "
                "unmanaged stock",
            )

    # ---- references -------------------------------------------------------
    for filename, row_num, field, value, kind in references:
        if kind == "account" and value not in coa_codes:
            collector.add(
                "cmif_unresolved_reference",
                filename,
                row_num,
                f"{field} {value!r} does not resolve to a "
                "coa_accounts.account_code",
            )
        elif kind == "contact" and value not in contact_keys:
            collector.add(
                "cmif_unresolved_reference",
                filename,
                row_num,
                f"contact_id {value!r} does not resolve to a "
                "contacts.external_id",
            )

    # ---- opening TB balance ----------------------------------------------
    if tb_amounts_valid and tb_debits != tb_credits:
        collector.add(
            "cmif_tb_unbalanced",
            "opening_tb_lines.csv",
            None,
            f"opening TB is unbalanced: debits {tb_debits} != "
            f"credits {tb_credits}",
        )


def _validate_ar_ap_row(
    filename: str,
    row_num: int,
    row: dict[str, str],
    cutover_date: date,
    collector: _ErrorCollector,
    opening_item_ids: set[str],
    references: list[tuple[str, int, str, str, str]],
) -> None:
    external_id = _text(row, "external_id")
    if not external_id:
        collector.add(
            "cmif_missing_field",
            filename,
            row_num,
            "external_id must not be blank",
        )
    else:
        if external_id in opening_item_ids:
            collector.add(
                "cmif_duplicate_key",
                filename,
                row_num,
                f"duplicate opening item external_id {external_id!r}",
            )
        else:
            opening_item_ids.add(external_id)

    kind = _text(row, "kind")
    if kind not in AR_AP_KINDS:
        collector.add(
            "cmif_invalid_enum",
            filename,
            row_num,
            f"kind {kind!r} must be one of {sorted(AR_AP_KINDS)}",
        )

    contact_id = _text(row, "contact_id")
    if not contact_id:
        collector.add(
            "cmif_missing_field",
            filename,
            row_num,
            "contact_id must not be blank",
        )
    else:
        references.append((filename, row_num, "contact_id", contact_id, "contact"))

    document_reference = _text(row, "document_reference")
    if not document_reference:
        collector.add(
            "cmif_missing_field",
            filename,
            row_num,
            "document_reference must not be blank",
        )

    issue_raw = _text(row, "issue_date")
    issue = _parse_date(issue_raw)
    if issue is None:
        collector.add(
            "cmif_invalid_date",
            filename,
            row_num,
            f"issue_date {issue_raw!r} must be YYYY-MM-DD",
        )
    elif issue > cutover_date:
        collector.add(
            "cmif_date_after_cutover",
            filename,
            row_num,
            f"issue_date {issue.isoformat()} is after cutover_date "
            f"{cutover_date.isoformat()}",
        )

    due_raw = _text(row, "due_date")
    if due_raw:
        due = _parse_date(due_raw)
        if due is None:
            collector.add(
                "cmif_invalid_date",
                filename,
                row_num,
                f"due_date {due_raw!r} must be YYYY-MM-DD",
            )
        else:
            if due > cutover_date:
                collector.add(
                    "cmif_date_after_cutover",
                    filename,
                    row_num,
                    f"due_date {due.isoformat()} is after cutover_date "
                    f"{cutover_date.isoformat()}",
                )
            if issue is not None and due < issue:
                collector.add(
                    "cmif_invalid_date",
                    filename,
                    row_num,
                    "due_date must be on or after issue_date",
                )

    if _normalise_currency(_text(row, "currency")) is None:
        collector.add(
            "cmif_invalid_currency",
            filename,
            row_num,
            "currency must be a three-letter code",
        )

    amount = _parse_int(_text(row, "amount_minor"))
    if amount is None or amount <= 0:
        collector.add(
            "cmif_invalid_amount",
            filename,
            row_num,
            "amount_minor must be an integer greater than zero",
        )

    tax_code = _text(row, "tax_code")
    if not tax_code:
        collector.add(
            "cmif_missing_field",
            filename,
            row_num,
            "tax_code must not be blank",
        )

    tax_amount = _parse_int(_text(row, "tax_amount_minor"))
    if tax_amount is None or tax_amount < 0:
        collector.add(
            "cmif_invalid_amount",
            filename,
            row_num,
            "tax_amount_minor must be a non-negative integer",
        )

    tax_basis = _text(row, "tax_basis")
    if tax_basis not in TAX_BASES:
        collector.add(
            "cmif_invalid_enum",
            filename,
            row_num,
            f"tax_basis {tax_basis!r} must be one of {sorted(TAX_BASES)}",
        )


def _build_counts(
    parsed: dict[str, list[tuple[int, dict[str, str]]]],
) -> dict[str, Any]:
    files = {
        filename: len(parsed[filename])
        for filename in RECOGNISED_CSV_ORDER
        if filename in parsed
    }
    return {
        "files": files,
        "coa_accounts": len(parsed.get("coa_accounts.csv", [])),
        "contacts": len(parsed.get("contacts.csv", [])),
        "tb_lines": len(parsed.get("opening_tb_lines.csv", [])),
        "open_ar_items": len(parsed.get("open_ar_items.csv", [])),
        "open_ap_items": len(parsed.get("open_ap_items.csv", [])),
        "uncleared_bank": len(parsed.get("uncleared_bank.csv", [])),
        "fixed_assets": len(parsed.get("fixed_assets.csv", [])),
        "scheduled_postings": len(parsed.get("scheduled_postings.csv", [])),
        "dimensions": len(parsed.get("dimensions.csv", [])),
        "stock_valuation": len(parsed.get("stock_valuation.csv", [])),
        "tax_codes": len(parsed.get("tax_codes.csv", [])),
        "inventory_unmanaged": bool(parsed.get("stock_valuation.csv")),
    }


__all__ = [
    "CMIFImportError",
    "CMIFImportService",
    "REQUIRED_FILE_HEADERS",
    "OPTIONAL_FILE_HEADERS",
    "RECOGNISED_CSV_FILES",
]
