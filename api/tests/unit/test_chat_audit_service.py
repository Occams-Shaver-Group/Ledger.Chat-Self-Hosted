"""F71 — the chat audit chain verifies, and tampering is visible."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from src.services.chat_audit_service import _digest, verify_session


def _turn(
    session_id: str,
    prev_hash: str | None,
    role: str,
    content: str,
    payload: dict | None,
    transaction_id: uuid.UUID | None,
    created_at: datetime,
) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id,
        prev_hash=prev_hash,
        hash=_digest(
            prev_hash=prev_hash,
            session_id=session_id,
            role=role,
            content=content,
            payload=payload,
            transaction_id=transaction_id,
            created_at=created_at,
        ),
        role=role,
        content=content,
        payload=payload,
        transaction_id=transaction_id,
        created_at=created_at,
    )


def _chain() -> list[SimpleNamespace]:
    session = "session-1"
    start = datetime(2026, 12, 1, 19, 51, tzinfo=timezone.utc)
    first = _turn(
        session,
        None,
        "user",
        "bought office supplies for 2500 EUR including 19% VAT",
        None,
        None,
        start,
    )
    second = _turn(
        session,
        first.hash,
        "assistant",
        "preview: card-purchase",
        {"status": "preview", "preview": {"transaction_id": "abc"}},
        uuid.uuid4(),
        start + timedelta(seconds=1),
    )
    return [first, second]


def test_a_valid_chain_verifies() -> None:
    assert verify_session(_chain()) is True


def test_editing_a_turn_breaks_the_chain() -> None:
    turns = _chain()
    turns[1].content = "preview: something else"
    assert verify_session(turns) is False


def test_reordering_turns_breaks_the_chain() -> None:
    turns = _chain()
    assert verify_session([turns[1], turns[0]]) is False


def test_audit_references_are_not_foreign_keys() -> None:
    """Deleting a draft must not rewrite (and so invalidate) its audit row."""
    from src.models.chat_turn import OrchestratorTurn

    for column in ("user_id", "entity_id", "transaction_id"):
        assert not OrchestratorTurn.__table__.c[column].foreign_keys
