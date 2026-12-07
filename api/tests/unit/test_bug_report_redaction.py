"""M5 — the public issue metadata and the stored context are redacted.

The prose, notes, route and console were already redacted, but the fenced
metadata block serialised ``user_agent``/``entity_id`` (context-derived) and
the reporter's email verbatim, and ``submit`` stored the browser's raw context.
Both are disclosures from a repository that is public and a table that a
support workflow reads.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.services import bug_report_service as svc
from src.services.triage_service import TriageVerdict
from tests.unit.test_bug_report_service import FakeDB

SECRET_IN_UA = "Mozilla/5.0 Authorization: Bearer abcdef1234567890abcdef"
SECRET_IN_ENTITY = "entity-1 api_key: sk-abcdefghijklmnopqrstuvwx"


def _report(**overrides) -> SimpleNamespace:
    base = dict(
        id=uuid.uuid4(),
        notes="The invoice list does not refresh.",
        context={
            "route": "/",
            "app_version": "1320608",
            "api_version": "0.1.0",
            "user_agent": SECRET_IN_UA,
            "entity_id": SECRET_IN_ENTITY,
            "console": ["token: Bearer abcdef1234567890abcdef"],
            "requests": [{"method": "GET", "url": "/api/invoices", "status": 500}],
            "reported_at": "2026-11-29T14:00:00Z",
        },
        status="filed",
        fingerprint="f" * 64,
        risk_score=0.03,
        triage_layer="jev",
        issue_number=None,
        issue_url=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _verdict() -> TriageVerdict:
    return TriageVerdict("file", 0.03, "jev", "JEV scored this as a defect report")


def _meta(body: str) -> dict:
    return json.loads(body.split("```json katra-bug-report-meta", 1)[1].split("```", 1)[0])


def test_every_metadata_value_is_redacted() -> None:
    payload = svc.build_issue(_report(), _verdict(), user=SimpleNamespace(email="o@example.com"))

    meta = _meta(payload["body"])
    assert "abcdef1234567890abcdef" not in json.dumps(meta)
    assert "sk-abcdefghijklmnopqrstuvwx" not in json.dumps(meta)
    assert "<redacted" in meta["user_agent"]
    assert "<redacted" in meta["entity_id"]


def test_the_reporter_email_is_not_published_when_the_service_files_it(
    monkeypatch,
) -> None:
    # The public identifier is an HMAC under this deployment secret; without
    # one the field is omitted entirely (an unsalted digest is reversible).
    monkeypatch.setenv(svc.REPORTER_HMAC_ENV, "test-deployment-secret")
    payload = svc.build_issue(
        _report(),
        _verdict(),
        user=SimpleNamespace(email="o@example.com"),
        hash_reporter=True,
    )

    meta = _meta(payload["body"])
    assert meta["reported_by"] != "o@example.com"
    assert "o@example.com" not in payload["body"]
    assert len(meta["reported_by"]) == 32
    # Stable, so two reports by the same person correlate without the address.
    again = _meta(
        svc.build_issue(
            _report(),
            _verdict(),
            user=SimpleNamespace(email="O@Example.com "),
            hash_reporter=True,
        )["body"]
    )
    assert again["reported_by"] == meta["reported_by"]


def test_the_user_agent_is_still_bounded_in_the_metadata_block() -> None:
    report = _report()
    report.context = {**report.context, "user_agent": "x" * 900}

    meta = _meta(svc.build_issue(report, _verdict())["body"])

    assert len(meta["user_agent"]) == svc.USER_AGENT_MAX


@pytest.mark.asyncio
async def test_submit_stores_the_redacted_context() -> None:
    db = FakeDB()
    context = {
        "console": ["token: Bearer abcdef1234567890abcdef", "TypeError: null"],
        "requests": [{"method": "GET", "url": "/api/x", "status": 500}],
        "user_agent": SECRET_IN_UA,
        "entity_id": "e1",
    }

    with patch.object(svc, "_rate_limited", AsyncMock(return_value=False)), patch.object(
        svc, "_recent_duplicate", AsyncMock(return_value=None)
    ), patch.object(
        svc, "triage", AsyncMock(return_value=TriageVerdict("hold", None, "jev", "x"))
    ):
        report = await svc.submit(db, user=SimpleNamespace(id=uuid.uuid4(), email="o@example.com"), notes="broken", context=context)

    stored = json.dumps(report.context)
    assert "abcdef1234567890abcdef" not in stored
    assert "<redacted" in stored
    # The evidence itself is preserved.
    assert "TypeError: null" in stored
    assert "/api/x" in stored


@pytest.mark.asyncio
async def test_submit_publishes_a_hashed_reporter_not_the_email(monkeypatch) -> None:
    monkeypatch.setenv(svc.REPORTER_HMAC_ENV, "test-deployment-secret")
    db = FakeDB()
    captured: list[dict] = []

    async def _issue(payload):
        captured.append(payload)
        return None, None, "transport down"

    with patch.object(svc, "_rate_limited", AsyncMock(return_value=False)), patch.object(
        svc, "_recent_duplicate", AsyncMock(return_value=None)
    ), patch.object(
        svc, "triage", AsyncMock(return_value=_verdict())
    ), patch.object(
        svc, "file_issue", _issue
    ), patch.object(
        svc, "send_email", AsyncMock()
    ):
        await svc.submit(
            db,
            user=SimpleNamespace(id=uuid.uuid4(), email="owner@example.com"),
            notes="The list does not refresh",
            context={"route": "/"},
        )

    body = captured[0]["body"]
    assert "owner@example.com" not in body
    assert _meta(body)["reported_by"] is not None


def test_financial_identifiers_are_redacted_from_notes_and_console() -> None:
    text = (
        "IBAN GB33BUKB20201555555555\n"
        "account_number=12345678 sort_code: 20-00-00\n"
        "vat_number: GB123456789 card_number=4111111111111111"
    )
    cleaned = svc.redact(text)

    for raw in (
        "GB33BUKB20201555555555",
        "12345678",
        "20-00-00",
        "GB123456789",
        "4111111111111111",
    ):
        assert raw not in cleaned
    assert "<redacted-financial>" in cleaned


def test_financial_context_keys_are_redacted_even_without_a_pattern() -> None:
    cleaned = svc.redact_context(
        {
            "route": "/bank",
            "account_number": "12345678",
            "nested": {"sort_code": "20-00-00", "note": "visible"},
        }
    )

    assert cleaned["account_number"] == "<redacted-financial>"
    assert cleaned["nested"]["sort_code"] == "<redacted-financial>"
    assert cleaned["nested"]["note"] == "visible"
