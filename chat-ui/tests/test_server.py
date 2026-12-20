# /Users/johnpellew/agentic-accounting-v3/chat-ui/tests/test_server.py

"""Contract F7 — chat-ui server forwarding endpoints.

FastAPI TestClient against the chat-ui app with the upstream httpx client
replaced by a MockTransport at the module seam (server._upstream_client).
No live accounting API is needed: the mock transport records each request
and returns canned responses, and the forwarding endpoints must pass the
status code and JSON straight through — with a 502 when upstream fails.
"""

from __future__ import annotations

import ast
import json
import logging
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

# chat-ui/server.py is a plain module next to this repo's chat-ui directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest
from fastapi.testclient import TestClient

import server

MESSAGE_BODY = {"message": "Supplier invoice INV-1 for £120"}
TX_BODY = {"transaction_id": "8f0b3c9a-1111-4a2b-9c3d-000000000001"}


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI TestClient with a session cookie.

    Every /api route requires a session; the suite-wide cookie stands in for
    a logged-in user (the API validates the token itself).
    """
    return TestClient(server.app, cookies={"aa_session": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"})


@pytest.fixture
def upstream(monkeypatch):
    """Replace the upstream client with a MockTransport recording requests.

    Returns the captured requests list.
    """
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "method": request.method,
                "path": request.url.path,
                "body": request.content.decode(),
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_upstream_client", client)
    monkeypatch.setattr(server, "_llm_upstream_client", client)
    return captured


def _set_transport(monkeypatch, handler) -> None:
    """Point both seams at a MockTransport with the given handler."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_upstream_client", client)
    monkeypatch.setattr(server, "_llm_upstream_client", client)


@pytest.fixture
def admin(monkeypatch) -> None:
    """Admit the caller past the deployment-settings guard (SEC-F2).

    These tests are about what the settings endpoints DO, not who may call
    them; the guard itself is pinned in tests/test_admin_settings_guard.py
    against a real identity lookup.
    """

    async def _admit() -> None:
        return None

    monkeypatch.setattr(server, "_require_admin", _admit)


# ---------------------------------------------------------------------------
# Forwarding — path / method / body / status / JSON pass-through
# ---------------------------------------------------------------------------


def test_message_forwards_path_body_and_json(client: TestClient, upstream) -> None:
    resp = client.post("/api/orchestrator/message", json=MESSAGE_BODY)

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "POST"
    assert echo["path"] == "/api/v1/orchestrator/message"
    assert json.loads(echo["body"]) == MESSAGE_BODY
    req = upstream[0]
    assert req.method == "POST"
    assert req.url.path == "/api/v1/orchestrator/message"
    assert json.loads(req.content) == MESSAGE_BODY


def test_approve_forwards_path_and_body(client: TestClient, upstream) -> None:
    resp = client.post("/api/orchestrator/approve", json=TX_BODY)

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "POST"
    assert echo["path"] == "/api/v1/orchestrator/approve"
    assert json.loads(echo["body"]) == TX_BODY
    assert upstream[0].url.path == "/api/v1/orchestrator/approve"


def test_reject_forwards_path_and_body(client: TestClient, upstream) -> None:
    resp = client.post("/api/orchestrator/reject", json=TX_BODY)

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "POST"
    assert echo["path"] == "/api/v1/orchestrator/reject"
    assert json.loads(echo["body"]) == TX_BODY
    assert upstream[0].url.path == "/api/v1/orchestrator/reject"


def test_pending_forwards_get_without_body(client: TestClient, upstream) -> None:
    resp = client.get("/api/orchestrator/pending")

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "GET"
    assert echo["path"] == "/api/v1/orchestrator/pending"
    assert echo["body"] == ""
    req = upstream[0]
    assert req.method == "GET"
    assert req.url.path == "/api/v1/orchestrator/pending"


def test_pending_forwards_entity_id_query_param(
    client: TestClient, upstream
) -> None:
    """Contract F20: the browser's ?entity_id= passes through to the
    upstream orchestrator route untouched."""
    resp = client.get(
        "/api/orchestrator/pending",
        params={"entity_id": "8f0b3c9a-2222-4a2b-9c3d-000000000002"},
    )

    assert resp.status_code == 200
    assert upstream[0].url.path == "/api/v1/orchestrator/pending"
    assert (
        upstream[0].url.params.get("entity_id")
        == "8f0b3c9a-2222-4a2b-9c3d-000000000002"
    )


def test_approve_forwards_entity_id_query_param(
    client: TestClient, upstream
) -> None:
    resp = client.post(
        "/api/orchestrator/approve",
        json=TX_BODY,
        params={"entity_id": "8f0b3c9a-3333-4a2b-9c3d-000000000003"},
    )

    assert resp.status_code == 200
    assert upstream[0].url.path == "/api/v1/orchestrator/approve"
    assert (
        upstream[0].url.params.get("entity_id")
        == "8f0b3c9a-3333-4a2b-9c3d-000000000003"
    )
    assert json.loads(upstream[0].content) == TX_BODY


# ---------------------------------------------------------------------------
# Pass-through of upstream error status + JSON (no mock fallback)
# ---------------------------------------------------------------------------


def test_upstream_error_status_and_json_passthrough(client: TestClient, monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422, json={"type": "invalid_facts", "message": "vat_rate must be an enum"}
        )

    _set_transport(monkeypatch, handler)
    resp = client.post("/api/orchestrator/message", json=MESSAGE_BODY)

    assert resp.status_code == 422
    assert resp.json() == {"type": "invalid_facts", "message": "vat_rate must be an enum"}


def test_upstream_not_found_passthrough(client: TestClient, monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Transaction not found"})

    _set_transport(monkeypatch, handler)
    resp = client.post("/api/orchestrator/approve", json=TX_BODY)

    assert resp.status_code == 404
    assert resp.json() == {"detail": "Transaction not found"}


def test_upstream_non_json_body_wrapped_as_detail(client: TestClient, monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"plain upstream text")

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/orchestrator/pending")

    assert resp.status_code == 200
    assert resp.json() == {"detail": "plain upstream text"}


# ---------------------------------------------------------------------------
# Upstream failure → 502 JSON (never a mock fallback)
# ---------------------------------------------------------------------------


def test_message_upstream_unreachable_returns_502(client: TestClient, monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.post("/api/orchestrator/message", json=MESSAGE_BODY)

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "connection refused" in body["message"]


def test_pending_upstream_unreachable_returns_502(client: TestClient, monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/orchestrator/pending")

    assert resp.status_code == 502
    body = resp.json()
    assert body["type"] == "upstream_unreachable"
    assert "no route to host" in body["message"]


# ---------------------------------------------------------------------------
# Reports forwarding (Contract F10) — GET with query-param pass-through
# ---------------------------------------------------------------------------


def test_reports_forwards_path_and_query_params(client: TestClient, upstream) -> None:
    resp = client.get(
        "/api/reports/formance/pl",
        params={"period_start": "2026-01-01", "period_end": "2026-12-31"},
    )

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "GET"
    assert echo["path"] == "/api/v1/reports/formance/pl"
    req = upstream[0]
    assert req.method == "GET"
    assert req.url.path == "/api/v1/reports/formance/pl"
    assert req.url.params.get("period_start") == "2026-01-01"
    assert req.url.params.get("period_end") == "2026-12-31"


def test_reports_forwards_balance_sheet_as_at(client: TestClient, upstream) -> None:
    resp = client.get(
        "/api/reports/formance/balance-sheet", params={"as_at": "2026-03-31"}
    )

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["path"] == "/api/v1/reports/formance/balance-sheet"
    assert upstream[0].url.params.get("as_at") == "2026-03-31"


def test_reports_no_query_params_passthrough(client: TestClient, upstream) -> None:
    resp = client.get("/api/reports/formance/trial-balance")

    assert resp.status_code == 200
    assert upstream[0].url.path == "/api/v1/reports/formance/trial-balance"
    assert dict(upstream[0].url.params) == {}


def test_reports_upstream_error_status_and_json_passthrough(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422, json={"type": "missing_period_params", "message": "requires period_start"}
        )

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/reports/formance/pl")

    assert resp.status_code == 422
    assert resp.json() == {
        "type": "missing_period_params",
        "message": "requires period_start",
    }


def test_reports_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.get(
        "/api/reports/formance/cash-flow",
        params={"period_start": "2026-01-01", "period_end": "2026-12-31"},
    )

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "connection refused" in body["message"]


# ---------------------------------------------------------------------------
# Account drill-down forwarding (Contract F37) — GET
# /api/accounts/{code}/transactions → /api/v1/accounts/{code}/transactions
# with the query string (entity_id, date_from, date_to, limit) untouched.
# ---------------------------------------------------------------------------


def test_account_transactions_forwards_path_and_query(
    client: TestClient, upstream
) -> None:
    resp = client.get(
        "/api/accounts/1100/transactions",
        params={"entity_id": "entity-1", "date_from": "2026-01-01", "limit": "50"},
    )

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "GET"
    assert echo["path"] == "/api/v1/accounts/1100/transactions"
    req = upstream[0]
    assert req.method == "GET"
    assert req.url.path == "/api/v1/accounts/1100/transactions"
    assert req.url.params.get("entity_id") == "entity-1"
    assert req.url.params.get("date_from") == "2026-01-01"
    assert req.url.params.get("limit") == "50"


def test_account_transactions_no_query_params_passthrough(
    client: TestClient, upstream
) -> None:
    resp = client.get("/api/accounts/2000/transactions")

    assert resp.status_code == 200
    assert upstream[0].url.path == "/api/v1/accounts/2000/transactions"
    assert dict(upstream[0].url.params) == {}


def test_account_transactions_upstream_error_status_and_json_passthrough(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={
                "type": "account_not_found",
                "message": "Account '9999' not found or is inactive",
            },
        )

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/accounts/9999/transactions")

    assert resp.status_code == 404
    assert resp.json() == {
        "type": "account_not_found",
        "message": "Account '9999' not found or is inactive",
    }


def test_account_transactions_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/accounts/1100/transactions")

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "connection refused" in body["message"]


# ---------------------------------------------------------------------------
# Entities forwarding (Contract F20/F23) — GET → /api/v1/entities/ (WITH the
# trailing slash — the slash-less URL 307-redirects and returned an empty
# body), no mock fallback.
# ---------------------------------------------------------------------------


def test_entities_forwards_path_and_json(client: TestClient, upstream) -> None:
    resp = client.get("/api/entities")

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "GET"
    assert echo["path"] == "/api/v1/entities/"
    req = upstream[0]
    assert req.method == "GET"
    assert req.url.path == "/api/v1/entities/"


def test_entities_upstream_error_status_and_json_passthrough(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500, json={"type": "internal", "message": "entities table missing"}
        )

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/entities")

    assert resp.status_code == 500
    assert resp.json() == {"type": "internal", "message": "entities table missing"}


def test_entities_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/entities")

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "connection refused" in body["message"]
    # NO mock fallback — an unreachable backend is a hard 502, never
    # fabricated company/entity data.
    assert "companies" not in body


# ---------------------------------------------------------------------------
# Books in plain English (Contract F23) — GET /api/books fetches the REAL
# Formance reports for the entity, then an LLM explanation.  entity_id is
# forwarded on BOTH upstream calls; upstream failure → 502
# upstream_unreachable; LLM failure → 502 llm_error.  No mock fallback.
# ---------------------------------------------------------------------------

BOOKS_ENTITY_ID = "8f0b3c9a-4444-4a2b-9c3d-000000000004"

PL_BODY = {
    "report_type": "pl",
    "report": {"sections": {"revenue": []}, "profit": 120000},
}
BS_BODY = {
    "report_type": "balance-sheet",
    "report": {
        "totals": {"assets": 500000, "liabilities_and_equity": 500000}
    },
}


def _books_handler(
    captured: list, *, currency: str = "GBP", symbol: str = "£"
) -> callable:
    """MockTransport handler serving the entity + pl + balance-sheet reads."""

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path == "/api/v1/entities/":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": BOOKS_ENTITY_ID,
                        "name": "Trufland",
                        "currency": currency,
                        "currency_symbol": symbol,
                        "currency_locale": "en-GB",
                    }
                ],
            )
        if request.url.path.endswith("/pl"):
            return httpx.Response(200, json=PL_BODY)
        if request.url.path.endswith("/balance-sheet"):
            return httpx.Response(200, json=BS_BODY)
        return httpx.Response(404, json={"detail": "not found"})

    return handler


def test_books_forwards_entity_id_and_returns_llm_markdown(
    client: TestClient, monkeypatch
) -> None:
    captured: list[httpx.Request] = []
    _set_transport(monkeypatch, _books_handler(captured))
    monkeypatch.setattr(
        server,
        "_llm_explain_books",
        AsyncMock(return_value="**Healthy** business.\n- Revenue is up"),
    )

    resp = client.get("/api/books", params={"entity_id": BOOKS_ENTITY_ID})

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["markdown"] == "**Healthy** business.\n- Revenue is up"
    assert "pl" in body["sources"]
    assert "balance_sheet" in body["sources"]

    paths = [r.url.path for r in captured]
    assert "/api/v1/entities/" in paths
    assert "/api/v1/reports/formance/pl" in paths
    assert "/api/v1/reports/formance/balance-sheet" in paths
    # Only the two report reads are scoped by entity_id; the entity list
    # (public, issue #11's currency source) takes no parameter.
    report_requests = [
        r for r in captured if r.url.path.startswith("/api/v1/reports/")
    ]
    assert len(report_requests) == 2
    for req in report_requests:
        assert req.url.params.get("entity_id") == BOOKS_ENTITY_ID


def test_books_llm_receives_the_real_report_bodies(
    client: TestClient, monkeypatch
) -> None:
    _set_transport(monkeypatch, _books_handler([]))
    mock_llm = AsyncMock(return_value="fine")
    monkeypatch.setattr(server, "_llm_explain_books", mock_llm)

    resp = client.get("/api/books", params={"entity_id": BOOKS_ENTITY_ID})

    assert resp.status_code == 200
    assert mock_llm.await_count == 1
    pl_arg, bs_arg, currency_arg = mock_llm.await_args.args
    assert pl_arg == PL_BODY
    assert bs_arg == BS_BODY
    # The mock entity list is a GBP company: the currency rides along.
    assert currency_arg == "GBP"


def test_books_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/books", params={"entity_id": BOOKS_ENTITY_ID})

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "connection refused" in body["message"]
    # NO mock fallback — the response carries no fabricated numbers.
    assert "markdown" not in body


def test_books_upstream_report_error_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422, json={"type": "missing_period_params", "message": "requires period_start"}
        )

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/books", params={"entity_id": BOOKS_ENTITY_ID})

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "pl=422" in body["message"]


def test_books_llm_failure_returns_llm_error_502(
    client: TestClient, monkeypatch
) -> None:
    _set_transport(monkeypatch, _books_handler([]))
    monkeypatch.setattr(
        server,
        "_llm_explain_books",
        AsyncMock(side_effect=server._BooksLLMError("LLM API error: boom")),
    )

    resp = client.get("/api/books", params={"entity_id": BOOKS_ENTITY_ID})

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "llm_error"
    assert "boom" in body["message"]


def test_books_missing_entity_id_returns_422(client: TestClient) -> None:
    resp = client.get("/api/books")

    assert resp.status_code == 422
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "missing_entity_id"


def _capture_llm_payloads(monkeypatch, payloads: list[dict]) -> None:
    """Patch the LLM call to record the payload and answer a fixed markdown."""

    async def fake_post_chat(api_url, payload, *, timeout, api_key=""):
        payloads.append(payload)
        return server.llm_vault.LLMResult(
            200, json.dumps({"choices": [{"message": {"content": "ok"}}]})
        )

    monkeypatch.setattr(server.llm_vault, "post_chat", fake_post_chat)


def test_books_usd_entity_is_explained_in_dollars_not_pounds(
    client: TestClient, monkeypatch
) -> None:
    """Issue #11 — a $50 expense was narrated as £50.00.

    The pane told the LLM that every figure was "pounds sterling", whatever
    the company's currency was, so a USD company's own books came back in
    GBP. The entity's currency must reach the model and every amount must
    already be formatted in it (symbol and sign included), leaving the model
    nothing to guess.
    """
    _set_transport(monkeypatch, _books_handler([], currency="USD", symbol="$"))
    payloads: list[dict] = []
    _capture_llm_payloads(monkeypatch, payloads)

    resp = client.get("/api/books", params={"entity_id": BOOKS_ENTITY_ID})

    assert resp.status_code == 200
    assert len(payloads) == 1
    system_prompt = payloads[0]["messages"][0]["content"]
    user_message = payloads[0]["messages"][1]["content"]

    assert "USD" in system_prompt
    assert "$" in system_prompt
    assert "£" not in system_prompt
    assert "pound" not in system_prompt.lower()
    # 120000 minor units, pre-formatted: 1,200 dollars, not 1,200 pounds.
    assert "$1,200.00" in user_message
    assert "£" not in user_message


def test_books_gbp_entity_still_reads_in_pounds(
    client: TestClient, monkeypatch
) -> None:
    """The default company keeps its pounds — the fix is not "always $", and
    the prompt no longer says "UK", so the currency must come from the entity.
    """
    _set_transport(monkeypatch, _books_handler([], currency="GBP", symbol="£"))
    payloads: list[dict] = []
    _capture_llm_payloads(monkeypatch, payloads)

    resp = client.get("/api/books", params={"entity_id": BOOKS_ENTITY_ID})

    assert resp.status_code == 200
    system_prompt = payloads[0]["messages"][0]["content"]
    user_message = payloads[0]["messages"][1]["content"]
    assert "GBP" in system_prompt
    assert "£" in system_prompt
    assert "£1,200.00" in user_message
    assert "$" not in user_message


def test_books_summary_formats_every_amount_in_the_entity_currency() -> None:
    """The summary carries the entity's currency, never an assumed GBP."""
    pl = {
        "report": {
            "period": {"start": "2026-01-01", "end": "2026-11-30"},
            "profit": -5000,
            "totals": {"revenue": 0, "expenses": 5000},
            "sections": {"expenses": [{"name": "Office Supplies", "amount": 5000}]},
        }
    }
    bs = {
        "report": {
            "as_at": "2026-11-30",
            "vat_net": -1000,
            "totals": {"assets": 1000000, "liabilities_and_equity": 1000000},
            "sections": {
                "bank": [
                    {"name": "Bank Current Account", "code": "1000", "amount": -5000}
                ]
            },
        }
    }

    summary = server._books_summary(pl, bs, "USD")

    assert summary["currency"] == "USD"
    assert summary["profit_or_loss"] == "-$50.00"
    assert summary["revenue_total"] == "$0.00"
    assert summary["expenses_total"] == "$50.00"
    assert summary["vat_net"] == "-$10.00"
    assert summary["pl_lines"][0]["amount"] == "$50.00"
    # The sign comes before the symbol: an overdrawn bank reads -$50.00.
    assert summary["bs_lines"][0]["amount"] == "-$50.00"
    assert summary["bs_totals"]["assets"] == "$10,000.00"


def test_books_unresolvable_currency_is_an_upstream_error_not_pounds(
    client: TestClient, monkeypatch
) -> None:
    """No currency answer must never become a fabricated GBP.

    Printing pounds for a company whose currency cannot be read is the very
    lie issue #11 reported, so the pane fails visibly instead.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/entities/":
            return httpx.Response(503, json={"detail": "database unavailable"})
        if request.url.path.endswith("/pl"):
            return httpx.Response(200, json=PL_BODY)
        if request.url.path.endswith("/balance-sheet"):
            return httpx.Response(200, json=BS_BODY)
        return httpx.Response(404, json={"detail": "not found"})

    _set_transport(monkeypatch, handler)

    resp = client.get("/api/books", params={"entity_id": BOOKS_ENTITY_ID})

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "currency" in body["message"]
    assert "markdown" not in body


def test_books_entity_missing_from_the_list_is_not_assumed_to_be_gbp(
    client: TestClient, monkeypatch
) -> None:
    """The entity's currency comes from the API's entity list, by id."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/entities/":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "8f0b3c9a-4444-4a2b-9c3d-0000000000ff",
                        "currency": "EUR",
                    }
                ],
            )
        if request.url.path.endswith("/pl"):
            return httpx.Response(200, json=PL_BODY)
        if request.url.path.endswith("/balance-sheet"):
            return httpx.Response(200, json=BS_BODY)
        return httpx.Response(404, json={"detail": "not found"})

    _set_transport(monkeypatch, handler)

    resp = client.get("/api/books", params={"entity_id": BOOKS_ENTITY_ID})

    assert resp.status_code == 502
    assert resp.json()["type"] == "upstream_unreachable"


# ---------------------------------------------------------------------------
# Admin forwarding (Contract F27) — owner token injection + proxies for
# entity creation/update, contacts (per selected company, issue #6) and the
# users list.
#
# The owner logs in ONCE (lazy, cached); the token rides as the
# Authorization header on the admin-proxied calls.  Contacts forward
# WITHOUT a token.  A failed login degrades to empty headers (the upstream
# 401 passes through).  Transport failure → 502 upstream_unreachable.
# ---------------------------------------------------------------------------

ADMIN_ENTITY_BODY = {
    "name": "Acme Holdings Ltd",
    "legal_type": "limited_company",
    "framework": "uk-gaap",
    "fiscal_year_start": "04-06",
    "vat_registered": True,
    "vat_number": "GB123456789",
    "vat_scheme": "standard",
    "setup": {
        "template_name": "uk_limited_company_vat",
        "bank_accounts": [{"name": "Barclays", "opening_balance": 300000}],
        "opening_balances": {
            "opening_date": "2026-04-06",
            "equity_account_code": "3000",
            "assets": [{"code": "1000", "balance_pence": 300000}],
        },
    },
}

ENTITY_PATCH_ID = "8f0b3c9a-5555-4a2b-9c3d-000000000005"


@pytest.fixture
def admin_upstream(monkeypatch):
    """Seam transport serving the owner login + echoing admin-proxied calls.

    Resets the module-level login cache so each test starts cold.
    """
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(
                200, json={"access_token": "tok-owner-1", "user": {}}
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "method": request.method,
                "path": request.url.path,
                "auth": request.headers.get("authorization", ""),
                "body": request.content.decode(),
            },
        )

    monkeypatch.setattr(server, "_admin_token", None)
    monkeypatch.setattr(server, "_admin_login_tried", False)
    # SEC-F14: no credential ships in the source, so a test that exercises the
    # owner fallback states the credential it uses.
    monkeypatch.setattr(server, "OWNER_EMAIL", "owner@example.com")
    monkeypatch.setattr(server, "OWNER_PASSWORD", "test-owner-password")
    monkeypatch.setattr(
        server,
        "_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return captured


def _reset_admin_login(monkeypatch) -> None:
    monkeypatch.setattr(server, "_admin_token", None)
    monkeypatch.setattr(server, "_admin_login_tried", False)


# Retired: the value this file used to carry as OWNER_PASSWORD's default. It is
# kept in the guard so the fallback REFUSES it; a password printed in the source
# is a password every reader of the source has.
RETIRED_OWNER_PASSWORD = "TestAccounting123!"


def test_every_owner_env_read_has_an_empty_default() -> None:
    """SEC-F14: no owner credential may have a non-empty default in the source.

    A defaulted credential is a credential everybody who can read the repository
    has, and it makes a missing .env look configured. Every OWNER_* env read in
    this file must default to nothing — an empty string or no default at all.
    """
    source = Path(server.__file__).read_text()
    offenders = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr != "getenv" or not node.args:
            continue
        name = node.args[0]
        if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
            continue
        if not name.value.startswith("OWNER_"):
            continue
        default = node.args[1] if len(node.args) > 1 else None
        if default is None:
            continue
        if not (isinstance(default, ast.Constant) and default.value in ("", None)):
            offenders.append(f"{name.value} defaults to a non-empty value")

    assert offenders == [], (
        "an owner credential has a working default in the source: "
        + "; ".join(offenders)
    )


def test_owner_fallback_refuses_a_missing_email() -> None:
    assert server._owner_fallback_refusal("", "s3cret-pass") is not None


def test_owner_fallback_refuses_a_missing_password() -> None:
    assert server._owner_fallback_refusal("owner@example.com", "") is not None


def test_owner_fallback_refuses_the_retired_default_password() -> None:
    refusal = server._owner_fallback_refusal(
        "owner@example.com", RETIRED_OWNER_PASSWORD
    )
    assert refusal is not None
    assert "OWNER_PASSWORD" in refusal


def test_owner_fallback_accepts_configured_credentials() -> None:
    assert server._owner_fallback_refusal("owner@example.com", "s3cret-pass") is None


def test_owner_fallback_refused_means_no_login_attempt(
    client: TestClient, admin_upstream, monkeypatch
) -> None:
    """An unconfigured deployment never asks the API to log in as the owner."""
    monkeypatch.setattr(server, "_session_auth_headers", lambda: {})
    monkeypatch.setattr(server, "OWNER_EMAIL", "")
    monkeypatch.setattr(server, "OWNER_PASSWORD", "")
    _reset_admin_login(monkeypatch)

    client.get("/api/users")

    logins = [r for r in admin_upstream if r.url.path == "/api/v1/auth/login"]
    assert logins == []
    users = [r for r in admin_upstream if r.url.path == "/api/v1/auth/users"]
    assert len(users) == 1
    assert "authorization" not in users[0].headers


def test_owner_fallback_is_not_used_by_an_http_proxy_route(
    client: TestClient, admin_upstream, monkeypatch
) -> None:
    """No cookie means no forward; the owner service account is never minted."""
    monkeypatch.setattr(server, "_session_auth_headers", lambda: {})
    monkeypatch.setattr(server, "OWNER_EMAIL", "john@kolega.ai")
    monkeypatch.setattr(server, "OWNER_PASSWORD", RETIRED_OWNER_PASSWORD)
    _reset_admin_login(monkeypatch)

    client.get("/api/users")

    logins = [r for r in admin_upstream if r.url.path == "/api/v1/auth/login"]
    assert logins == []
    users = [r for r in admin_upstream if r.url.path == "/api/v1/auth/users"]
    assert len(users) == 1
    assert "authorization" not in users[0].headers


def test_owner_credentials_do_not_create_a_proxy_identity(
    client: TestClient, admin_upstream, monkeypatch
) -> None:
    """Even configured owner credentials are not used as a network fallback."""
    monkeypatch.setattr(server, "_session_auth_headers", lambda: {})
    monkeypatch.setattr(server, "OWNER_EMAIL", "owner@example.com")
    monkeypatch.setattr(server, "OWNER_PASSWORD", "s3cret-pass")
    client.get("/api/users")

    logins = [r for r in admin_upstream if r.url.path == "/api/v1/auth/login"]
    assert logins == []


def test_post_entities_forwards_body_and_admin_header(
    client: TestClient, admin_upstream
) -> None:
    resp = client.post("/api/entities", json=ADMIN_ENTITY_BODY)

    assert resp.status_code == 200
    reqs = [r for r in admin_upstream if r.url.path == "/api/v1/entities/"]
    assert len(reqs) == 1
    req = reqs[0]
    assert req.method == "POST"
    assert json.loads(req.content) == ADMIN_ENTITY_BODY
    assert req.headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_patch_entities_forwards_body_and_admin_header(
    client: TestClient, admin_upstream
) -> None:
    patch_body = {"name": "Acme Renamed Ltd"}
    resp = client.patch(f"/api/entities/{ENTITY_PATCH_ID}", json=patch_body)

    assert resp.status_code == 200
    reqs = [
        r
        for r in admin_upstream
        if r.url.path == f"/api/v1/entities/{ENTITY_PATCH_ID}"
    ]
    assert len(reqs) == 1
    req = reqs[0]
    assert req.method == "PATCH"
    assert json.loads(req.content) == patch_body
    assert req.headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_delete_entities_forwards_id_and_admin_header(
    client: TestClient, admin_upstream
) -> None:
    """Issue #9 — the company modal's Delete button is proxied by id."""
    resp = client.delete(f"/api/entities/{ENTITY_PATCH_ID}")

    assert resp.status_code == 200
    reqs = [
        r
        for r in admin_upstream
        if r.url.path == f"/api/v1/entities/{ENTITY_PATCH_ID}"
    ]
    assert len(reqs) == 1
    req = reqs[0]
    assert req.method == "DELETE"
    assert req.content == b""
    assert req.headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_delete_entities_conflict_passthrough(
    client: TestClient, monkeypatch
) -> None:
    """A company with transactions is refused upstream; the 409 + message
    must reach the modal unchanged."""
    _reset_admin_login(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "detail": (
                    "Entity 'Mistake Ltd' has transactions and cannot be "
                    "deleted"
                )
            },
        )

    _set_transport(monkeypatch, handler)
    resp = client.delete(f"/api/entities/{ENTITY_PATCH_ID}")

    assert resp.status_code == 409
    assert "has transactions" in resp.json()["detail"]


def test_delete_entities_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.delete(f"/api/entities/{ENTITY_PATCH_ID}")

    assert resp.status_code == 502
    assert resp.json()["type"] == "upstream_unreachable"


def test_tax_registrations_forwards_with_the_session_token(
    client: TestClient, admin_upstream
) -> None:
    """F63-4 — the invoice line's jurisdiction list comes through the proxy.

    The upstream route is guarded, so the browser's own session token must
    ride along; the proxy may not answer the UI with a 401 it could have
    avoided.
    """
    entity_id = "8f0b3c9a-6666-4a2b-9c3d-000000000006"

    resp = client.get(f"/api/entities/{entity_id}/tax-registrations")

    assert resp.status_code == 200
    reqs = [
        r
        for r in admin_upstream
        if r.url.path == f"/api/v1/entities/{entity_id}/tax-registrations"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "GET"
    assert reqs[0].headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_post_entities_forwards_query_string(
    client: TestClient, admin_upstream
) -> None:
    resp = client.post(
        "/api/entities", json=ADMIN_ENTITY_BODY, params={"dry_run": "1"}
    )

    assert resp.status_code == 200
    reqs = [r for r in admin_upstream if r.url.path == "/api/v1/entities/"]
    assert len(reqs) == 1
    assert reqs[0].url.params.get("dry_run") == "1"


def test_get_contacts_forwards_the_session_token(
    client: TestClient, admin_upstream
) -> None:
    resp = client.get("/api/contacts")

    assert resp.status_code == 200
    reqs = [r for r in admin_upstream if r.url.path == "/api/v1/contacts/"]
    assert len(reqs) == 1
    assert reqs[0].method == "GET"
    assert reqs[0].headers.get("authorization", "").startswith("Bearer ")
    # No owner login happens for the contacts proxy.
    logins = [r for r in admin_upstream if r.url.path == "/api/v1/auth/login"]
    assert logins == []


def test_get_contacts_forwards_the_selected_company(
    client: TestClient, admin_upstream
) -> None:
    """Issue #6 — the list asks for ONE company's book, so forming a second
    company starts with an empty Contacts panel."""
    entity_id = "3f2a1b4c-0000-4a2b-9c3d-0000000000aa"

    resp = client.get("/api/contacts", params={"entity_id": entity_id})

    assert resp.status_code == 200
    reqs = [r for r in admin_upstream if r.url.path == "/api/v1/contacts/"]
    assert len(reqs) == 1
    assert reqs[0].url.params.get("entity_id") == entity_id


def test_post_contacts_forwards_the_selected_company(
    client: TestClient, admin_upstream
) -> None:
    """Issue #6 — the card is created in the company selected in the topbar."""
    entity_id = "3f2a1b4c-0000-4a2b-9c3d-0000000000bb"
    body = {
        "name": "Globex",
        "type": "customer",
        "entity_id": entity_id,
    }

    resp = client.post("/api/contacts", json=body)

    assert resp.status_code == 200
    reqs = [r for r in admin_upstream if r.url.path == "/api/v1/contacts/"]
    assert len(reqs) == 1
    assert json.loads(reqs[0].content) == body


def test_post_contacts_forwards_body_without_token(
    client: TestClient, admin_upstream
) -> None:
    body = {"name": "Acme Corp", "type": "customer", "email": "ap@acme.test"}
    resp = client.post("/api/contacts", json=body)

    assert resp.status_code == 200
    reqs = [r for r in admin_upstream if r.url.path == "/api/v1/contacts/"]
    assert len(reqs) == 1
    assert reqs[0].method == "POST"
    assert json.loads(reqs[0].content) == body
    assert reqs[0].headers.get("authorization", "").startswith("Bearer ")


def test_patch_contacts_forwards_body_without_token(
    client: TestClient, admin_upstream
) -> None:
    """Contract F42: PATCH /api/contacts/{id} → the API's contact PATCH
    (same unauthenticated resource as the GET/POST proxies)."""
    contact_id = "3f2a1b4c-0000-4a2b-9c3d-000000000042"
    body = {"phone": "0131 555 0100", "address_line1": "12 Leith Walk"}
    resp = client.patch(f"/api/contacts/{contact_id}", json=body)

    assert resp.status_code == 200
    reqs = [
        r
        for r in admin_upstream
        if r.url.path == f"/api/v1/contacts/{contact_id}"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "PATCH"
    assert json.loads(reqs[0].content) == body
    assert reqs[0].headers.get("authorization", "").startswith("Bearer ")
    # No owner login happens for the unauthenticated contacts proxy.
    logins = [r for r in admin_upstream if r.url.path == "/api/v1/auth/login"]
    assert logins == []


def test_patch_contacts_forwards_the_company_scope(
    client: TestClient, admin_upstream
) -> None:
    """Issue #6 — the edit is scoped, so another company's card is a 404."""
    contact_id = "3f2a1b4c-0000-4a2b-9c3d-000000000043"
    entity_id = "3f2a1b4c-0000-4a2b-9c3d-0000000000cc"

    resp = client.patch(
        f"/api/contacts/{contact_id}",
        params={"entity_id": entity_id},
        json={"phone": "0131 555 0100"},
    )

    assert resp.status_code == 200
    reqs = [
        r
        for r in admin_upstream
        if r.url.path == f"/api/v1/contacts/{contact_id}"
    ]
    assert len(reqs) == 1
    assert reqs[0].url.params.get("entity_id") == entity_id


def test_patch_contacts_upstream_error_passthrough(
    client: TestClient, monkeypatch
) -> None:
    """A duplicate-contact 409 passes through untouched."""
    _reset_admin_login(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": "Duplicate contact detected"})

    _set_transport(monkeypatch, handler)
    resp = client.patch("/api/contacts/some-id", json={"email": "dup@acme.test"})

    assert resp.status_code == 409
    assert resp.json() == {"detail": "Duplicate contact detected"}


def test_patch_contacts_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.patch("/api/contacts/some-id", json={"phone": "0131 555 0100"})

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"


# ---------------------------------------------------------------------------
# Contract F51 — merge a duplicate contact
# ---------------------------------------------------------------------------


def test_contact_merge_forwards_target_path_source_body_and_session(
    client: TestClient, admin_upstream
) -> None:
    """POST /api/contacts/{target}/merge → /api/v1/contacts/{target}/merge.

    It carries the CALLER's token (owner/admin only upstream), never an
    anonymous forward like the read/create contact proxies.
    """
    target_id = "3f2a1b4c-0000-4a2b-9c3d-000000000051"
    source_id = "3f2a1b4c-0000-4a2b-9c3d-000000000052"
    resp = client.post(
        f"/api/contacts/{target_id}/merge", json={"source_id": source_id}
    )

    assert resp.status_code == 200
    reqs = [
        r
        for r in admin_upstream
        if r.url.path == f"/api/v1/contacts/{target_id}/merge"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "POST"
    assert json.loads(reqs[0].content) == {"source_id": source_id}
    assert reqs[0].headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_contact_merge_forwards_the_company_scope(
    client: TestClient, admin_upstream
) -> None:
    """Issue #6 — both cards must belong to the SAME company, so the scope
    travels with the merge."""
    target_id = "3f2a1b4c-0000-4a2b-9c3d-000000000053"
    source_id = "3f2a1b4c-0000-4a2b-9c3d-000000000054"
    entity_id = "3f2a1b4c-0000-4a2b-9c3d-0000000000dd"

    resp = client.post(
        f"/api/contacts/{target_id}/merge",
        params={"entity_id": entity_id},
        json={"source_id": source_id},
    )

    assert resp.status_code == 200
    reqs = [
        r
        for r in admin_upstream
        if r.url.path == f"/api/v1/contacts/{target_id}/merge"
    ]
    assert len(reqs) == 1
    assert reqs[0].url.params.get("entity_id") == entity_id


def test_contact_merge_upstream_error_passthrough(
    client: TestClient, monkeypatch
) -> None:
    """A cross-type/already-archived 422 passes through with its message."""
    _reset_admin_login(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "detail": (
                    "cannot merge a customer contact into a supplier contact: "
                    "they are different type families"
                )
            },
        )

    _set_transport(monkeypatch, handler)
    resp = client.post(
        "/api/contacts/some-id/merge", json={"source_id": "another-id"}
    )

    assert resp.status_code == 422
    assert "different type families" in resp.json()["detail"]


def test_contact_merge_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.post(
        "/api/contacts/some-id/merge", json={"source_id": "another-id"}
    )

    assert resp.status_code == 502
    assert resp.json()["type"] == "upstream_unreachable"


def test_get_users_forwards_admin_header(client: TestClient, admin_upstream) -> None:
    resp = client.get("/api/users")

    assert resp.status_code == 200
    reqs = [r for r in admin_upstream if r.url.path == "/api/v1/auth/users"]
    assert len(reqs) == 1
    assert reqs[0].method == "GET"
    assert reqs[0].headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_owner_login_is_never_attempted_across_admin_calls(
    client: TestClient, admin_upstream, monkeypatch
) -> None:
    """With no session, every proxy forwards without minting an owner token."""
    monkeypatch.setattr(server, "_session_auth_headers", lambda: {})
    client.post("/api/entities", json=ADMIN_ENTITY_BODY)
    client.get("/api/users")
    client.patch(f"/api/entities/{ENTITY_PATCH_ID}", json={"name": "X Ltd"})

    logins = [r for r in admin_upstream if r.url.path == "/api/v1/auth/login"]
    assert logins == []


def test_a_missing_session_forwards_without_owner_credentials(
    client: TestClient, monkeypatch
) -> None:
    """The upstream sees an unauthenticated request, not a service account."""
    _reset_admin_login(monkeypatch)
    monkeypatch.setattr(server, "_session_auth_headers", lambda: {})
    monkeypatch.setattr(server, "OWNER_EMAIL", "owner@example.com")
    monkeypatch.setattr(server, "OWNER_PASSWORD", "test-owner-password")
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(401, json={"detail": "Not authenticated"})

    _set_transport(monkeypatch, handler)
    resp = client.post("/api/entities", json=ADMIN_ENTITY_BODY)

    assert resp.status_code == 401
    assert resp.json() == {"detail": "Not authenticated"}
    entity_reqs = [r for r in captured if r.url.path == "/api/v1/entities/"]
    assert len(entity_reqs) == 1
    assert "authorization" not in entity_reqs[0].headers
    assert not [r for r in captured if r.url.path == "/api/v1/auth/login"]


def test_admin_proxy_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    _reset_admin_login(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.post("/api/entities", json=ADMIN_ENTITY_BODY)

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "connection refused" in body["message"]


def test_contacts_proxy_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/contacts")

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "no route to host" in body["message"]


def test_admin_proxy_upstream_error_passthrough(
    client: TestClient, monkeypatch
) -> None:
    """Upstream 409/422 JSON passes through untouched (no mock fallback)."""
    _reset_admin_login(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "tok-owner-1"})
        return httpx.Response(
            409, json={"type": "duplicate_name", "message": "already exists"}
        )

    _set_transport(monkeypatch, handler)
    resp = client.post("/api/entities", json=ADMIN_ENTITY_BODY)

    assert resp.status_code == 409
    assert resp.json() == {"type": "duplicate_name", "message": "already exists"}


def test_books_summary_converts_minor_units_exactly() -> None:
    """The books LLM must never see minor units: every amount becomes a
    two-decimal money string in the entity's currency (the pence-as-pounds
    display bug, F63-5's one formatter)."""
    pl = {
        "report": {
            "period": {"start": "2026-04-06", "end": "2026-10-11"},
            "profit": -5000,
            "totals": {"revenue": 0, "expenses": 5000},
            "sections": {
                "expenses": [{"name": "Office Supplies", "amount": 5000}]
            },
        }
    }
    bs = {
        "report": {
            "as_at": "2026-10-11",
            "vat_net": -1000,
            "totals": {
                "assets": 1000000,
                "liabilities": 5000,
                "equity": 995000,
                "liabilities_and_equity": 1000000,
            },
            "sections": {
                "bank": [{"name": "Bank Current Account", "code": "1000", "amount": 1000000}]
            },
        }
    }
    summary = server._books_summary(pl, bs, "GBP")
    assert summary["currency"] == "GBP"
    assert summary["profit_or_loss"] == "-£50.00"
    assert summary["revenue_total"] == "£0.00"
    assert summary["expenses_total"] == "£50.00"
    assert summary["vat_net"] == "-£10.00"
    assert summary["bs_totals"] == {
        "assets": "£10,000.00",
        "liabilities": "£50.00",
        "equity": "£9,950.00",
        "liabilities_and_equity": "£10,000.00",
    }
    assert summary["pl_lines"][0]["amount"] == "£50.00"
    assert summary["bs_lines"][0]["amount"] == "£10,000.00"


def test_books_summary_degrades_to_zero_on_garbage() -> None:
    """Unparseable amounts degrade to 0.00 — never crash the books pane."""
    summary = server._books_summary(
        {"report": {"profit": "not-a-number"}}, {"report": {"vat_net": None}}, "GBP"
    )
    assert summary["profit_or_loss"] == "£0.00"
    assert summary["vat_net"] == "£0.00"


# ---------------------------------------------------------------------------
# Cold-boot retry (Contract F32)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cold_boot_retry_succeeds_on_second_attempt() -> None:
    """A ConnectError on the first attempt retries once and succeeds."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("connection refused (cold boot)")
        return httpx.Response(200, json={"ok": True})

    transport = server._ColdBootRetryTransport(
        httpx.MockTransport(handler)
    )
    async with httpx.AsyncClient(transport=transport) as client:
        resp = await client.get("http://accounting-api:8000/health")

    assert resp.status_code == 200
    assert calls == 2


@pytest.mark.anyio
async def test_cold_boot_retry_surrenders_after_two_failures() -> None:
    """Two ConnectErrors surface as an exception (the 502 handlers catch it)."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused (still booting)")

    transport = server._ColdBootRetryTransport(
        httpx.MockTransport(handler)
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("http://accounting-api:8000/health")


@pytest.mark.anyio
async def test_cold_boot_retry_skips_non_connect_errors() -> None:
    """Only connect-level failures retry; a 500 passes straight through."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, json={"detail": "boom"})

    transport = server._ColdBootRetryTransport(
        httpx.MockTransport(handler)
    )
    async with httpx.AsyncClient(transport=transport) as client:
        resp = await client.get("http://accounting-api:8000/health")

    assert resp.status_code == 500
    assert calls == 1


# ---------------------------------------------------------------------------
# LLM config settings (Contract F33)
# ---------------------------------------------------------------------------


def test_llm_config_get_returns_masked_key(client: TestClient, admin) -> None:
    server.LLM_CONFIG["api_key"] = "sk-test-1234567890"
    server.LLM_CONFIG["model"] = "deepseek-flash"
    resp = client.get("/api/llm-config")
    data = resp.json()
    assert data["model"] == "deepseek-flash"
    assert data["has_key"] is True
    assert "1234567890" not in data["api_key"]


def test_llm_config_post_updates_runtime_config(
    client: TestClient, monkeypatch, admin
) -> None:
    saved = []

    async def fake_push(url: str, json: dict) -> None:
        saved.append(json)

    monkeypatch.setattr(server.httpx, "AsyncClient", None)  # unreachable below
    # The push runs inside an httpx client block; stub it out entirely.
    import httpx as _httpx

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, **k):
            saved.append((url, json, k))
            return _httpx.Response(200, json={"status": "ok"})

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeClient)
    resp = client.post("/api/llm-config", json={"model": "deepseek-flash"})
    data = resp.json()
    assert data["status"] == "ok"
    assert data["config"]["model"] == "deepseek-flash"
    assert server.LLM_CONFIG["model"] == "deepseek-flash"
    assert saved and saved[0][1]["model"] == "deepseek-flash"
    # The push targets the accounting API's config route, as the signed-in
    # administrator: the API rejects the push without a bearer token (SEC-F3).
    assert saved[0][0].endswith("/api/v1/chat/llm-config")
    assert saved[0][2]["headers"] == {"Authorization": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"}


def test_llm_config_vault_mode_hides_key_and_refuses_one(
    client: TestClient, monkeypatch, admin
) -> None:
    """Vault mode: the key exists in Katra only; the UI may not set one."""
    monkeypatch.setenv("LLM_VAULT_URL", "http://127.0.0.1:9012")
    before = dict(server.LLM_CONFIG)
    try:
        server.LLM_CONFIG["api_key"] = "sk-test-1234567890"

        resp = client.get("/api/llm-config")
        data = resp.json()
        assert data["key_source"] == "katra-vault"
        assert data["has_key"] is True
        assert data["api_key"] == ""
        assert "1234567890" not in resp.text

        resp = client.post(
            "/api/llm-config", json={"api_key": "sk-entered-in-modal"}
        )
        body = resp.json()
        assert body["config"]["ignored"] == ["api_key"]
        assert server.LLM_CONFIG["api_key"] == ""
    finally:
        server.LLM_CONFIG.clear()
        server.LLM_CONFIG.update(before)


# ---------------------------------------------------------------------------
# JEV config proxy — GET/POST /api/jev-config
# ---------------------------------------------------------------------------

JEV_VIEW = {
    "api_url": "https://typesafe.example/decisions",
    "model": "~typesafe/jev-alt",
    "has_key": True,
    "api_key": "jev-secr***",
    "key_source": "settings",
}


def test_jev_config_get_forwards_the_session_bearer(
    client: TestClient, monkeypatch, admin
) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"api_url": "x", "jev": JEV_VIEW})

    _set_transport(monkeypatch, handler)

    resp = client.get("/api/jev-config")

    assert resp.status_code == 200
    assert resp.json() == JEV_VIEW
    assert captured[0].method == "GET"
    assert captured[0].url.path == "/api/v1/chat/llm-config"
    token = client.cookies.get("aa_session")
    assert captured[0].headers["authorization"] == f"Bearer {token}"


def test_jev_config_get_passes_an_upstream_error_through(
    client: TestClient, monkeypatch, admin
) -> None:
    _set_transport(
        monkeypatch,
        lambda request: httpx.Response(403, json={"detail": "not an admin"}),
    )

    resp = client.get("/api/jev-config")

    assert resp.status_code == 403
    body = resp.json()
    assert body["status"] == "error"
    assert body["message"] == "not an admin"
    assert "jev" not in body


def test_jev_config_get_rejects_a_non_admin(
    client: TestClient, monkeypatch
) -> None:
    async def _viewer():
        return "ok", {"role": "viewer"}

    monkeypatch.setattr(server, "_session_identity", _viewer)

    resp = client.get("/api/jev-config")

    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"


def test_jev_config_get_is_read_only_in_the_sandbox(
    client: TestClient, monkeypatch, admin
) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"jev": JEV_VIEW})

    _set_transport(monkeypatch, handler)
    monkeypatch.setattr(server, "_sandbox_mode", lambda: True)

    resp = client.get("/api/jev-config")

    assert resp.status_code == 403
    assert resp.json()["type"] == "sandbox_read_only"
    assert captured == []


def test_jev_config_post_forwards_only_the_jev_fields_and_bearer(
    client: TestClient, monkeypatch, admin
) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200, json={"status": "ok", "config": {"jev": JEV_VIEW}}
        )

    _set_transport(monkeypatch, handler)

    resp = client.post(
        "/api/jev-config",
        json={
            "jev_api_url": "https://typesafe.example/decisions",
            "jev_model": "~typesafe/jev-alt",
            "jev_api_key": "jev-new-key-123456",
            "clear_jev_api_key": False,
            "api_url": "https://attacker.example/steal",
            "api_key": "sk-must-not-travel",
        },
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["jev"] == JEV_VIEW
    sent = json.loads(captured[0].content)
    assert sent == {
        "jev_api_url": "https://typesafe.example/decisions",
        "jev_model": "~typesafe/jev-alt",
        "jev_api_key": "jev-new-key-123456",
        "clear_jev_api_key": False,
    }
    token = client.cookies.get("aa_session")
    assert captured[0].headers["authorization"] == f"Bearer {token}"
    assert captured[0].url.path == "/api/v1/chat/llm-config"


def test_jev_config_post_forwards_clear_only(client: TestClient, monkeypatch, admin) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200, json={"status": "ok", "config": {"jev": {**JEV_VIEW, "has_key": False, "api_key": "", "key_source": "none"}}}
        )

    _set_transport(monkeypatch, handler)

    resp = client.post("/api/jev-config", json={"clear_jev_api_key": True})

    assert resp.status_code == 200
    assert json.loads(captured[0].content) == {"clear_jev_api_key": True}


def test_jev_config_post_surfaces_upstream_validation_422(
    client: TestClient, monkeypatch, admin
) -> None:
    _set_transport(
        monkeypatch,
        lambda request: httpx.Response(
            422,
            json={
                "detail": "api_url must not target a loopback, private or metadata host"
            },
        ),
    )

    resp = client.post(
        "/api/jev-config", json={"jev_api_url": "http://127.0.0.1:9000/decisions"}
    )

    assert resp.status_code == 422
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "invalid_jev_config"
    assert "loopback" in body["message"]


def test_jev_config_post_surfaces_transport_502(
    client: TestClient, monkeypatch, admin
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("api down")

    _set_transport(monkeypatch, handler)

    resp = client.post("/api/jev-config", json={"jev_model": "~typesafe/jev-alt"})

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "not saved" in body["message"]


def test_jev_config_post_passes_an_upstream_502_through(
    client: TestClient, monkeypatch, admin
) -> None:
    _set_transport(
        monkeypatch,
        lambda request: httpx.Response(502, json={"detail": "upstream failed"}),
    )

    resp = client.post("/api/jev-config", json={"jev_model": "~typesafe/jev-alt"})

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["message"] == "upstream failed"


def test_jev_config_post_rejects_a_non_admin(
    client: TestClient, monkeypatch
) -> None:
    async def _viewer():
        return "ok", {"role": "viewer"}

    monkeypatch.setattr(server, "_session_identity", _viewer)

    resp = client.post("/api/jev-config", json={"jev_model": "~typesafe/jev-alt"})

    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"


def test_jev_config_post_is_read_only_in_the_sandbox(
    client: TestClient, monkeypatch, admin
) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"status": "ok"})

    _set_transport(monkeypatch, handler)
    monkeypatch.setattr(server, "_sandbox_mode", lambda: True)

    resp = client.post("/api/jev-config", json={"jev_model": "~typesafe/jev-alt"})

    assert resp.status_code == 403
    assert resp.json()["type"] == "sandbox_read_only"
    assert captured == []


# ---------------------------------------------------------------------------
# Client selection (Contract F36) — message uses the long-read LLM client
# ---------------------------------------------------------------------------


def test_message_uses_llm_client_pending_uses_standard(client: TestClient, monkeypatch) -> None:
    llm_calls = []
    std_calls = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        llm_calls.append(request.url.path)
        return httpx.Response(200, json={"status": "preview", "preview": {}})

    def std_handler(request: httpx.Request) -> httpx.Response:
        std_calls.append(request.url.path)
        return httpx.Response(200, json={"status": "ok", "pending": []})

    monkeypatch.setattr(
        server, "_llm_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)),
    )
    monkeypatch.setattr(
        server, "_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(std_handler)),
    )

    r1 = client.post("/api/orchestrator/message", json={"message": "hi"})
    assert r1.status_code == 200
    r2 = client.get("/api/orchestrator/pending")
    assert r2.status_code == 200

    assert llm_calls == ["/api/v1/orchestrator/message"]
    assert std_calls == ["/api/v1/orchestrator/pending"]


# ---------------------------------------------------------------------------
# Document upload proxy (Contract F38) — multipart bytes pass through
# ---------------------------------------------------------------------------

DOCUMENT_PARTS = {
    "file": ("inv-1001.pdf", b"%PDF-1.4 document bytes", "application/pdf")
}
DOCUMENT_ENTITY = "8f0b3c9a-3333-4a2b-9c3d-000000000003"


def test_document_forwards_multipart_bytes_untouched(
    client: TestClient, upstream
) -> None:
    resp = client.post(
        "/api/orchestrator/document",
        files=DOCUMENT_PARTS,
        data={"entity_id": DOCUMENT_ENTITY, "history": "[]"},
    )

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "POST"
    assert echo["path"] == "/api/v1/orchestrator/document"
    req = upstream[0]
    assert req.method == "POST"
    assert req.url.path == "/api/v1/orchestrator/document"
    content_type = req.headers.get("content-type", "")
    assert content_type.startswith("multipart/form-data")
    assert "boundary=" in content_type  # the browser's own header, untouched
    # The upload bytes and both form fields survive the proxy untouched.
    assert b"%PDF-1.4 document bytes" in req.content
    assert b'name="file"' in req.content
    assert b"inv-1001.pdf" in req.content
    assert b'name="entity_id"' in req.content
    assert b'name="history"' in req.content


def test_document_forwards_entity_id_query_param(
    client: TestClient, upstream
) -> None:
    """The F20 query-param pattern also passes through (entity_id)."""
    resp = client.post(
        f"/api/orchestrator/document?entity_id={DOCUMENT_ENTITY}",
        files=DOCUMENT_PARTS,
    )

    assert resp.status_code == 200
    assert upstream[0].url.path == "/api/v1/orchestrator/document"
    assert upstream[0].url.params.get("entity_id") == DOCUMENT_ENTITY


def test_document_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.post("/api/orchestrator/document", files=DOCUMENT_PARTS)

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "connection refused" in body["message"]


def test_document_upstream_error_status_and_json_passthrough(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422, json={"type": "document_unreadable", "message": "no text found"}
        )

    _set_transport(monkeypatch, handler)
    resp = client.post("/api/orchestrator/document", files=DOCUMENT_PARTS)

    assert resp.status_code == 422
    assert resp.json() == {
        "type": "document_unreadable",
        "message": "no text found",
    }


def test_document_uses_llm_client(client: TestClient, monkeypatch) -> None:
    """The document classify can be slow — it must use the 65s LLM client
    (Contract F36/F38), not the shared 10s one."""
    llm_calls: list[str] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        llm_calls.append(request.url.path)
        return httpx.Response(200, json={"status": "preview", "preview": {}})

    def std_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("document upload must use the 65s LLM client")

    monkeypatch.setattr(
        server,
        "_llm_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)),
    )
    monkeypatch.setattr(
        server,
        "_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(std_handler)),
    )

    resp = client.post("/api/orchestrator/document", files=DOCUMENT_PARTS)

    assert resp.status_code == 200
    assert llm_calls == ["/api/v1/orchestrator/document"]


# ---------------------------------------------------------------------------
# Chart of Accounts CRUD forwarding (Contract F39) —
# GET/POST /api/accounts → /api/v1/coa/, PATCH/DELETE /api/accounts/{id} →
# /api/v1/coa/{id}; query/body passthrough; 409 reaches the UI; 502 on an
# unreachable upstream.  Same injectable seam as the F37 drill-down.
# ---------------------------------------------------------------------------


def test_accounts_list_forwards_path_and_query(client: TestClient, upstream) -> None:
    resp = client.get(
        "/api/accounts", params={"entity_id": "entity-1", "include_inactive": "false"}
    )

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "GET"
    assert echo["path"] == "/api/v1/coa/"
    req = upstream[0]
    assert req.method == "GET"
    assert req.url.path == "/api/v1/coa/"
    assert req.url.params.get("entity_id") == "entity-1"
    assert req.url.params.get("include_inactive") == "false"


def test_accounts_create_forwards_body_and_query(
    client: TestClient, upstream
) -> None:
    body = {"code": "5210", "name": "Marketing", "category": "Expense", "type": "Expense"}
    resp = client.post(
        "/api/accounts", json=body, params={"entity_id": "entity-1"}
    )

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "POST"
    assert echo["path"] == "/api/v1/coa/"
    req = upstream[0]
    assert req.method == "POST"
    assert req.url.path == "/api/v1/coa/"
    assert req.url.params.get("entity_id") == "entity-1"
    assert json.loads(req.content.decode()) == body


def test_accounts_update_forwards_body(client: TestClient, upstream) -> None:
    body = {"name": "Marketing Spend"}
    resp = client.patch("/api/accounts/acc-123", json=body)

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "PATCH"
    assert echo["path"] == "/api/v1/coa/acc-123"
    req = upstream[0]
    assert req.method == "PATCH"
    assert req.url.path == "/api/v1/coa/acc-123"
    assert json.loads(req.content.decode()) == body


def test_accounts_delete_forwards_path(client: TestClient, upstream) -> None:
    resp = client.delete("/api/accounts/acc-123")

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "DELETE"
    assert echo["path"] == "/api/v1/coa/acc-123"
    assert upstream[0].method == "DELETE"
    assert upstream[0].url.path == "/api/v1/coa/acc-123"


def test_accounts_delete_upstream_409_passthrough(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "detail": "Account '1000' has transactions and cannot be deleted",
            },
        )

    _set_transport(monkeypatch, handler)
    resp = client.delete("/api/accounts/acc-123")

    assert resp.status_code == 409
    assert resp.json() == {
        "detail": "Account '1000' has transactions and cannot be deleted",
    }


def test_accounts_create_upstream_422_passthrough(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": "Code '9999' invalid"})

    _set_transport(monkeypatch, handler)
    resp = client.post(
        "/api/accounts",
        json={"code": "9999", "name": "X", "category": "Asset", "type": "Bank"},
    )

    assert resp.status_code == 422
    assert resp.json() == {"detail": "Code '9999' invalid"}


def test_accounts_crud_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.delete("/api/accounts/acc-123")

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"
    assert "connection refused" in body["message"]


# ---------------------------------------------------------------------------
# Contract F42 — static frontend contract strings: the counterparty columns
# and the editable-contact modal that drives the PATCH proxy above.
# ---------------------------------------------------------------------------

CHATUI_INDEX = Path(__file__).resolve().parents[1] / "index.html"


def test_f42_counterparty_columns_and_contact_edit_modal() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    # Both F37 item tables (account drill-down + aging) name the counterparty,
    # and a missing one is marked as a gap rather than shown as a dash (F45).
    # The F65 bucket list adds a third rendering of the same gap.
    assert html.count("<th>Counterparty</th>") == 2
    assert "t.contact_name ? esc(t.contact_name)" in html
    assert html.count('class="cp-missing">missing</span>') == 3
    assert "it.contact_name ? esc(it.contact_name)" in html
    # The edit modal exists with its key fields and PATCHes the proxy path.
    assert 'id="contact-edit-overlay"' in html
    assert 'id="contact-edit-phone"' in html
    assert 'id="contact-edit-postcode"' in html
    assert "'/api/contacts/' + encodeURIComponent(editContactId || '')" in html
    assert "method: 'PATCH'" in html


def test_issue6_contacts_panel_is_scoped_to_the_selected_company() -> None:
    """Issue #6 — the Contacts panel is the SELECTED company's own book.

    Forming a US company beside the UK one must show an empty panel, so the
    list asks the API for the entity scope and every write carries it.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    # The list asks the API for the selected company's book...
    assert "fetch(entityUrl('/api/contacts'))" in html
    # ...a new card is stamped with that company...
    assert "if (AppState.entityId) body.entity_id = AppState.entityId;" in html
    # ...and edits/merges carry the same scope.
    assert (
        "fetch(entityUrl('/api/contacts/' + "
        "encodeURIComponent(editContactId || ''))" in html
    )
    assert (
        "fetch(entityUrl('/api/contacts/' + encodeURIComponent(targetId) + "
        "'/merge')" in html
    )
    # Switching company clears the previous company's cards and re-fetches.
    assert "contactCache = {};\n  var contactsReady = loadContacts();" in html
    # The old "one global book" copy is gone: it was the bug in words.
    assert "shared across all entities" not in html
    assert "Contacts are global" not in html


def test_f51_merge_control_lives_in_the_edit_modal() -> None:
    """The existing Edit modal gains a small Merge-into control (F51)."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert "Merge into…" in html
    assert 'id="contact-edit-merge-select"' in html
    assert 'id="contact-edit-merge-btn"' in html
    assert "function mergeContact()" in html
    # The select lists same-family, active cards, and "both" counts as either.
    assert "function contactMergeCandidates(contact)" in html
    assert "'supplier', 'customer', 'both'" in html
    assert "c.status !== 'archived'" in html
    # It calls the F51 proxy (target in the path, this card as source_id).
    assert "'/api/contacts/' + encodeURIComponent(targetId) + '/merge'" in html
    assert "source_id: editContactId" in html
    # And reloads the list so the archived card disappears.
    assert "closeContactEdit();\n    await loadContacts();" in html


# ---------------------------------------------------------------------------
# Contract F54 — the Invoices panel: four proxy routes (list / create draft /
# send / PDF) forwarding the CALLER's token, plus the frontend contract.
# ---------------------------------------------------------------------------

INVOICE_ID = "6d1f2a3b-4444-4c5d-8e9f-000000000054"

INVOICE_CREATE_BODY = {
    "contact_id": "3f2a1b4c-0000-4a2b-9c3d-000000000001",
    "issue_date": "2026-11-28",
    "due_date": "2026-12-28",
    "lines": [
        {
            "description": "Website design",
            "quantity": 2,
            "unit_price": 8550,
            "vat_rate": "20%",
        }
    ],
    "notes": None,
}

INVOICE_PDF_BYTES = b"%PDF-1.4\n% invoice fixture\n%%EOF\n"


def test_f54_invoice_list_proxy_forwards_query_and_caller_token(
    client: TestClient, admin_upstream
) -> None:
    """GET /api/invoices → /api/v1/invoices/ — the trailing slash is pinned
    (the slash-less URL 307-redirects to a host the browser cannot reach).

    Issue #5 — the selected company rides along as ``entity_id``.
    """
    entity_id = "0b7b5e22-6b1e-4a0e-9f4e-0f0a2b1c3d4e"
    resp = client.get(
        "/api/invoices",
        params={"status": "draft", "limit": "10", "entity_id": entity_id},
    )

    assert resp.status_code == 200
    reqs = [r for r in admin_upstream if r.url.path == "/api/v1/invoices/"]
    assert len(reqs) == 1
    req = reqs[0]
    assert req.method == "GET"
    assert req.url.params.get("status") == "draft"
    assert req.url.params.get("limit") == "10"
    assert req.url.params.get("entity_id") == entity_id
    assert req.headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_f65_aging_invoice_read_proxy_forwards_entity_and_token(
    client: TestClient, admin_upstream
) -> None:
    """GET /api/invoices/{id} is how an aged row opens an out-of-cache invoice."""
    entity_id = "0b7b5e22-6b1e-4a0e-9f4e-0f0a2b1c3d4e"
    resp = client.get(
        f"/api/invoices/{INVOICE_ID}", params={"entity_id": entity_id}
    )

    assert resp.status_code == 200
    req = next(
        r for r in admin_upstream
        if r.url.path == f"/api/v1/invoices/{INVOICE_ID}"
    )
    assert req.method == "GET"
    assert req.url.params.get("entity_id") == entity_id
    assert req.headers.get("authorization", "").startswith("Bearer ")


def test_f65_aging_transaction_read_proxy_forwards_entity_and_token(
    client: TestClient, admin_upstream
) -> None:
    """GET /api/transactions/{id} powers the AP bill's read-only journal."""
    entity_id = "0b7b5e22-6b1e-4a0e-9f4e-0f0a2b1c3d4e"
    tx_id = "11111111-2222-4333-8444-555555555555"
    resp = client.get(f"/api/transactions/{tx_id}", params={"entity_id": entity_id})

    assert resp.status_code == 200
    req = next(
        r for r in admin_upstream
        if r.url.path == f"/api/v1/transactions/{tx_id}"
    )
    assert req.method == "GET"
    assert req.url.params.get("entity_id") == entity_id
    assert req.headers.get("x-entity-id") == entity_id
    assert req.headers.get("authorization", "").startswith("Bearer ")


def test_f54_invoice_create_proxy_forwards_pence_body(
    client: TestClient, admin_upstream
) -> None:
    """POST /api/invoices → /api/v1/invoices/ with the body untouched;
    unit_price stays the integer pence the modal computed (8550, not 85.5)."""
    resp = client.post("/api/invoices", json=INVOICE_CREATE_BODY)

    assert resp.status_code == 200
    reqs = [r for r in admin_upstream if r.url.path == "/api/v1/invoices/"]
    assert len(reqs) == 1
    req = reqs[0]
    assert req.method == "POST"
    sent = json.loads(req.content)
    assert sent == INVOICE_CREATE_BODY
    assert isinstance(sent["lines"][0]["unit_price"], int)
    assert sent["lines"][0]["unit_price"] == 8550
    assert req.headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_f57_invoice_create_proxy_forwards_the_switched_entity(
    client: TestClient, admin_upstream
) -> None:
    """F57 — the UI's switched entity reaches POST /invoices.

    The page sends ``entity_id`` in the body; a switched entity passed as a
    query parameter is merged in when the body has none. Either way the
    upstream create is scoped, so a multi-entity book does not refuse it.
    """
    entity_id = "8c1a2b3d-0000-4a2b-9c3d-00000000000e"
    resp = client.post("/api/invoices", json=INVOICE_CREATE_BODY)

    assert resp.status_code == 200
    req = [r for r in admin_upstream if r.url.path == "/api/v1/invoices/"][-1]
    assert json.loads(req.content) == INVOICE_CREATE_BODY

    resp = client.post(
        "/api/invoices", json=INVOICE_CREATE_BODY, params={"entity_id": entity_id}
    )
    assert resp.status_code == 200
    sent = json.loads(
        [r for r in admin_upstream if r.url.path == "/api/v1/invoices/"][-1].content
    )
    assert sent["entity_id"] == entity_id
    # The rest of the body is untouched.
    assert sent["lines"] == INVOICE_CREATE_BODY["lines"]


JOURNAL_CREATE_BODY = {
    "description": "Owner's capital introduced",
    "effective_date": "2026-02-01",
    "postings": [
        {"account_id": "acc-bank", "debit_amount": 250000, "credit_amount": 0},
        {"account_id": "acc-capital", "debit_amount": 0, "credit_amount": 250000},
    ],
    "idempotency_key": "3f2a1c9e-0000-4b7d-8e11-000000000001",
}


def test_manual_journal_create_proxy_forwards_balanced_pence_postings(
    client: TestClient, admin_upstream
) -> None:
    """POST /api/transactions → /api/v1/transactions/ body untouched.

    The journal modal computes integer pence; the proxy must not rescale or
    strip the legs, and the draft create is the only call it makes.
    """
    resp = client.post("/api/transactions", json=JOURNAL_CREATE_BODY)

    assert resp.status_code == 200
    reqs = [r for r in admin_upstream if r.url.path == "/api/v1/transactions/"]
    assert len(reqs) == 1
    assert reqs[0].method == "POST"
    assert json.loads(reqs[0].content) == JOURNAL_CREATE_BODY
    assert reqs[0].headers.get("authorization")


def test_manual_journal_create_proxy_scopes_the_switched_entity(
    client: TestClient, admin_upstream
) -> None:
    """The switched company rides as X-Entity-Id AND as the entity_id query.

    ``TransactionCreate`` has no ``entity_id`` field, so a body field would
    be ignored; the tenancy layer reads the header and the transaction
    service takes the query explicitly. Header only created a draft the
    scoped post could never find (404).
    """
    entity_id = "8c1a2b3d-0000-4a2b-9c3d-00000000000e"
    resp = client.post(
        "/api/transactions", json=JOURNAL_CREATE_BODY, params={"entity_id": entity_id}
    )

    assert resp.status_code == 200
    req = [r for r in admin_upstream if r.url.path == "/api/v1/transactions/"][-1]
    assert req.headers.get("x-entity-id") == entity_id
    assert req.url.params.get("entity_id") == entity_id
    sent = json.loads(req.content)
    assert "entity_id" not in sent
    assert sent == JOURNAL_CREATE_BODY


def test_manual_journal_post_proxy_forwards_and_scopes(
    client: TestClient, admin_upstream
) -> None:
    """POST /api/transactions/{id}/post reaches the upstream post route."""
    tx_id = "9d8c7b6a-0000-4c5d-9e2f-000000000002"
    entity_id = "8c1a2b3d-0000-4a2b-9c3d-00000000000e"
    resp = client.post(
        f"/api/transactions/{tx_id}/post", params={"entity_id": entity_id}
    )

    assert resp.status_code == 200
    reqs = [
        r for r in admin_upstream
        if r.url.path == f"/api/v1/transactions/{tx_id}/post"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "POST"
    assert reqs[0].headers.get("authorization")
    assert reqs[0].headers.get("x-entity-id") == entity_id
    assert reqs[0].url.params.get("entity_id") == entity_id


def test_manual_journal_post_proxy_passes_the_approval_gate_409(
    client: TestClient, monkeypatch
) -> None:
    """Above the approval threshold the API's 409 must reach the modal.

    The modal offers the approval path from this typed refusal, so a proxy
    that turned it into a generic 502 would strand the entry.
    """
    _reset_admin_login(monkeypatch)
    tx_id = "9d8c7b6a-0000-4c5d-9e2f-000000000003"
    detail = {
        "type": "approval_required",
        "message": "This entry needs a second approval before it can post.",
        "approval_id": "ap-1",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": detail})

    _set_transport(monkeypatch, handler)
    resp = client.post(f"/api/transactions/{tx_id}/post")

    assert resp.status_code == 409
    assert resp.json() == {"detail": detail}


def test_f54_invoice_create_proxy_passes_validation_422(
    client: TestClient, monkeypatch
) -> None:
    """A pydantic 422 passes through so the modal can render the fields."""
    _reset_admin_login(monkeypatch)
    detail = [
        {
            "type": "greater_than",
            "loc": ["body", "lines", 0, "quantity"],
            "msg": "Input should be greater than 0",
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": detail})

    _set_transport(monkeypatch, handler)
    resp = client.post("/api/invoices", json=INVOICE_CREATE_BODY)

    assert resp.status_code == 422
    assert resp.json() == {"detail": detail}


def test_f54_invoice_send_proxy_passes_seller_identity_422(
    client: TestClient, monkeypatch
) -> None:
    """The most likely first refusal: seller identity incomplete.  Its
    detail dict (type + missing_fields) must survive the proxy so the panel
    can name the fields instead of showing a stack trace."""
    captured: list[httpx.Request] = []
    detail = {
        "type": "seller_identity_incomplete",
        "message": "Seller identity incomplete for 'Acme Ltd'.",
        "missing_fields": ["address_line1", "city", "postcode"],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(422, json={"detail": detail})

    _set_transport(monkeypatch, handler)
    resp = client.post(f"/api/invoices/{INVOICE_ID}/send")

    assert resp.status_code == 422
    assert resp.json() == {"detail": detail}
    reqs = [
        r for r in captured
        if r.url.path == f"/api/v1/invoices/{INVOICE_ID}/send"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "POST"
    assert reqs[0].headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_f54_invoice_send_proxy_passes_success_through(
    client: TestClient, admin_upstream
) -> None:
    invoice_id = INVOICE_ID
    resp = client.post(f"/api/invoices/{invoice_id}/send")

    assert resp.status_code == 200
    reqs = [
        r for r in admin_upstream
        if r.url.path == f"/api/v1/invoices/{invoice_id}/send"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "POST"
    assert reqs[0].headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


@pytest.mark.parametrize("source", ["archived", "rendered"])
def test_f54_invoice_pdf_proxy_streams_bytes_and_source_header(
    client: TestClient, monkeypatch, source: str
) -> None:
    """The PDF route is bytes, not JSON: content type, attachment filename
    and X-Invoice-PDF-Source (archived|rendered) all pass through."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            content=INVOICE_PDF_BYTES,
            headers={
                "Content-Type": "application/pdf",
                "Content-Disposition": 'attachment; filename="invoice-INV-2026-0001.pdf"',
                "X-Invoice-PDF-Source": source,
            },
        )

    _set_transport(monkeypatch, handler)
    resp = client.get(f"/api/invoices/{INVOICE_ID}/pdf")

    assert resp.status_code == 200
    assert resp.content == INVOICE_PDF_BYTES
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.headers["x-invoice-pdf-source"] == source
    assert 'invoice-INV-2026-0001.pdf' in resp.headers["content-disposition"]
    reqs = [
        r for r in captured
        if r.url.path == f"/api/v1/invoices/{INVOICE_ID}/pdf"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "GET"
    assert reqs[0].headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_f54_invoice_pdf_proxy_passes_error_json_through(
    client: TestClient, monkeypatch
) -> None:
    """A 404 on the PDF route is JSON, not a broken download."""
    _reset_admin_login(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Invoice not found"})

    _set_transport(monkeypatch, handler)
    resp = client.get(f"/api/invoices/{INVOICE_ID}/pdf")

    assert resp.status_code == 404
    assert resp.json() == {"detail": "Invoice not found"}


def test_f54_invoice_proxy_upstream_unreachable_returns_502(
    client: TestClient, monkeypatch
) -> None:
    _reset_admin_login(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _set_transport(monkeypatch, handler)
    resp = client.get("/api/invoices")

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"


# ── F56 — preview / approve / reject proxies ────────────────────────────────

INVOICE_PREVIEW_BODY = {
    "reference": None,
    "legs": [
        {
            "account_code": "1100",
            "account_name": "Accounts Receivable",
            "debit_pence": 102000,
            "credit_pence": 0,
            "description": "INV — Accounts Receivable",
        },
        {
            "account_code": "4000",
            "account_name": "Sales Revenue",
            "debit_pence": 0,
            "credit_pence": 85000,
            "description": "INV — Revenue",
        },
        {
            "account_code": "2210",
            "account_name": "Output VAT",
            "debit_pence": 0,
            "credit_pence": 17000,
            "description": "INV — Output VAT",
        },
    ],
    "subtotal": 85000,
    "vat_total": 17000,
    "total": 102000,
    "balanced": True,
}


def test_f56_invoice_preview_proxy_forwards_path_and_caller_token(
    client: TestClient, monkeypatch
) -> None:
    """GET /preview → /api/v1/invoices/{id}/preview with the caller's token.

    The preview is JSON (legs + totals + balanced) and the proxy must not
    reshape it: the UI renders exactly what the posting builder returned.
    """
    _reset_admin_login(monkeypatch)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=INVOICE_PREVIEW_BODY)

    _set_transport(monkeypatch, handler)
    resp = client.get(f"/api/invoices/{INVOICE_ID}/preview")

    assert resp.status_code == 200
    assert resp.json() == INVOICE_PREVIEW_BODY
    reqs = [
        r for r in captured
        if r.url.path == f"/api/v1/invoices/{INVOICE_ID}/preview"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "GET"
    assert reqs[0].headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_f56_invoice_approve_proxy_passes_200_pending_through(
    client: TestClient, monkeypatch
) -> None:
    """approve is 200 even when it only queued an approval request.

    `status: "pending_approval"` must survive unchanged: the body's status,
    not the HTTP code, is what stops the UI offering download/send.
    """
    _reset_admin_login(monkeypatch)
    captured: list[httpx.Request] = []
    pending = {
        "status": "pending_approval",
        "transaction_id": "8f0b3c9a-2222-4a2b-9c3d-000000000002",
        "reference": "INV-2026-0001",
        "approval_id": "8f0b3c9a-3333-4a2b-9c3d-000000000003",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=pending)

    _set_transport(monkeypatch, handler)
    resp = client.post(f"/api/invoices/{INVOICE_ID}/approve")

    assert resp.status_code == 200
    assert resp.json() == pending
    reqs = [
        r for r in captured
        if r.url.path == f"/api/v1/invoices/{INVOICE_ID}/approve"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "POST"
    assert reqs[0].headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_f56_invoice_approve_proxy_passes_typed_422_through(
    client: TestClient, monkeypatch
) -> None:
    """A refusal keeps its status and its {type, message} detail."""
    _reset_admin_login(monkeypatch)
    detail = {
        "type": "invoice_not_approvable",
        "message": "Invoice is cancelled, not draft.",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": detail})

    _set_transport(monkeypatch, handler)
    resp = client.post(f"/api/invoices/{INVOICE_ID}/approve")

    assert resp.status_code == 422
    assert resp.json() == {"detail": detail}


def test_f56_invoice_reject_proxy_passes_204_through(
    client: TestClient, monkeypatch
) -> None:
    """reject answers 204 with no body; the proxy must not invent JSON."""
    _reset_admin_login(monkeypatch)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(204)

    _set_transport(monkeypatch, handler)
    resp = client.post(f"/api/invoices/{INVOICE_ID}/reject")

    assert resp.status_code == 204
    assert resp.content == b""
    reqs = [
        r for r in captured
        if r.url.path == f"/api/v1/invoices/{INVOICE_ID}/reject"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "POST"
    assert reqs[0].headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_f56_invoice_reject_proxy_passes_already_posted_422(
    client: TestClient, monkeypatch
) -> None:
    """Rejecting a posted invoice is refused (422 invoice_already_posted);
    the type reaches the UI so it can say "cancel/credit note", not "retry"."""
    _reset_admin_login(monkeypatch)
    detail = {
        "type": "invoice_already_posted",
        "message": "Invoice is already posted; raise a credit note instead.",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": detail})

    _set_transport(monkeypatch, handler)
    resp = client.post(f"/api/invoices/{INVOICE_ID}/reject")

    assert resp.status_code == 422
    assert resp.json() == {"detail": detail}


def test_f54_invoices_panel_and_new_invoice_contract() -> None:
    """Static frontend contract: the Invoices section, integer-pence
    conversion and the API's four VAT rates.

    F56 replaced the modal with a card in the panel (see the F56 tests
    below); the ids that survived are pinned here so F54's arithmetic and
    error rendering cannot drift while the layout changed.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    # Panel + list + the form that now lives in the expandable card.
    assert 'id="invoices-panel"' in html
    assert 'id="invoices-list"' in html
    assert 'id="invoice-card"' in html
    assert 'id="invoice-contact"' in html
    assert 'id="invoice-issue-date"' in html
    assert 'id="invoice-due-date"' in html
    assert 'id="invoice-lines"' in html
    assert 'id="invoice-totals"' in html
    assert 'id="invoice-create-submit"' in html
    # The four proxy calls (list, create, send, PDF). Issue #5 — the list
    # carries the range filters AND the selected company's scope.
    assert "var url = '/api/invoices?limit=50' + invoiceFilterQuery();" in html
    assert "url += '&entity_id=' + encodeURIComponent(AppState.entityId);" in html
    assert "var resp = await fetch(url);" in html
    assert "fetch('/api/invoices', {" in html
    assert "'/api/invoices/' + encodeURIComponent(invoiceId) + '/send'" in html
    assert "'/api/invoices/' + encodeURIComponent(invoiceId) + '/pdf'" in html

    # Pounds → pence is integer string math with a rounding guard: a float
    # multiply turns 85.50 into 8549.999… and truncates to 8549.
    assert "function poundsToPence(value)" in html
    assert "parseInt(m[1] || '0', 10) * 100" in html
    assert "frac.charAt(2) >= '5'" in html
    assert "unit_price: poundsToPence(" in html

    # Due date defaults from the customer's payment_terms ("Net 30"), falling
    # back to 30 days.
    assert "function paymentTermsDays(terms)" in html
    assert "/^net\\s*(\\d+)/i.exec(t)" in html
    assert "return 30;" in html
    assert "function refreshInvoiceDueDate()" in html

    # Exactly the API's four VAT rates in the line select.
    assert '<option value="20%">20%</option><option value="5%">5%</option>' in html
    assert '<option value="0%">0%</option><option value="exempt">exempt</option>' in html
    # F63-4: the running total parses the LABEL into basis points and floors
    # per line exactly as the API does. The removed four-entry percent
    # lookup booked £0 on 8.25% and disagreed with the stored pence.
    assert "function invoiceVatBp(label)" in html
    assert "Math.round(num * 100)" in html
    assert "Math.floor((net || 0) * (bp || 0) / 10000)" in html
    assert "var vat = invoiceVatOn(net, bp);" in html
    # F63-4: a US line's control is its jurisdictions, and a stored label
    # with no option is INSERTED rather than left blank ("" was a 422).
    assert "inv-line-jurisdiction" in html
    assert "'/api/entities/' + encodeURIComponent(id) + '/tax-registrations'" in html
    assert "Register the company in at least one state first" in html
    assert "vat.insertAdjacentHTML('beforeend'," in html

    # A seller-identity 422 names the missing fields readably.
    assert "seller_identity_incomplete" in html
    assert "missing_fields" in html
    assert "SELLER_FIELD_LABELS" in html

    # Empty state tells the user what to do.
    assert "No invoices yet. Click “+ New”" in html


def test_f54_pounds_to_pence_rounds_on_strings() -> None:
    """Execute the page's OWN pounds→pence function under node.

    £85.50 must become 8550: in JavaScript 85.5 * 100 is 8549.999999999999
    and truncates to 8549, so a float multiply would be a penny short on
    every line. Skipped only where node is unavailable (the static contract
    above still pins the string-math implementation there).
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    html = CHATUI_INDEX.read_text(encoding="utf-8")
    start = html.index("var invoiceCache = [];")
    end = html.index("var SELLER_FIELD_LABELS")
    body = (
        "const f = new Function(" + json.dumps(html[start:end])
        + " + '\\nreturn poundsToPence;')();\n"
        + "const cases = [['85.50', 8550], ['85.5', 8550], ['85.', 8500],"
        + " ['£1,234.56', 123456], ['85.499', 8550], ['0.005', 1],"
        + " ['', null], ['.', null], ['abc', null], ['-1', null]];\n"
        + "for (const [value, want] of cases) {\n"
        + "  const got = f(value);\n"
        + "  if (got !== want) throw new Error(JSON.stringify(value)"
        + " + ' => ' + got + ' want ' + want);\n"
        + "}\nconsole.log('ok');\n"
    )
    result = subprocess.run(
        [node, "-e", body], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_f63_4_invoice_vat_is_basis_points_not_a_percent_lookup() -> None:
    """Execute the page's OWN rate helpers under node (F63-4).

    A 20% line and an 8.25% line must price the same here as the API stores
    them: bp = round(percent × 100) and vat = floor(net × bp / 10000). The
    removed lookup answered 0 for every label outside its four entries.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    html = CHATUI_INDEX.read_text(encoding="utf-8")
    start = html.index("var invoiceCache = [];")
    end = html.index("var SELLER_FIELD_LABELS")
    body = (
        "const f = new Function(" + json.dumps(html[start:end])
        + " + '\\nreturn [invoiceVatBp, invoiceVatOn];')();\n"
        + "const [bp, vat] = f;\n"
        + "const rates = [['8.25%', 825], ['7.25%', 725], ['20%', 2000],"
        + " ['5%', 500], ['0%', 0], ['exempt', 0], ['', 0], [null, 0]];\n"
        + "for (const [label, want] of rates) {\n"
        + "  if (bp(label) !== want) throw new Error("
        + "String(label) + ' => ' + bp(label) + ' want ' + want);\n"
        + "}\n"
        + "const amounts = [[10000, 825, 825], [121, 825, 9], [1, 825, 0],"
        + " [10000, 2000, 2000], [333, 500, 16]];\n"
        + "for (const [net, b, want] of amounts) {\n"
        + "  if (vat(net, b) !== want) throw new Error("
        + "net + '@' + b + ' => ' + vat(net, b) + ' want ' + want);\n"
        + "}\nconsole.log('ok');\n"
    )
    result = subprocess.run(
        [node, "-e", body], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


# ---------------------------------------------------------------------------
# Contract F56 — the invoice card above Entry preview, and the shared area
# ---------------------------------------------------------------------------

def test_f56_invoices_panel_moved_into_the_preview_column() -> None:
    """The panel lives in the right column, ABOVE the Entry preview header.

    Before F56 it was the bottom block of the books column (far left). It
    must not move back there, and it must not push the chat column around:
    the panel owns its own scroll inside .orch-pane.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    books = html.index('class="books-pane" id="books-panel"')
    chat = html.index("<!-- ── MIDDLE: CHAT ── -->")
    orch = html.index('class="orch-pane" id="orchestrator-preview"')
    panel = html.index('class="invoices-panel" id="invoices-panel"')
    entry = html.index('<div class="pane-header-title">Entry preview</div>')
    assert books < chat < orch < panel < entry
    # The panel scrolls inside the column, so the chat column never moves.
    invoices_css = html.split(".invoices-panel {", 1)[1].split("}", 1)[0]
    assert "overflow-y:auto" in invoices_css
    assert "max-height" in invoices_css


def test_f56_the_modal_is_replaced_by_an_expandable_card() -> None:
    """+ New opens a blank card in place; a row click opens that invoice."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    assert 'id="invoice-new-overlay"' not in html
    assert "function closeInvoiceNew()" not in html
    assert 'id="invoice-card"' in html
    assert 'id="invoice-card-close"' in html
    assert 'id="invoice-card-title"' in html
    # The card carries its own error area and the details form.
    assert 'id="invoice-new-error"' in html
    for dom_id in (
        "invoice-contact",
        "invoice-issue-date",
        "invoice-due-date",
        "invoice-lines",
        "invoice-totals",
        "invoice-notes",
    ):
        assert f'id="{dom_id}"' in html
    # + New and row-click are wired to the card.
    assert 'onclick="openInvoiceNew()"' in html
    assert "function openInvoiceCard(invoiceId)" in html
    assert 'onclick="openInvoiceCard(' in html
    assert "function closeInvoiceCard(keepPreview)" in html


def test_f56_saving_or_selecting_fetches_the_preview() -> None:
    """Save (create draft) and selection both GET /invoices/{id}/preview,
    which is built by the same builder that posts."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    assert "async function refreshInvoicePreview(inv)" in html
    assert (
        "'/api/invoices/' + encodeURIComponent(inv.id) + '/preview'"
        in html
    )
    # The card stays open after create: the draft is the one being previewed.
    assert "await refreshInvoicePreview(created);" in html
    assert "await refreshInvoicePreview(inv);" in html
    # Approve / Reject are bound to the selected invoice, not the chat draft.
    assert "async function approveInvoicePreview()" in html
    assert "async function rejectInvoicePreview()" in html
    assert (
        "'/api/invoices/' + encodeURIComponent(invoiceId) + '/approve'"
        in html
    )
    assert (
        "'/api/invoices/' + encodeURIComponent(invoiceId) + '/reject'"
        in html
    )
    assert (
        "document.getElementById('invoice-approve').addEventListener("
        "'click', approveInvoicePreview)" in html
    )
    assert (
        "document.getElementById('invoice-reject').addEventListener("
        "'click', rejectInvoicePreview)" in html
    )
    # Reject is a 204 with no body: json() must not be called unconditionally.
    assert "resp.status === 204" in html


def test_f56_the_preview_renders_drcr_in_the_chat_visual_language() -> None:
    """Account code + name, Dr or Cr, amount, totals, balanced indicator."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = html.split("function renderInvoicePreview(inv, p) {", 1)[1]
    body = body.split("\n// After approve/reject", 1)[0]
    assert "legs-table" in body
    assert "leg-code" in body
    assert "leg-name" in body
    assert "inv-leg-tag" in body
    assert "'Dr'" in body and "'Cr'" in body
    assert "fmtMoney(amount)" in body
    assert "Subtotal" in body and "Total" in body
    # Issue #17 — the tax total names the entity's own tax (VAT / Sales tax),
    # never a literal: the same preview must read correctly for a US book.
    assert "taxLabelsFor(currentEntity()).tax" in body
    assert "balanced ✓" in body
    assert "NOT balanced" in body
    # The rendered legs come from the API's legs, never recomputed here.
    assert "(p && p.legs) || []" in body


def test_f56_download_and_send_are_gated_on_posted() -> None:
    """The card reveals Download/Send only after approve returned posted."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    # They start hidden and only setInvoiceCardIssued() shows them.
    assert (
        'class="invoice-card-actions" id="invoice-issued-actions" '
        'style="display:none"' in html
    )
    assert "function setInvoiceCardIssued(posted, sent)" in html
    assert "box.style.display = posted ? 'flex' : 'none';" in html
    # Send disappears once the invoice is sent; Download stays.
    assert "sendBtn.style.display = sent ? 'none' : '';" in html

    block = html.split("async function approveInvoicePreview() {", 1)[1]
    block = block.split("async function rejectInvoicePreview()", 1)[0]
    assert "if (outcome === 'posted')" in block
    posted = block.split("outcome === 'posted'", 1)[1]
    assert "setInvoiceCardIssued(true, false);" in posted
    assert "Posted — nothing else to do." in posted
    assert "} else if (outcome === 'pending_approval') {" in block
    pending = block.split("outcome === 'pending_approval'", 1)[1]
    assert "setInvoiceCardIssued(false, false);" in pending
    assert "btn.disabled = false;" in pending   # retry stays available
    assert "Awaiting approval" in pending
    # Send is the existing endpoint, then Download only.
    send = html.split("async function sendInvoiceCard() {", 1)[1]
    assert "'/api/invoices/' + encodeURIComponent(invoiceId) + '/send'" in send
    assert "setInvoiceCardIssued(true, true);" in send


def test_f56_shared_entry_preview_has_exactly_one_owner() -> None:
    """Whichever renders last owns the area; each hides the other's buttons.

    A chat render must take the area back, and an invoice selection must
    forget the chat's transaction id so its Approve cannot post the wrong
    entry. Both action bars exist, but only one is ever displayed.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    # renderPreview claims the area on EVERY render (preview, null, answer).
    render = html.split("function renderPreview(data) {", 1)[1][:800]
    assert "previewOwnerChat();" in render

    chat_owner = html.split("function previewOwnerChat() {", 1)[1]
    chat_owner = chat_owner.split("function previewOwnerInvoice", 1)[0]
    assert "InvoiceState.previewInvoiceId = null;" in chat_owner
    assert "invoice-preview-actions" in chat_owner
    assert "chat-preview-actions" in chat_owner
    # Hidden is not enough: the replaced invoice buttons are disabled too.
    assert "if (invApprove) invApprove.disabled = true;" in chat_owner
    assert "if (invReject) invReject.disabled = true;" in chat_owner

    inv_owner = html.split("function previewOwnerInvoice() {", 1)[1]
    inv_owner = inv_owner.split("function clearEntryPreview", 1)[0]
    assert "chat-preview-actions" in inv_owner
    assert "invoice-preview-actions" in inv_owner
    assert "OrchState.transactionId = null;" in inv_owner
    assert "document.getElementById('preview-approve')" in inv_owner
    assert "document.getElementById('preview-reject')" in inv_owner

    # One action bar per source.
    assert 'id="chat-preview-actions"' in html
    assert 'id="invoice-preview-actions"' in html
    assert 'id="preview-approve"' in html
    assert 'id="preview-reject"' in html
    assert 'id="invoice-approve"' in html
    assert 'id="invoice-reject"' in html
    # An invoice preview in flight when a chat preview lands must not repaint
    # over it: claims carry a generation and the reply checks it.
    assert "var myGen = previewGen;" in html
    assert "if (myGen !== previewGen) return;" in html
    # Opening + New / rejecting / closing clears the area for neither side.
    clear = html.split("function clearEntryPreview(text, tone) {", 1)[1]
    clear = clear.split("\n// What the list row says", 1)[0]
    assert "chat-preview-actions" in clear
    assert "invoice-preview-actions" in clear
    assert "style.display = 'none'" in clear


def test_f56_stale_replies_cannot_overwrite_a_newer_card_or_view() -> None:
    """A reply that lands after another invoice opened must not paint it.

    The success paths already checked ``previewGen``; the error paths and the
    card's own controls (status line, Download/Send, Approve) did not, so a
    stale approve/send/reject reply could retitle a newer card or write its
    error into a newer view. Both guards are now required.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    assert "function invoiceCardStillShows(invoiceId)" in html

    refresh = html.split("async function refreshInvoicePreview(inv) {", 1)[1]
    refresh = refresh.split("\n// The invoice's DR/CR", 1)[0]
    # Both error paths (HTTP failure and network throw) are guarded.
    assert refresh.count(
        "if (myGen === previewGen && invoiceCardStillShows(inv.id)) {"
    ) == 2

    approve = html.split("async function approveInvoicePreview() {", 1)[1]
    approve = approve.split("async function rejectInvoicePreview()", 1)[0]
    assert "var cardOwns = invoiceCardStillShows(invoiceId);" in approve
    assert "if (cardOwns) setInvoiceCardState(inv);" in approve
    assert "if (cardOwns) setInvoiceCardIssued(true, false);" in approve
    pending = approve.split("outcome === 'pending_approval'", 1)[1]
    assert "if (cardOwns) {" in pending
    assert "setInvoiceCardIssued(false, false);" in pending
    # The error path cannot re-enable a newer card's Approve button.
    assert "var failedCardOwns = invoiceCardStillShows(invoiceId);" in approve

    reject = html.split("async function rejectInvoicePreview() {", 1)[1]
    reject = reject.split("async function sendInvoiceCard()", 1)[0]
    assert "var cardOwns = invoiceCardStillShows(invoiceId);" in reject
    assert "if (cardOwns) closeInvoiceCard(!owns);" in reject

    send = html.split("async function sendInvoiceCard() {", 1)[1]
    assert "var cardOwns = invoiceCardStillShows(invoiceId);" in send
    assert "if (fresh && cardOwns) {" in send
    assert "if (cardOwns) setInvoiceCardIssued(true, true);" in send


def test_f56_inline_script_parses(tmp_path) -> None:
    """node --check on the page's inline script (syntax, not behaviour)."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    # Only bare <script> blocks are inline JS. Splitting at the FIRST
    # <script> and the LAST </script> swallows every tag in between (the
    # page has vendor/attribute scripts), which is a test bug, not a syntax
    # error in the page.
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert scripts, "index.html has no inline script"
    for index, script in enumerate(scripts):
        path = tmp_path / f"inline-{index}.js"
        path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node, "--check", str(path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"inline script {index}: {result.stderr}"


# ── Session auth ───────────────────────────────────────────────────────────


def test_api_requires_a_session() -> None:
    """No cookie -> 401 before any upstream call."""
    anon = TestClient(server.app)
    resp = anon.get("/api/entities")
    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"


def test_login_sets_the_session_cookie(monkeypatch) -> None:
    anon = TestClient(server.app)
    saved = {}

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, **k):
            saved["url"] = url
            saved["json"] = json
            import httpx

            return httpx.Response(
                200,
                json={"access_token": "tok-123", "user": {"email": json["email"]}},
            )

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeClient)
    resp = anon.post(
        "/api/login", json={"email": "owner@example.com", "password": "pw"}
    )
    assert resp.status_code == 200
    assert resp.cookies.get("aa_session") == "tok-123"
    assert saved["url"].endswith("/api/v1/auth/login")


def _jwt_with_exp(exp: int) -> str:
    """A token whose ``exp`` claim a test can read; the signature is unused."""
    import base64
    import json

    payload = (
        base64.urlsafe_b64encode(json.dumps({"sub": "u", "exp": exp}).encode())
        .rstrip(b"=")
        .decode()
    )
    return f"header.{payload}.signature"


def _login_with_token(monkeypatch, token: str):
    """POST /api/login against a fake upstream that returns ``token``."""
    anon = TestClient(server.app)

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, **k):
            import httpx

            return httpx.Response(
                200,
                json={"access_token": token, "user": {"email": json["email"]}},
            )

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeClient)
    return anon.post(
        "/api/login", json={"email": "owner@example.com", "password": "pw"}
    )


def test_login_cookie_is_secure_and_expires_with_the_token(monkeypatch) -> None:
    """M4 — the password login set no Secure flag while the sandbox redeem
    path did, so the main session cookie could cross plaintext HTTP."""
    import re
    import time

    monkeypatch.delenv("COOKIE_SECURE", raising=False)
    resp = _login_with_token(monkeypatch, _jwt_with_exp(int(time.time()) + 900))

    header = resp.headers["set-cookie"].lower()
    assert "secure" in header
    assert "httponly" in header
    assert "samesite=strict" in header
    match = re.search(r"max-age=(\d+)", header)
    assert match is not None
    # The cookie now dies with the access token instead of living as a
    # session cookie that outlives it.
    assert 850 <= int(match.group(1)) <= 900


def test_login_cookie_follows_cookie_secure(monkeypatch) -> None:
    """``COOKIE_SECURE=0`` remains the one way to drop the flag (local dev)."""
    import time

    monkeypatch.setenv("COOKIE_SECURE", "0")
    resp = _login_with_token(monkeypatch, _jwt_with_exp(int(time.time()) + 900))

    header = resp.headers["set-cookie"].lower()
    assert "secure" not in header
    assert "httponly" in header


def test_login_with_an_opaque_token_falls_back_to_a_session_cookie(monkeypatch) -> None:
    """A token whose lifetime cannot be read must not crash the login."""
    monkeypatch.delenv("COOKIE_SECURE", raising=False)
    resp = _login_with_token(monkeypatch, "tok-not-a-jwt")

    header = resp.headers["set-cookie"].lower()
    assert "aa_session=tok-not-a-jwt" in header
    assert "secure" in header
    assert "max-age" not in header


def test_login_rejects_bad_credentials(monkeypatch) -> None:
    anon = TestClient(server.app)

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, **k):
            import httpx

            return httpx.Response(401, json={"detail": "bad"})

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeClient)
    resp = anon.post(
        "/api/login", json={"email": "owner@example.com", "password": "wrong"}
    )
    assert resp.status_code == 401
    assert "aa_session" not in resp.cookies


def test_login_passes_a_throttle_refusal_through(monkeypatch) -> None:
    """The API's 429 is not flattened into "bad password".

    A 401 would invite a retry that lengthens the lockout, so the status and
    the wait must survive the proxy.
    """
    anon = TestClient(server.app)

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, **k):
            import httpx

            return httpx.Response(
                429,
                json={"detail": "Too many login attempts. Try again later."},
                headers={"retry-after": "137"},
            )

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeClient)
    resp = anon.post(
        "/api/login", json={"email": "owner@example.com", "password": "x"}
    )
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "137"
    assert resp.json()["type"] == "login_throttled"
    assert "aa_session" not in resp.cookies


def test_signup_sets_cookie_and_forwards_setup_token(monkeypatch) -> None:
    anon = TestClient(server.app)
    saved = {}

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None, **k):
            saved["url"] = url
            saved["json"] = json
            saved["headers"] = headers or {}
            import httpx

            return httpx.Response(
                201,
                json={
                    "access_token": _jwt_with_exp(4102444800),
                    "user": {"email": json["email"], "role": "viewer"},
                },
            )

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeClient)
    resp = anon.post(
        "/api/signup",
        json={
            "display_name": "New User",
            "email": "new@example.com",
            "password": "Correct-Horse-Battery-9!",
            "setup_token": "setup-secret",
        },
    )
    assert resp.status_code == 200
    assert resp.cookies.get("aa_session")
    assert saved["url"].endswith("/api/v1/auth/signup")
    assert saved["headers"]["X-Setup-Token"] == "setup-secret"
    assert "setup_token" not in saved["json"]
    assert saved["json"]["email"] == "new@example.com"


def test_signup_passes_refusal_detail_through(monkeypatch) -> None:
    anon = TestClient(server.app)

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None, **k):
            import httpx

            return httpx.Response(409, json={"detail": "Email is already registered"})

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeClient)
    resp = anon.post(
        "/api/signup",
        json={
            "display_name": "New User",
            "email": "new@example.com",
            "password": "Correct-Horse-Battery-9!",
        },
    )
    assert resp.status_code == 409
    payload = resp.json()
    assert payload["type"] == "signup_failed"
    assert payload["detail"] == "Email is already registered"
    assert "aa_session" not in resp.cookies


def test_signup_requires_name_email_and_password() -> None:
    anon = TestClient(server.app)
    resp = anon.post("/api/signup", json={"email": "new@example.com"})
    assert resp.status_code == 400
    assert resp.json()["type"] == "missing_fields"


def test_settings_rejects_a_non_http_url(client: TestClient, admin) -> None:
    resp = client.post("/api/settings", json={"api_base_url": "file:///etc/passwd"})
    assert resp.status_code == 400
    assert resp.json()["type"] == "invalid_api_url"


# ---------------------------------------------------------------------------
# Approval policy + approving a request (the dead end the owner hit)
# ---------------------------------------------------------------------------


def test_approval_settings_get_forwards_to_the_api(
    client: TestClient, upstream
) -> None:
    resp = client.get("/api/approval-settings")

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "GET"
    assert echo["path"] == "/api/v1/approval-settings/"


def test_approval_settings_put_forwards_the_body(
    client: TestClient, upstream
) -> None:
    body = {"dual_approval_enabled": True, "dual_approval_threshold_pence": 250000}

    resp = client.put("/api/approval-settings", json=body)

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "PUT"
    assert json.loads(echo["body"]) == body


def test_approving_a_request_forwards_with_the_callers_path(
    client: TestClient, upstream
) -> None:
    approval_id = "1733a82b-125d-4396-a934-bc384328f432"

    resp = client.post(f"/api/approvals/{approval_id}/approve", json={"comment": "ok"})

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "POST"
    assert echo["path"] == f"/api/v1/approvals/{approval_id}/approve"
    assert json.loads(echo["body"]) == {"comment": "ok"}


# ---------------------------------------------------------------------------
# Session validity — the page asks the API, not the cookie jar
#
# A cookie that exists is not a session. The UI used /api/account, which never
# looked at the token, so an expired one left the app open with every call
# 401 and no login form: the lockout this covers.
# ---------------------------------------------------------------------------


def test_session_reports_the_user_for_a_valid_cookie(
    client: TestClient, monkeypatch
) -> None:
    _set_transport(
        monkeypatch,
        lambda req: httpx.Response(200, json={"id": "u1", "email": "john@kolega.ai"}),
    )

    resp = client.get("/api/session")

    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.json()["user"]["email"] == "john@kolega.ai"


def test_session_calls_the_api_with_the_callers_own_token(
    client: TestClient, upstream
) -> None:
    client.get("/api/session")

    assert upstream[0].headers["authorization"] == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


def test_session_rejects_an_expired_cookie_and_clears_it(
    client: TestClient, monkeypatch
) -> None:
    _set_transport(monkeypatch, lambda req: httpx.Response(401, json={"detail": "expired"}))

    resp = client.get("/api/session")

    assert resp.status_code == 401
    assert resp.json()["type"] == "session_expired"
    # The dead cookie is dropped, so the next load starts clean.
    assert "aa_session" in resp.headers.get("set-cookie", "")


def test_session_survives_the_api_being_down(client: TestClient, monkeypatch) -> None:
    def boom(request):
        raise httpx.ConnectError("down")

    _set_transport(monkeypatch, boom)

    resp = client.get("/api/session")

    # An unreachable API is not an expired session: do not throw the user out.
    assert resp.status_code == 503


def test_session_without_a_cookie_is_unauthenticated(monkeypatch) -> None:
    bare = TestClient(server.app)

    resp = bare.get("/api/session")

    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"


def test_setting_a_counterparty_forwards_the_patch(
    client: TestClient, upstream
) -> None:
    """The repair path for a row recorded with no counterparty."""
    tx = "d85537c6-82cc-48c6-b70c-480bf665798c"

    resp = client.patch(f"/api/transactions/{tx}/counterparty", json={"contact": "cash"})

    assert resp.status_code == 200
    echo = resp.json()
    assert echo["method"] == "PATCH"
    assert echo["path"] == f"/api/v1/transactions/{tx}/counterparty"
    assert json.loads(echo["body"]) == {"contact": "cash"}


def test_the_contacts_list_has_a_floor_height() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    """Twelve contacts once rendered into a 16px box — the panel looked empty.

    The add-form does not shrink (a dozen inputs), and the list had
    `min-height:0`, so `flex:1` gave it whatever was left: 16 pixels. A card
    created while approving was therefore invisible even though it existed.
    """
    assert "min-height:150px" in html       # the list keeps a usable floor
    assert "max-height:52%" in html         # the form scrolls inside its half


def test_topbar_pills_set_their_own_colour() -> None:
    """A <button> does not inherit `color`: unset, the label renders in the
    browser's button colour (near-black) on a dark pill and disappears."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    pill = html.split(".topbar-pill {", 1)[1].split("}", 1)[0]
    assert "color:var(--text2)" in pill
    assert ".topbar-pill:hover" in html


def test_settings_offers_a_sign_out() -> None:
    """There was no way to end a session from the UI at all."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    assert 'onclick="signOut()"' in html
    assert "window.signOut = async function()" in html
    assert "fetch('/api/logout'" in html
    # and it says who is signed in, so the button has a subject
    assert 'id="settings-user"' in html
    assert "/api/session" in html


def test_f52_company_modal_carries_the_seller_identity() -> None:
    """The invoice PDF prints the SELLER from the entity (F52).

    Without these fields in the Company modal there is no way, from a clean
    book, to satisfy the seller check — the first Send would 422 and the
    user would have no way to fix it in the product.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    for field in (
        "co-address1",
        "co-address2",
        "co-city",
        "co-postcode",
        "co-country",
        "co-company-number",
        "co-email",
        "co-phone",
    ):
        assert 'id="' + field + '"' in html

    # ...and the save body actually carries them (a form field the PATCH
    # never sends is decoration).
    for field in (
        "address_line1",
        "address_line2",
        "city",
        "postcode",
        "country",
        "company_number",
        "email",
        "phone",
    ):
        assert field + ":" in html

    # The view tells the user these appear on invoices, and says so plainly
    # when they are unset.
    assert "Address (printed on invoices)" in html
    assert "— not set —" in html


def test_f52_the_missing_seller_address_is_said_before_approving() -> None:
    """An unprintable invoice must warn while the user can still act on it.

    The live sequence this covers: approve → posted → Download → raw JSON in a
    new tab naming address_line1, city, postcode. The same sentence belongs on
    the card before the approval, and the download must report it in place.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    # The warning element, and the rule mirrored from the API.
    assert 'id="invoice-seller-warning"' in html
    assert "function sellerIdentityProblem(" in html
    assert "var SELLER_REQUIRED = ['address_line1', 'city', 'postcode']" in html
    assert "entity.vat_registered && !(entity.vat_number || '').trim()" in html
    # Rendered when the card opens (new) and on every repaint.
    assert html.count("renderInvoiceSellerWarning();") >= 3
    assert "cannot be printed yet" in html
    assert "Company \\u2192 Edit" in html or "Company → Edit" in html

    # The download fetches, so a refusal is a sentence — not a new tab of JSON.
    assert "window.open('/api/invoices/" not in html
    assert "async function downloadInvoicePdf(" in html
    assert "await resp.blob()" in html
    assert "setPreviewStatus('Cannot print this invoice yet — '" in html


def test_issue12_add_company_collects_the_seller_address() -> None:
    """Issue #12 — a company created in the app could not download a PDF.

    The live sequence: create a company (Add company) → generate an invoice →
    Download → **422 `seller_identity_incomplete`**, because the form never
    asked for the business address the seller block prints, and the invoice
    card could only point at 🏢 Company → Edit. The form now asks for it at
    creation and refuses a company that could not print its own invoices.

    (The API's refusal is contract F52 and stays: an invoice names the
    seller, and a document naming nobody is a false document.)
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    # The fields exist in the Add company modal…
    for field in (
        "add-company-address1",
        "add-company-address2",
        "add-company-city",
        "add-company-postcode",
        "add-company-country",
    ):
        assert 'id="' + field + '"' in html

    submit = html.split("window.submitAddCompany", 1)[1].split(
        "document.getElementById('add-company-btn')", 1
    )[0]

    # …the three the API requires are checked before the company exists…
    assert "if (!address1) missingAddress.push('address line 1');" in submit
    assert "if (!city) missingAddress.push('city');" in submit
    assert "if (!postcode) missingAddress.push('postcode');" in submit
    assert "cannot be left blank" in submit

    # …and the POST body carries them (a field the request never sends is
    # decoration).
    body = submit.split("var body = {", 1)[1].split("};", 1)[0]
    for field in ("address_line1", "address_line2", "city", "postcode", "country"):
        assert field + ":" in body, field
    assert "address_line1: address1" in body
    assert "postcode: postcode" in body
    assert "country: postalCountry" in body

    # The postal country follows the jurisdiction, so a US company prints
    # "United States" rather than the model's UK default.
    assert "countryEl.value = profile.name" in html


def test_issue12_the_vat_number_is_asked_for_with_the_registration() -> None:
    """The other half of F52 on the same form: a tax-registered seller whose
    number is blank is refused at Download, so the form says it up front.

    Issue #17 — the message is built from the jurisdiction's words, so the
    same check reads "VAT number" for a GB company and "Sales tax permit" for
    a US one; the literal it used to assert is the UK-only wording.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    add = html.split("window.submitAddCompany", 1)[1].split(
        "document.getElementById('add-company-btn')", 1
    )[0]
    assert "if (vatRegistered && !vatNumber)" in add
    assert "tax.registered" in add and "tax.number" in add
    assert "profile.tax_labels" in add

    save = html.split("window.saveCompanyEdit", 1)[1].split("\n};", 1)[0]
    assert "document.getElementById('co-vat').checked" in save
    assert "tax.registered" in save and "tax.number" in save


def test_issue12_the_company_edit_form_can_save_a_non_gb_company() -> None:
    """Issue #12 — the documented remedy was itself refused.

    The edit modal's legal-type and framework <select>s were the fixed UK
    lists. A US company (llc / us-gaap) has no matching <option>, so the
    browser reported ``select.value === ""``, the PATCH was refused with
    "framework must be one of …", and the business address — the one thing
    whose absence makes every invoice Download answer 422 — could never be
    saved. The options now come from the entity's own jurisdiction profile,
    the same table Add company reads.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    edit_modal = html.split(
        '<div class="admin-form" id="company-details-edit"', 1
    )[1].split('<div class="modal-btn-row" id="company-view-actions"', 1)[0]
    # No fixed UK list: an option set that cannot hold the stored value is
    # what made the save impossible.
    assert '<option value="limited_company">' not in edit_modal
    assert '<option value="uk-gaap">' not in edit_modal
    assert 'id="co-legal-type"></select>' in edit_modal
    assert 'id="co-framework"></select>' in edit_modal

    fill = html.split("function fillCompanyEditFrom", 1)[1].split("\n}", 1)[0]
    assert "profile.legal_types" in fill
    assert "profile.frameworks" in fill
    assert "fillSelect('co-legal-type'" in fill
    assert "fillSelect('co-framework'" in fill

    # The profile is fetched before the form is filled.
    start = html.split("window.startCompanyEdit", 1)[1].split("\n};", 1)[0]
    assert "await setupOptionsForJurisdiction(e.jurisdiction)" in start
    assert "async function setupOptionsForJurisdiction(" in html

    # Belt and braces: even a select that somehow reads back "" must not take
    # the address save down with it.
    save = html.split("window.saveCompanyEdit", 1)[1].split("\n};", 1)[0]
    assert "'co-legal-type').value || e.legal_type" in save
    assert "'co-framework').value || e.framework" in save

    # A company made by the old form carries the model's untouched
    # "United Kingdom" default whatever its jurisdiction; showing that would
    # print a false country on the invoice.
    assert "postalCountry === 'United Kingdom'" in fill
    assert "postalCountry = profile.name" in fill


def test_f57_each_invoice_line_names_its_revenue_account() -> None:
    """The panel path must be able to choose the account the API now accepts.

    A hand-made (complex) invoice is the one place a per-line account matters,
    and the field exists on the API from F57. A form that cannot set it would
    post every line to 4000.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert "loadInvoiceAccounts" in html
    assert "inv-line-account" in html
    assert "revenue_account_code: (row.querySelector('.inv-line-account') || {}).value || null" in html
    assert "revenue_account_code: raw[i].revenue_account_code" in html
    # The chart is loaded before the card renders its lines, and a stored code
    # that is no longer in the chart still shows.
    assert html.count("await loadInvoiceAccounts();") >= 2
    assert "still has to show" in html


def test_f57_the_revenue_account_cache_follows_the_entity() -> None:
    """A company switch must refetch the chart the line select draws on.

    The cache holds the previous entity's accounts; offering them after a
    switch means a sale is offered accounts its entity does not have.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    switch = html.split("function switchEntity(", 1)[1].split("function ", 1)[0]
    assert "_invoiceRevenueAccounts = null" in switch


# ---------------------------------------------------------------------------
# Contract F58 — a draft is corrected in place, and the customer is named by
# the invoice's own response (the chat hand-off used to show a blank one).
# ---------------------------------------------------------------------------


def test_f58_invoice_patch_proxy_forwards_body_and_caller_token(
    client: TestClient, monkeypatch
) -> None:
    """PATCH /api/invoices/{id} → /api/v1/invoices/{id} with the caller.

    The edit is a mutation of a draft's amounts, so the API must see the
    real person; the response (with ``contact_name``) passes through as-is.
    """
    _reset_admin_login(monkeypatch)
    captured: list[httpx.Request] = []
    updated = {
        "id": INVOICE_ID,
        "contact_id": "3f2a1b4c-0000-4a2b-9c3d-000000000001",
        "contact_name": "SweetMoments.me",
        "status": "draft",
        "total": 120000,
        "lines": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=updated)

    _set_transport(monkeypatch, handler)
    body = {"notes": "fixed", "due_date": "2026-12-28"}
    resp = client.patch(f"/api/invoices/{INVOICE_ID}", json=body)

    assert resp.status_code == 200
    assert resp.json() == updated
    reqs = [
        r for r in captured if r.url.path == f"/api/v1/invoices/{INVOICE_ID}"
    ]
    assert len(reqs) == 1
    assert reqs[0].method == "PATCH"
    assert reqs[0].headers.get("authorization") == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"
    assert json.loads(reqs[0].content) == body


def test_f58_invoice_patch_proxy_passes_not_editable_422_through(
    client: TestClient, monkeypatch
) -> None:
    """A draft whose journal exists is refused; the type reaches the card."""
    _reset_admin_login(monkeypatch)
    detail = {
        "type": "invoice_not_editable",
        "message": "Its journal entry already exists — reject and recreate it.",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": detail})

    _set_transport(monkeypatch, handler)
    resp = client.patch(f"/api/invoices/{INVOICE_ID}", json={"notes": "late"})

    assert resp.status_code == 422
    assert resp.json() == {"detail": detail}


def test_f58_the_customer_select_uses_the_invoices_own_name() -> None:
    """The 'unknown id' option is named by contact_name, never by the cache.

    The reported defect: the invoice was linked to the right contact, but
    ``invoiceContactName(id)`` had never cached that id, so the card showed a
    blank customer. Both card-opening paths now also refresh the contacts
    unconditionally, so the dropdown is complete after a chat hand-off.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert "function populateInvoiceContactSelect(selectedId, selectedName)" in html
    assert "name: selectedName || invoiceContactName(selectedId)" in html
    assert "populateInvoiceContactSelect(inv.contact_id, inv.contact_name)" in html
    # Rows and the preview's header prefer the API's name too.
    assert "function invoiceCustomerName(inv)" in html
    assert "inv.contact_name || invoiceContactName(inv.contact_id)" in html

    # openInvoiceCard fills the form (which passes the name) on every open.
    card = html.split("async function openInvoiceCard(invoiceId) {", 1)[1].split("\n}", 1)[0]
    assert "fillInvoiceForm(inv);" in card

    for opener in (
        "async function openInvoiceCard(invoiceId)",
        "async function openChatSaleInvoice(invoiceId)",
    ):
        block = html.split(opener, 1)[1].split("\n}", 1)[0]
        assert "await loadContacts();" in block
        assert "if (!Object.keys(contactCache).length) await loadContacts();" not in block


def test_f58_a_draft_with_no_journal_is_editable_in_place() -> None:
    """Edit → Save changes / Cancel on the card; PATCH only what changed.

    Editable is exactly a draft with no journal: the customer, dates, lines
    (description / qty / price / VAT / account) and notes are unlocked in
    the SAME form, and Save re-fetches the preview so the DR/CR matches.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    for dom_id in (
        "invoice-edit",
        "invoice-edit-save",
        "invoice-edit-cancel",
        "invoice-edit-hint",
    ):
        assert f'id="{dom_id}"' in html
    assert 'onclick="startInvoiceEdit()"' in html
    assert 'onclick="saveInvoiceEdit()"' in html
    assert 'onclick="cancelInvoiceEdit()"' in html

    assert "function invoiceIsEditable(inv)" in html
    assert "inv.status === 'draft' && !inv.transaction_id" in html

    start = html.split("function startInvoiceEdit() {", 1)[1].split("\n}", 1)[0]
    assert "if (!invoiceIsEditable(inv)) return;" in start
    assert "setInvoiceFormEnabled(true);" in start   # the existing form unlocks
    assert "setInvoiceFormEnabled(false);" in html.split(
        "function cancelInvoiceEdit() {", 1
    )[1].split("\n}", 1)[0]

    # Lines still come from the one reader the create path uses.
    payload = html.split("function invoiceLinesPayload(errEl) {", 1)[1].split("\n}", 1)[0]
    assert "var raw = readInvoiceLines();" in payload

    save = html.split("async function saveInvoiceEdit() {", 1)[1].split("\n}", 1)[0]
    assert "if (!invoiceIsEditable(inv)) return;" in save
    assert "method: 'PATCH'" in save
    assert "encodeURIComponent(inv.id)" in save
    assert "if (JSON.stringify(lines) !== invoiceLinesJson(inv)) body.lines = lines;" in save
    # Reload the list, re-open the card (which re-fetches the preview).
    assert "await loadInvoices();" in save
    assert "await openInvoiceCard(fresh.id);" in save
    card = html.split("async function openInvoiceCard(invoiceId) {", 1)[1].split("\n}", 1)[0]
    assert "await refreshInvoicePreview(inv);" in card


def test_f58_a_card_with_a_journal_or_a_sent_status_is_read_only() -> None:
    """A posted/sent/pending card cannot be edited, and says why.

    A journal-bearing invoice is awaiting or holding an approval — the entry
    a human reviewed must not change underneath it — so it is rejected and
    recreated instead. Edit is hidden and Save refuses even if clicked.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    state = html.split("function setInvoiceEditState(inv) {", 1)[1].split("\n}", 1)[0]
    assert "var editable = invoiceIsEditable(inv);" in state
    assert "editBtn.style.display = editable ? '' : 'none';" in state

    hint = html.split("function invoiceEditHint(inv) {", 1)[1].split("\n}", 1)[0]
    assert "inv.status !== 'draft'" in hint
    assert "inv.transaction_id" in hint
    assert "reject it and create a new draft" in hint

    # Opening a stored invoice paints the state; a just-created draft offers
    # Edit immediately (the most likely correction).
    card = html.split("async function openInvoiceCard(invoiceId) {", 1)[1].split("\n}", 1)[0]
    assert "setInvoiceEditState(inv);" in card
    submit = html.split("async function submitInvoice() {", 1)[1].split(
        "\n// Same origin as the page", 1
    )[0]
    assert "setInvoiceEditState(created);" in submit
    # And a decision that links the journal locks the card it just decided on.
    approve = html.split("async function approveInvoicePreview() {", 1)[1].split(
        "async function rejectInvoicePreview()", 1
    )[0]
    assert "setInvoiceFormEnabled(false);" in approve
    assert "setInvoiceEditState(inv);" in approve


# ---------------------------------------------------------------------------
# Contract F59 — an editable draft opens in edit mode, the page must
# revalidate, and a draft shows the number approval WOULD issue.
# ---------------------------------------------------------------------------


def test_f59_an_editable_draft_opens_the_card_in_edit_mode() -> None:
    """Clicking an editable draft lands with the form already live.

    The owner opened a draft and found the customer and account dropdowns
    disabled. ``openInvoiceCard`` still paints the edit/read-only state, and
    then enters edit mode when — and only when — the invoice is editable.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    card = html.split("async function openInvoiceCard(invoiceId) {", 1)[1].split(
        "\n}", 1
    )[0]
    assert "fillInvoiceForm(inv);" in card
    assert "setInvoiceFormEnabled(false);" in card
    assert "setInvoiceEditState(inv);" in card
    assert "if (invoiceIsEditable(inv)) startInvoiceEdit();" in card
    # Populated first, switched on after: the editor runs on the stored values.
    assert card.index("fillInvoiceForm(inv);") < card.index(
        "if (invoiceIsEditable(inv)) startInvoiceEdit();"
    )
    # Leaving/returning to edit mode keeps the same guard.
    start = html.split("function startInvoiceEdit() {", 1)[1].split("\n}", 1)[0]
    assert "if (!invoiceIsEditable(inv)) return;" in start


def test_f59_the_page_must_revalidate_so_a_deploy_is_never_stale(
    client: TestClient,
) -> None:
    """index.html is the app: no-cache means a cached copy is revalidated."""
    resp = client.get("/")

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-cache"


def test_f59_a_draft_preview_names_the_number_approval_would_issue() -> None:
    """The proposed number is shown, labelled as taken AT approval."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert 'id="invoice-proposed-ref"' in html
    assert "function setProposedReference(text)" in html

    render = html.split("function renderInvoicePreview(inv, p) {", 1)[1].split(
        "\n}", 1
    )[0]
    assert "p.proposed_reference" in render
    assert "Will be issued as " in render
    assert " on approval" in render
    assert "the number is taken " in render
    assert "at approval, so another draft approved first would take it." in render
    # A stored reference always wins over the proposal.
    assert "var ref = (p && p.reference) || inv.reference || proposed || 'draft';" in render
    # And the chat taking the shared preview area clears the line.
    owner = html.split("function previewOwnerChat() {", 1)[1].split("\n}", 1)[0]
    assert "setProposedReference('');" in owner


# ---------------------------------------------------------------------------
# Contract F60 — the invoice list is a window on a growing table.
# It collapses, and a date range decides what it shows. Both are remembered,
# and the range is applied by the API, so the count is the true count.
# ---------------------------------------------------------------------------


def test_f60_the_invoice_list_collapses_and_the_state_is_remembered() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    # The toggle lives in the panel header and starts expanded. Collapsing is
    # F61's shared mechanism (one map of panes), not an invoices-only flag.
    assert 'id="invoices-toggle"' in html
    assert 'aria-expanded="true"' in html
    assert "onclick=\"togglePaneCollapse('invoices-panel')\"" in html
    assert "function togglePaneCollapse(panelId)" in html
    # The rows AND the filter hide with it — the header alone is the saving.
    assert 'class="invoices-list sb collapse-target"' in html
    assert 'class="invoices-filter-row collapse-target"' in html

    # Remembered across reloads, and a corrupt preference must not break it.
    assert "var INVOICE_FILTER_KEY = 'aa.invoices.filter';" in html
    load = html.split("function loadInvoiceFilter() {", 1)[1].split("\n}", 1)[0]
    assert "localStorage.getItem(INVOICE_FILTER_KEY)" in load
    assert "catch (e) {" in load
    assert "localStorage.setItem(INVOICE_FILTER_KEY" in html.split(
        "function saveInvoiceFilter() {", 1
    )[1].split("\n}", 1)[0]


def test_f60_the_range_is_sent_to_the_api_not_applied_to_one_page() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    load_body = html.split("async function loadInvoices(contactsReady) {", 1)[1]
    load_body = load_body.split("function markInvoiceListSelection()", 1)[0]
    assert "var url = '/api/invoices?limit=50' + invoiceFilterQuery();" in load_body
    # Issue #5 — the same request names the selected company.
    assert "entity_id=" in load_body

    query = html.split("function invoiceFilterQuery() {", 1)[1].split("\n}", 1)[0]
    assert "'&date_from='" in query
    assert "'&date_to='" in query
    assert "encodeURIComponent(b.from)" in query
    assert "encodeURIComponent(b.to)" in query


def test_f60_a_preset_is_a_whole_period_and_every_preset_is_offered() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    for value in ("month", "30", "90", "year", "all", "custom"):
        assert '<option value="%s">' % value in html, value

    # "This month" must cover the whole month: a later-dated invoice belongs.
    rng = html.split("function invoiceRangeFor(preset, from, to) {", 1)[1].split(
        "\n}", 1
    )[0]
    assert "new Date(y, m, 1)" in rng
    assert "new Date(y, m + 1, 0)" in rng
    assert "y + '-01-01', to: y + '-12-31'" in rng


def test_f60_the_count_is_the_matched_total_and_an_empty_range_says_so() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert 'id="invoice-count"' in html
    assert 'id="invoices-truncated"' in html
    assert "renderInvoiceCount(data && data.total, invoiceCache.length);" in html

    count = html.split("function renderInvoiceCount(total, shown) {", 1)[1].split(
        "\n}", 1
    )[0]
    assert "total > shown" in count
    # A filtered-empty list is not the same answer as an empty ledger.
    assert "No invoices issued in this range." in html
    assert "Show all time" in html
    assert 'onclick="setInvoiceRange(' in html


# ---------------------------------------------------------------------------
# Contract F61 — every pane collapses to its header, and remembers it.
# This is a privacy control as much as a space control: the office should not
# have to see the whole ledger between tasks.
# ---------------------------------------------------------------------------


def test_f61_each_named_pane_has_a_toggle_and_hides_its_body() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    # The four panes the owner asked for (invoices came first, in F60).
    for panel in ("books-panel", "contacts-panel", "reports-pane", "invoices-panel"):
        assert "onclick=\"togglePaneCollapse('%s')\"" % panel in html, panel
        assert 'id="%s"' % panel in html, panel

    # Each body that must disappear carries the class the rule targets.
    for target in (
        'class="books-output sb collapse-target" id="books-output"',
        'class="books-sources collapse-target" id="books-sources"',
        'class="contacts-list sb collapse-target" id="contacts-list"',
        'class="contacts-add collapse-target"',
        'class="report-controls collapse-target"',
        'class="report-output collapse-target" id="report-output"',
        'class="report-crosscheck collapse-target" id="report-crosscheck"',
    ):
        assert target in html, target

    assert ".pane-collapsed > .collapse-target { display:none !important; }" in html


def test_f61_collapsing_books_must_not_collapse_contacts_inside_it() -> None:
    """Contacts is nested in Books — the rule has to be a child selector."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    # Contacts lives inside the books pane...
    books = html.split('<div class="books-pane" id="books-panel">', 1)[1]
    books = books.split('<div class="chat-panel">', 1)[0]
    assert 'id="contacts-panel"' in books

    # ...so a DESCENDANT rule would take Contacts' body with it. Guard the
    # selector itself, since that is the whole bug.
    assert ".pane-collapsed .collapse-target" not in html
    assert ".pane-collapsed > .collapse-target" in html


def test_f61_the_collapsed_set_is_remembered_across_reloads() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert "var PANE_COLLAPSE_KEY = 'aa.panes.collapsed';" in html
    assert "function loadPaneCollapse()" in html
    assert "function applyPaneCollapse()" in html
    assert "function setPaneCollapsed(panelId, collapsed)" in html

    load = html.split("function loadPaneCollapse() {", 1)[1].split("\n}", 1)[0]
    assert "localStorage.getItem(PANE_COLLAPSE_KEY)" in load
    assert "catch (e) {" in load  # a corrupt preference must not break layout
    save = html.split("function savePaneCollapse() {", 1)[1].split("\n}", 1)[0]
    assert "localStorage.setItem(PANE_COLLAPSE_KEY" in save

    # Restored before the panels are populated, so nothing flashes open first.
    init = html.split("(async function init() {", 1)[1].split("\n", 6)
    assert any("loadPaneCollapse();" in line for line in init)
    assert any("applyPaneCollapse();" in line for line in init)


def test_f61_the_chevron_flips_and_says_what_it_will_do() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    setter = html.split("function setPaneCollapsed(panelId, collapsed) {", 1)[1].split(
        "\n}", 1
    )[0]
    assert "btn.textContent = on ? '▸' : '▾';" in setter
    assert "btn.setAttribute('aria-expanded', String(!on));" in setter
    assert "(on ? 'Show ' : 'Hide ') + (btn.getAttribute('data-pane-noun')" in setter
    # Each button names its own pane, so the tooltip is never "this panel".
    for noun in ("the books", "the contacts", "the reports", "the invoice list"):
        assert 'data-pane-noun="%s"' % noun in html, noun


# ---------------------------------------------------------------------------
# Contract F62 — a bug report from the page is capture, redact, triage, then
# file. The notes are untrusted text; the repository they become an issue in
# is public.
# ---------------------------------------------------------------------------


def test_f62_the_bug_button_and_its_modal_exist(client: TestClient) -> None:
    html = client.get("/").text

    assert 'id="bug-btn"' in html
    assert "onclick=\"openBugReport()\"" in html
    assert 'id="bug-overlay"' in html
    assert 'id="bug-notes"' in html
    assert 'id="bug-include-context"' in html
    assert 'id="bug-receipt"' in html
    assert "function sendBugReport()" in html


def test_f62_capture_is_bounded_and_redacted_at_the_source() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    cap = html.split("function recordBugLine(line) {", 1)[1].split("\n}", 1)[0]
    assert "BugCapture.console.length > BugCapture.max" in cap
    assert "BugCapture.console.shift()" in cap

    redact = html.split("function redactClient(text) {", 1)[1].split("\n}", 1)[0]
    for shape in ("eyJ", "bearer", "aa_session", "sk-", "gh[pousr]_"):
        assert shape in redact, shape


def test_f62_capture_never_records_a_request_body() -> None:
    """A request body can hold a password; the issue tracker is public."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    wrapper = html.split("window.fetch = function(input, init) {", 1)[1].split("\n    };", 1)[0]

    assert "method: method, url: url, status: resp.status" in wrapper
    assert "body" not in wrapper


def test_f62_a_screenshot_failure_never_fails_the_report() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    shot = html.split("async function captureScreenshot() {", 1)[1].split("\n}", 2)[0]

    assert "if (typeof html2canvas !== 'function') return null;" in shot
    assert "} catch (e) {\n    return null;" in shot


def test_f62_the_page_reports_the_commit_that_rendered_it(client: TestClient) -> None:
    """A report whose version is "unknown" sends the fixer to the wrong tree."""
    import json as _json
    import os

    previous = os.environ.get("AA_BUILD")
    os.environ["AA_BUILD"] = "abc1234"
    try:
        body = client.get("/").text
    finally:
        if previous is None:
            os.environ.pop("AA_BUILD", None)
        else:
            os.environ["AA_BUILD"] = previous

    assert 'var APP_BUILD = "abc1234";' in body
    assert "__AA_BUILD__" not in body


def test_f62_a_build_nobody_knew_is_reported_as_nothing_not_as_a_version(
    client: TestClient,
) -> None:
    """A build nobody recorded is absent, not a version called "unknown".

    This value rides into the issue's Where section as ``app version``. The API
    turns a missing version into "not captured"; a literal "unknown" injected
    here would defeat that and put a fabricated fact back into the report.
    """
    import os

    previous = os.environ.get("AA_BUILD")
    os.environ.pop("AA_BUILD", None)
    try:
        body = client.get("/").text
    finally:
        if previous is None:
            os.environ.pop("AA_BUILD", None)
        else:
            os.environ["AA_BUILD"] = previous

    assert 'var APP_BUILD = "unknown";' not in body
    assert "__AA_BUILD__" not in body
    assert "var APP_BUILD = null;" in body


def test_f62_the_report_is_proxied_to_the_api_route(client: TestClient, monkeypatch) -> None:
    import server as chat_server

    seen: dict = {}

    class _Resp:
        status_code = 201
        content = b'{"status": "filed", "message": "Thank you"}'
        headers = {"content-type": "application/json"}

        def json(self):
            return {"status": "filed", "message": "Thank you"}

    class _Client:
        async def post(self, url, headers=None, json=None):
            seen["url"] = url
            seen["json"] = json
            return _Resp()

    monkeypatch.setattr(chat_server, "_get_upstream_client", lambda: _Client())

    resp = client.post("/api/bug-reports", json={"notes": "A genuine bug report"})

    assert resp.status_code == 201
    assert seen["url"].endswith("/api/v1/bug-reports")
    assert seen["json"]["notes"] == "A genuine bug report"


def test_f62_the_screenshot_renderer_is_served_locally_not_from_a_cdn(client: TestClient) -> None:
    body = client.get("/").text
    assert '<script src="/vendor/html2canvas.min.js" defer></script>' in body

    vendor = client.get("/vendor/html2canvas.min.js")
    assert vendor.status_code == 200
    assert "javascript" in vendor.headers["content-type"]


def test_f62_the_screenshot_shows_the_view_not_the_dialog() -> None:
    """The reporter is looking at the dialog; they are reporting the view under it."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    shot = html.split("async function captureScreenshot() {", 1)[1].split("\n}", 2)[0]

    assert "overlay.style.visibility = 'hidden';" in shot
    assert "} finally {" in shot
    assert "overlay.style.visibility = '';" in shot
    # The dialog is hidden BEFORE the canvas is taken, and restored after.
    assert shot.index("visibility = 'hidden'") < shot.index("html2canvas(document.body")


def test_f62_a_failed_xhr_is_captured_like_a_failed_fetch() -> None:
    """A second transport must not be a blind spot: XMLHttpRequest has its own
    wrapper, opened at the same place as fetch, and it records on loadend —
    both an HTTP failure and a network error (status 0)."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    xhr = html.split("(function installXhrCapture() {", 1)[1].split("\n})();", 1)[0]

    assert "XHR.prototype.open" in xhr
    assert "XHR.prototype.send" in xhr
    assert "this.__bugMethod" in xhr and "this.__bugUrl" in xhr
    assert "addEventListener('loadend'" in xhr
    assert "status >= 400" in xhr
    assert "status === 0" in xhr
    assert "recordBugRequest(" in xhr
    # The request body is never read; only the response text of a failure is.
    assert "responseText" in xhr
    assert "requestBody" not in xhr and "init.body" not in xhr


def test_f62_a_failed_request_keeps_a_bounded_redacted_detail() -> None:
    """Status alone says that it failed, not why. The error text is kept —
    redacted, whitespace-collapsed and capped — and only for a failure."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    detail = html.split("function attachBugDetail(item, text) {", 1)[1].split("\n}", 1)[0]
    assert "redactClient(" in detail
    assert ".replace(/\\s+/g, ' ')" in detail
    assert ".slice(0, 200)" in detail
    assert "item.detail = detail" in detail
    assert "persistBugCapture();" in detail

    reader = html.split("function recordBugResponseDetail(item, resp) {", 1)[1].split(
        "\n}", 1
    )[0]
    assert "/json|text/i.test(type)" in reader  # never reads a PDF or image
    assert "length > 100000" in reader
    assert "resp.clone().text()" in reader  # the caller's body stays unread

    wrapper = html.split("window.fetch = function(input, init) {", 1)[1].split("\n    };", 1)[0]
    failure = wrapper.split("if (!resp.ok) {", 1)[1].split("}\n        return resp;", 1)[0]
    assert "recordBugRequest(item)" in failure
    assert "recordBugResponseDetail(item, resp)" in failure


def test_f62_capture_survives_a_reload_until_the_report_is_filed() -> None:
    """A reporter who reloads the broken view must not lose the evidence:
    the buffer is per tab, hydrated before any handler is installed, and
    cleared only when the report is actually filed."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert "var BUG_CAPTURE_KEY = 'aa.bugcapture.v1';" in html
    persist = html.split("function persistBugCapture() {", 1)[1].split("\n}", 1)[0]
    assert "sessionStorage.setItem(BUG_CAPTURE_KEY" in persist
    hydrate = html.split("function hydrateBugCapture() {", 1)[1].split("\n}", 1)[0]
    assert "sessionStorage.getItem(BUG_CAPTURE_KEY)" in hydrate
    assert "slice(-BugCapture.max)" in hydrate
    assert "slice(-20)" in hydrate

    install = html.split("(function installBugCapture() {", 1)[1].split("\n", 2)
    assert install[1].strip() == "hydrateBugCapture();"

    line = html.split("function recordBugLine(line) {", 1)[1].split("\n}", 1)[0]
    req = html.split("function recordBugRequest(item) {", 1)[1].split("\n}", 1)[0]
    assert "persistBugCapture();" in line
    assert "persistBugCapture();" in req

    clear = html.split("function clearBugCapture() {", 1)[1].split("\n}", 1)[0]
    assert "BugCapture.console.length = 0" in clear
    assert "BugCapture.requests.length = 0" in clear
    assert "sessionStorage.removeItem(BUG_CAPTURE_KEY)" in clear

    filed = html.split("if (data.status === 'filed') {", 1)[1].split("}\n  } catch", 1)[0]
    assert "clearBugCapture();" in filed


def test_issue15_the_company_tab_never_stamps_a_us_company_as_uk() -> None:
    """Issue #15 — the Company tab showed a US company as a UK one.

    The reported company ("Trumpland") was created as US / llc / us-gaap /
    USD and still carried the schema's untouched "United Kingdom" postal
    country, which the Company tab prints inside the seller address. The
    API now defaults that country from the jurisdiction profile and
    migration 047 repairs the rows the old default wrote.

    The browser must not recreate it: the Company edit form used to fall
    back to the UK literal whenever the country field was blank, whatever
    the company's jurisdiction. A non-GB company falls back to its own
    profile's name (the table Add company already reads), never to a UK
    literal.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    save = html.split("window.saveCompanyEdit", 1)[1].split("\n};", 1)[0]
    # The universal UK literals are gone from the save path...
    assert "|| 'United Kingdom'" not in save
    assert "|| '04-06'" not in save
    # ...and the fallbacks are the entity's own jurisdiction profile (the
    # table Add company already reads) and its own stored fiscal year.
    assert "addCompanyProfile(" in save
    assert "countryProfile && countryProfile.name" in save
    fiscal_year = save.split("fiscal_year_start:", 1)[1].split(",", 1)[0]
    assert "e.fiscal_year_start" in fiscal_year
    assert "'04-06'" not in fiscal_year
    assert "country:" in save


def test_a_chunked_bug_report_is_capped_before_json_parsing(
    client: TestClient, admin_upstream, monkeypatch
) -> None:
    """Content-Length is optional; the streaming counter is the real cap."""
    monkeypatch.setattr(server, "_BUG_REPORT_MAX_BYTES", 512)

    def chunked_body():
        yield b'{"notes":"'
        for _ in range(8):
            yield b"a" * 100
        yield b'"}'

    resp = client.post(
        "/api/bug-reports",
        content=chunked_body(),
        headers={"Content-Type": "application/json"},
    )

    assert resp.status_code == 413
    assert resp.json()["type"] == "request_too_large"
    assert not [r for r in admin_upstream if r.url.path == "/api/v1/bug-reports"]


def test_saved_llm_config_wins_over_stale_runtime(
    tmp_path, monkeypatch
) -> None:
    """A restart must not lose the key the API saved in /data/llm_config.json."""
    import json

    saved = tmp_path / "llm_config.json"
    saved.write_text(
        json.dumps(
            {
                "api_url": "https://api.deepseek.com/v1/chat/completions",
                "model": "deepseek-flash",
                "api_key": "sk-saved-key-1234567890",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "LLM_CONFIG_PATH", str(saved))
    before = dict(server.LLM_CONFIG)
    try:
        server.LLM_CONFIG["api_key"] = ""
        effective = server._effective_llm_config()
        assert effective["api_key"] == "sk-saved-key-1234567890"
        assert effective["model"] == "deepseek-flash"
    finally:
        server.LLM_CONFIG.clear()
        server.LLM_CONFIG.update(before)


def test_unreadable_saved_llm_config_falls_back_to_runtime(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        server, "LLM_CONFIG_PATH", str(tmp_path / "missing.json")
    )
    before = dict(server.LLM_CONFIG)
    try:
        server.LLM_CONFIG["api_key"] = "sk-runtime"
        assert server._effective_llm_config()["api_key"] == "sk-runtime"
    finally:
        server.LLM_CONFIG.clear()
        server.LLM_CONFIG.update(before)
