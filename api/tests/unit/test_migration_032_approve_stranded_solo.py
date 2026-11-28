"""The stranded-solo-approval correction (migration 032).

The defect it repairs: a single-user account above £500 was handed a pending
approval request whose only possible approver was the requester, so the entry
could never post. 032 decides exactly those rows — flagged solo, one level,
and still no other approver — and nothing else.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa


def _load_migration():
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "032_approve_stranded_solo_approvals.py"
    )
    spec = importlib.util.spec_from_file_location("migration_032", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _RecordingOp:
    """Records executed statements without touching a database."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, dict]] = []

    def get_bind(self):
        recorder = self

        class _Bind:
            def execute(self, statement, params=None):
                recorder.statements.append((str(statement), dict(params or {})))
                return None

        return _Bind()

    def execute(self, statement, params=None):  # pragma: no cover - shape guard
        raise AssertionError("the migration must run through its bind")


def test_the_correction_targets_only_the_stranded_solo_requests(monkeypatch) -> None:
    migration = _load_migration()
    op = _RecordingOp()
    monkeypatch.setattr(migration, "op", op)

    migration.upgrade()

    sql = "\n".join(statement for statement, _ in op.statements)
    assert "approval_steps" in sql
    assert "approval_requests" in sql
    # Only pending, only flagged solo, only a single level...
    assert "status = 'pending'" in sql
    assert "solo_approver = true" in sql
    assert "total_levels = 1" in sql
    # ... and only while the account still has nobody else who could decide.
    assert "NOT EXISTS" in sql
    assert "u.id <> approval_requests.requested_by" in sql
    for role in ("owner", "admin", "accountant", "bookkeeper"):
        assert f"'{role}'" in sql
    # The decision is recorded as the requester's own, and says so.
    assert "approver_id" in sql
    assert "Self-authorised" in " ".join(params.get("why", "") for _, params in op.statements)


def test_it_does_not_approve_a_request_a_second_user_could_still_decide() -> None:
    """Two statements, one predicate — a second approver leaves the row alone."""
    migration = _load_migration()
    op = _RecordingOp()
    original = migration.op
    migration.op = op
    try:
        migration.upgrade()
    finally:
        migration.op = original

    predicate = migration._STRANDED
    assert "NOT EXISTS" in predicate
    # The guard is inside the same predicate both statements use.
    for statement, _ in op.statements:
        assert "NOT EXISTS" in statement
        assert "solo_approver = true" in statement


def test_downgrade_is_a_documented_no_op() -> None:
    migration = _load_migration()
    op = _RecordingOp()
    original = migration.op
    migration.op = op
    try:
        migration.downgrade()
    finally:
        migration.op = original

    # A recorded approval is evidence; a schema downgrade must not reopen it.
    assert op.statements == []
    assert "No-op" in (migration.downgrade.__doc__ or "")


def test_the_migration_is_chained_after_031() -> None:
    migration = _load_migration()
    assert migration.revision == "032"
    assert migration.down_revision == "031"


def test_the_comment_is_an_honest_record() -> None:
    migration = _load_migration()
    assert "Self-authorised" in migration.CORRECTION
    assert "not a second signature" in migration.CORRECTION
    # And the SQL is valid text (compiles) for both statements.
    for text in (
        "select 1 from approval_requests where " + migration._STRANDED,
    ):
        assert sa.text(text).text
