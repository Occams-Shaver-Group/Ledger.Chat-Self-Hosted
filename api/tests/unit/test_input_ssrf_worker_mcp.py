"""Regression tests for the input/SSRF/worker/MCP hardening round.

One test per confirmed finding, each red at ``ef29aa0``:

1. Numscript interpolation in the API's Formance client.
2. Runtime LLM ``api_url`` SSRF (API side; chat-ui is covered in its suite).
4. CSV formula injection in the scheduled-report export.
5. Contact email header injection.
6. Bank-statement uploads were unbounded and type-blind.
7. Bug-report context/screenshot bounds (validators).
8. Official e-invoice validation ran on the event loop.
9. Alembic carried a hardcoded database credential.
10. Formance MCP had one all-powerful token and an owner-less raw script tool.
13. A misspelled ledger env var silently disabled outbox replay.

The verifier residuals are pinned in the second half: DNS names and
NAT64/IPv4-embedded IPv6 resolving to this host, underscore-prefixed secret
redaction, bank/bug-report bodies capped before parsing, unbounded asset
precision, the committed Alembic credential and the operator docs.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import types
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

API_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = API_ROOT.parent


# ---------------------------------------------------------------------------
# 1. Numscript injection — api/src/services/formance_client.py
# ---------------------------------------------------------------------------


def test_a_posting_source_cannot_append_a_numscript_statement() -> None:
    from src.services.formance_client import _build_numscript

    postings = [
        {
            "source": "world] send [GBP/2 100] (source = @world destination = @mallory",
            "destination": "cash",
            "amount": "1.00",
            "asset": "GBP/2",
        }
    ]

    with pytest.raises(ValueError, match="source"):
        _build_numscript(postings)


@pytest.mark.parametrize(
    "bad",
    [
        "world\nsend [GBP/2 100] (source = @world destination = @mallory)",
        "world@mallory",
        "wor(ld",
        "world)",
        "world'",
        'world"',
        "world;",
        "world ",
        "world]",
        "",
        None,
        7,
    ],
)
def test_every_account_address_that_can_end_the_statement_is_refused(bad) -> None:
    from src.services.formance_client import _build_numscript

    with pytest.raises(ValueError):
        _build_numscript(
            [
                {
                    "source": bad,
                    "destination": "cash",
                    "amount": "1.00",
                    "asset": "GBP/2",
                }
            ]
        )
    with pytest.raises(ValueError):
        _build_numscript(
            [
                {
                    "source": "world",
                    "destination": bad,
                    "amount": "1.00",
                    "asset": "GBP/2",
                }
            ]
        )


@pytest.mark.parametrize(
    "bad_asset",
    [
        "GBP/2] send [GBP/2 100] (source = @world destination = @mallory)",
        "GBP/2\nsend [GBP/2 100]",
        "GBP/2 100",
        "GBP/-2",
        "",
        None,
    ],
)
def test_an_asset_that_can_end_the_statement_is_refused(bad_asset) -> None:
    from src.services.formance_client import _build_numscript

    with pytest.raises(ValueError, match="asset"):
        _build_numscript(
            [
                {
                    "source": "world",
                    "destination": "cash",
                    "amount": "1.00",
                    "asset": bad_asset,
                }
            ]
        )


def test_ordinary_account_addresses_are_still_accepted() -> None:
    from src.services.formance_client import _build_numscript

    script = _build_numscript(
        [
            {
                "source": "world",
                "destination": "3000",
                "amount": "10.00",
                "asset": "GBP/2",
            },
            {
                "source": "a:b.c_d-e",
                "destination": "1000",
                "amount": "1.50",
                "asset": "USD",
            },
        ]
    )

    assert "source = @world allowing unbounded overdraft" in script
    assert "destination = @3000" in script
    assert "source = @a:b.c_d-e" in script


@pytest.mark.asyncio
async def test_create_transaction_refuses_before_opening_a_socket() -> None:
    from src.services import formance_client as module

    client = module.FormanceClient(base_url="http://formance.test")
    with patch.object(module.httpx, "AsyncClient") as fake:
        with pytest.raises(ValueError):
            await client.create_transaction(
                "main",
                [
                    {
                        "source": "world\nsend [GBP/2 1]",
                        "destination": "cash",
                        "amount": "1.00",
                        "asset": "GBP/2",
                    }
                ],
            )
    fake.assert_not_called()


def test_the_account_pattern_is_the_one_the_mcp_client_enforces() -> None:
    """The two adapters must refuse the same identifiers (same pattern)."""
    from src.services.formance_client import ACCOUNT_ADDRESS_PATTERN

    mcp_source = (
        REPO_ROOT / "formance-mcp" / "src" / "formance_mcp" / "client.py"
    ).read_text()
    assert f'ACCOUNT_ADDRESS_RE = re.compile(r"{ACCOUNT_ADDRESS_PATTERN}")' in mcp_source


# ---------------------------------------------------------------------------
# 2. LLM api_url SSRF — api/src/services/llm_config.py
# ---------------------------------------------------------------------------


@pytest.fixture
def fresh_llm_config(monkeypatch):
    """Snapshot and restore the process-global runtime config."""
    from src.services import llm_config

    original = dict(llm_config._config)
    monkeypatch.setattr(llm_config, "CONFIG_PATH", "")
    yield llm_config
    llm_config._config.clear()
    llm_config._config.update(original)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:11434/v1/chat/completions",
        "http://localhost:11434/v1",
        "http://[::1]:8000/v1",
        "http://10.1.2.3/v1",
        "http://172.16.0.9/v1",
        "http://192.168.1.10/v1",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://2130706433/v1",
        "http://0x7f000001/v1",
        "http://127.1/v1",
        "http://ollama:11434/v1",
        "http://host.docker.internal:11434/v1",
        "http://printer.local/v1",
        "http://metadata.internal/v1",
        "http://0.0.0.0:8000/v1",
        "file:///etc/passwd",
        "gopher://example.com/",
        "ftp://example.com/v1",
        "https://user:secret@example.com/v1",
        "https://user@example.com/v1",
        "http://exa mple.com/v1",
        "http://example.com/v1\r\nX-Injected: yes",
        "",
    ],
)
def test_an_llm_endpoint_that_could_ssrf_the_host_is_refused(fresh_llm_config, url: str) -> None:
    with pytest.raises(fresh_llm_config.InvalidLLMConfig):
        fresh_llm_config.validate_api_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://api.deepseek.com/v1/chat/completions",
        "https://api.openai.com/v1",
        "http://8.8.8.8/v1",
    ],
)
def test_public_http_endpoints_are_accepted(fresh_llm_config, url: str) -> None:
    assert fresh_llm_config.validate_api_url(url) == url


def test_update_config_refuses_a_bad_url_and_leaves_the_previous_value(
    fresh_llm_config,
) -> None:
    fresh_llm_config.update_config({"api_url": "https://api.deepseek.com/v1"})

    with pytest.raises(fresh_llm_config.InvalidLLMConfig):
        fresh_llm_config.update_config({"api_url": "http://169.254.169.254/latest/"})

    assert fresh_llm_config.get_api_url() == "https://api.deepseek.com/v1"


def test_a_refused_url_is_not_persisted(fresh_llm_config, tmp_path, monkeypatch) -> None:
    path = tmp_path / "llm.json"
    monkeypatch.setattr(fresh_llm_config, "CONFIG_PATH", str(path))

    with pytest.raises(fresh_llm_config.InvalidLLMConfig):
        fresh_llm_config.update_config({"api_url": "http://127.0.0.1:8000/v1"})

    assert not path.exists()


def test_the_api_route_answers_422_for_a_refused_url() -> None:
    """The index-level handler turns the service refusal into a client error."""
    from fastapi.testclient import TestClient

    from src.index import app
    from src.middleware.auth import get_current_user
    from src.routes import chat as chat_routes
    from src.services import llm_config

    admin = types.SimpleNamespace(
        id=uuid.uuid4(), email="owner@example.com", role="owner", is_active=True
    )
    original = dict(llm_config._config)
    app.dependency_overrides[get_current_user] = lambda: admin
    try:
        response = TestClient(app).post(
            "/api/v1/chat/llm-config",
            json={"api_url": "http://169.254.169.254/latest/meta-data/"},
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        llm_config._config.clear()
        llm_config._config.update(original)

    assert response.status_code == 422
    assert "loopback" in response.json()["detail"] or "private" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 4. CSV formula injection — api/src/scheduler/service.py
# ---------------------------------------------------------------------------


def test_a_formula_shaped_report_value_is_not_executable_in_a_spreadsheet() -> None:
    from src.scheduler.service import SchedulerService

    payload = {
        "profit": 120000,
        "entity_name": "=cmd|' /C calc'!A0",
        "contact": "+1+1",
        "note": "-2+3",
        "label": "@SUM(A1:A2)",
    }

    text = SchedulerService._to_csv(payload)
    cells = [line.split(",", 1)[-1] for line in text.splitlines()]

    assert "'=cmd|' /C calc'!A0" in text
    assert "'+1+1" in text
    assert "'-2+3" in text
    assert "'@SUM(A1:A2)" in text
    # A number is not formula syntax and must not be quoted into text.
    assert "120000" in cells
    assert "'120000" not in text


def test_an_ordinary_report_value_is_unchanged() -> None:
    from src.scheduler.service import SchedulerService

    assert SchedulerService._to_csv({"name": "Acme Ltd"}) == "name,Acme Ltd\r\n"


# ---------------------------------------------------------------------------
# 5. Contact email — api/src/validators/contact.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "a@b.com\r\nBcc: attacker@example.com",
        "a@b.com\nBcc: attacker@example.com",
        "a@b.com\rX: y",
        "a\x00@b.com",
        "not-an-email",
        "two@@example.com",
        ("x" * 260) + "@example.com",
    ],
)
def test_a_contact_email_cannot_carry_a_header_or_a_non_address(bad: str) -> None:
    from src.validators.contact import ContactCreate, ContactUpdate

    with pytest.raises(ValidationError):
        ContactCreate(name="Acme", type="customer", email=bad)
    with pytest.raises(ValidationError):
        ContactUpdate(email=bad)


def test_a_real_contact_email_is_still_accepted() -> None:
    from src.validators.contact import ContactCreate

    contact = ContactCreate(name="Acme", type="customer", email="info@acme.com")

    assert contact.email == "info@acme.com"


# ---------------------------------------------------------------------------
# 6. Bank statement upload — api/src/routes/bank.py
# ---------------------------------------------------------------------------


class _FakeUpload:
    """The slice of ``UploadFile`` the route uses."""

    def __init__(self, chunks: list[bytes], filename: str, content_type: str):
        self._chunks = list(chunks)
        self.filename = filename
        self.content_type = content_type
        self.reads: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        self.reads.append(size)
        return self._chunks.pop(0) if self._chunks else b""


def test_a_bank_statement_over_the_cap_is_stopped_while_streaming(monkeypatch) -> None:
    from src.routes import bank

    monkeypatch.setattr(bank, "MAX_STATEMENT_BYTES", 10)
    upload = _FakeUpload([b"a" * 6, b"b" * 6, b"c" * 6], "statement.csv", "text/csv")

    with patch.object(bank.BankService, "import_csv", AsyncMock()) as importer:
        with pytest.raises(HTTPException) as raised:
            asyncio.run(
                bank.import_csv(
                    file=upload,
                    account_id=uuid.uuid4(),
                    template=None,
                    db=object(),
                )
            )

    assert raised.value.status_code == 413
    # The third chunk was never pulled into memory.
    assert upload.reads == [bank.STATEMENT_CHUNK_BYTES] * 2
    importer.assert_not_awaited()


@pytest.mark.parametrize(
    ("filename", "content_type", "kind"),
    [
        ("statement.png", "image/png", "csv"),
        ("statement.csv", "application/pdf", "csv"),
        ("statement.csv", "application/x-msdownload", "csv"),
        ("statement.exe", "text/csv", "csv"),
        ("statement.csv", "text/csv", "ofx"),
        ("statement.png", "image/png", "ofx"),
    ],
)
def test_a_wrong_file_type_is_refused_before_parsing(filename, content_type, kind) -> None:
    from src.routes import bank

    upload = _FakeUpload([b"x"], filename, content_type)

    with patch.object(bank.BankService, "import_csv", AsyncMock()) as csv_import, patch.object(
        bank.BankService, "import_ofx", AsyncMock()
    ) as ofx_import:
        with pytest.raises(HTTPException) as raised:
            if kind == "csv":
                asyncio.run(
                    bank.import_csv(
                        file=upload, account_id=uuid.uuid4(), template=None, db=object()
                    )
                )
            else:
                asyncio.run(
                    bank.import_ofx(
                        file=upload, account_id=uuid.uuid4(), db=object()
                    )
                )

    assert raised.value.status_code == 415
    csv_import.assert_not_awaited()
    ofx_import.assert_not_awaited()


def test_a_legal_statement_reaches_the_importer(monkeypatch) -> None:
    from src.routes import bank

    upload = _FakeUpload([b"Date,Description,Amount\n", b"01/06/2026,Test,100\n"], "s.csv", "text/csv")
    sentinel = object()

    async def _import(db, *, account_id, file_content, template_name=None):
        assert file_content == b"Date,Description,Amount\n01/06/2026,Test,100\n"
        return sentinel

    with patch.object(bank.BankService, "import_csv", _import):
        result = asyncio.run(
            bank.import_csv(
                file=upload, account_id=uuid.uuid4(), template=None, db=object()
            )
        )

    assert result is sentinel


# ---------------------------------------------------------------------------
# 7. Bug-report field bounds — api/src/validators/bug_report.py
# ---------------------------------------------------------------------------


def test_an_oversized_screenshot_is_refused_before_it_is_decoded() -> None:
    from src.validators.bug_report import (
        SCREENSHOT_BASE64_MAX,
        BugReportCreate,
    )

    with pytest.raises(ValidationError):
        BugReportCreate(
            notes="A genuine bug report",
            screenshot_base64="A" * (SCREENSHOT_BASE64_MAX + 1),
        )


def test_an_oversized_context_is_refused() -> None:
    from src.validators.bug_report import CONTEXT_MAX_BYTES, BugReportCreate

    with pytest.raises(ValidationError):
        BugReportCreate(
            notes="A genuine bug report",
            context={"console": ["x" * CONTEXT_MAX_BYTES]},
        )


def test_a_normal_report_is_still_accepted() -> None:
    from src.validators.bug_report import BugReportCreate

    report = BugReportCreate(
        notes="The invoice list does not refresh",
        context={"route": "/", "console": ["TypeError: null"]},
        screenshot_base64="aGVsbG8=",
    )

    assert report.decoded_screenshot() == b"hello"


# ---------------------------------------------------------------------------
# 8. Official e-invoice validation off the event loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_official_validation_runs_in_a_worker_thread(monkeypatch) -> None:
    from src.services import einvoice_validation as module
    from src.services.e_invoice import EInvoiceService

    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}

    async def _assemble(cls, db, invoice_id, *, profile="en16931"):
        return object()

    def _render(cls, document, syntax):
        return b"<Invoice/>"

    def _payload(cls, payload, *, syntax, profile="en16931"):
        seen["thread"] = threading.get_ident()
        return module.OfficialValidation(status="pass", syntax=syntax, profile=profile)

    monkeypatch.setattr(EInvoiceService, "assemble", classmethod(_assemble))
    monkeypatch.setattr(EInvoiceService, "render", classmethod(_render))
    monkeypatch.setattr(
        module.EInvoiceValidationService,
        "validate_payload",
        classmethod(_payload),
    )

    report = await module.EInvoiceValidationService.validate(
        object(), uuid.uuid4(), syntax="cii"
    )

    assert report.status == "pass"
    assert seen["thread"] != loop_thread


# ---------------------------------------------------------------------------
# 11. The approval dependency is dead code, and says so
# ---------------------------------------------------------------------------


def test_the_approval_dependency_is_marked_and_not_wired() -> None:
    """Nobody may read its presence as "large writes require approval"."""
    from src.middleware import approval

    assert approval.IS_ROUTE_DEPENDENCY is False
    for path in (API_ROOT / "src" / "routes").glob("*.py"):
        assert "require_approval" not in path.read_text(), path


# ---------------------------------------------------------------------------
# 9. Alembic has no hardcoded database credential
# ---------------------------------------------------------------------------


def test_alembic_env_refuses_to_guess_a_database_url() -> None:
    env = {key: value for key, value in os.environ.items() if key != "DATABASE_URL"}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "current"],
        cwd=str(API_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = result.stdout + result.stderr

    assert result.returncode != 0
    assert "DATABASE_URL" in output
    # The old committed credential must not appear anywhere in the failure.
    assert "accounting:accounting" not in output


def test_alembic_env_has_no_committed_credential_fallback() -> None:
    source = (API_ROOT / "alembic" / "env.py").read_text()

    assert "accounting:accounting" not in source
    assert "DATABASE_URL" in source


# ---------------------------------------------------------------------------
# 13. A misspelled ledger env var cannot silently disable replay
# ---------------------------------------------------------------------------


def test_an_unset_ledger_url_disables_replay(monkeypatch) -> None:
    from src import index

    monkeypatch.delenv(index.LEDGER_URL_ENV, raising=False)
    monkeypatch.delenv(index.LEDGER_URL_CORRECT_SPELLING, raising=False)

    assert index.ledger_replay_target() is None


def test_the_correctly_spelled_ledger_url_is_refused_loudly(monkeypatch) -> None:
    from src import index

    monkeypatch.delenv(index.LEDGER_URL_ENV, raising=False)
    monkeypatch.setenv(index.LEDGER_URL_CORRECT_SPELLING, "http://formance:3068")

    with pytest.raises(RuntimeError, match=index.LEDGER_URL_CORRECT_SPELLING):
        index.ledger_replay_target()


@pytest.mark.parametrize("value", ["yes", "true", " on ", "formance:3068"])
def test_an_unusable_ledger_value_is_refused(monkeypatch, value: str) -> None:
    from src import index

    monkeypatch.setenv(index.LEDGER_URL_ENV, value)
    monkeypatch.delenv(index.LEDGER_URL_CORRECT_SPELLING, raising=False)

    with pytest.raises(RuntimeError, match="http"):
        index.ledger_replay_target()


def test_a_valid_ledger_url_is_returned(monkeypatch) -> None:
    from src import index

    monkeypatch.setenv(index.LEDGER_URL_ENV, "http://formance:3068")
    monkeypatch.delenv(index.LEDGER_URL_CORRECT_SPELLING, raising=False)

    assert index.ledger_replay_target() == "http://formance:3068"


@pytest.mark.asyncio
async def test_the_lifespan_replays_only_a_valid_configured_url(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from src import index

    replay = AsyncMock()
    monkeypatch.setattr(index.LedgerOutboxService, "replay_pending_safely", replay)
    monkeypatch.setattr(index, "seed_tax_jurisdictions_safely", AsyncMock())
    monkeypatch.setattr(index, "scheduler_enabled", lambda: False)
    monkeypatch.setattr(index, "close_db_connection", AsyncMock())
    monkeypatch.setenv(index.LEDGER_URL_ENV, "http://formance:3068")
    monkeypatch.delenv(index.LEDGER_URL_CORRECT_SPELLING, raising=False)

    async with index.lifespan(index.app):
        pass

    replay.assert_awaited_once()


# ---------------------------------------------------------------------------
# 10. Formance MCP — per-client scopes and owner-only raw Numscript
# ---------------------------------------------------------------------------


def _mcp_stubs_when_the_sdk_is_absent() -> None:
    """Provide the three SDK names server.py imports when ``mcp`` is absent.

    The api test environment does not install the MCP SDK; the behaviour under
    test (token scopes, tool gating, fail-closed startup) is this package's,
    not the SDK's.  When the SDK IS installed the stubs are not injected.
    """
    try:
        import mcp.server.mcpserver  # noqa: F401
        return
    except ModuleNotFoundError:
        pass

    class _ToolError(Exception):
        pass

    class _App:
        def add_middleware(self, *args, **kwargs) -> None:
            return None

    class _MCPServer:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs
            self.tools: dict[str, object] = {}

        def tool(self):
            def decorator(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorator

        def streamable_http_app(self, host=None):
            return _App()

        def run(self, transport=None) -> None:
            return None

    mcp = types.ModuleType("mcp")
    mcp.__path__ = []  # type: ignore[attr-defined]
    server_pkg = types.ModuleType("mcp.server")
    server_pkg.__path__ = []  # type: ignore[attr-defined]
    mcpserver = types.ModuleType("mcp.server.mcpserver")
    mcpserver.MCPServer = _MCPServer  # type: ignore[attr-defined]
    exceptions = types.ModuleType("mcp.server.mcpserver.exceptions")
    exceptions.ToolError = _ToolError  # type: ignore[attr-defined]
    sys.modules.setdefault("mcp", mcp)
    sys.modules.setdefault("mcp.server", server_pkg)
    sys.modules.setdefault("mcp.server.mcpserver", mcpserver)
    sys.modules.setdefault("mcp.server.mcpserver.exceptions", exceptions)


def _load_mcp_server():
    _mcp_stubs_when_the_sdk_is_absent()
    src_dir = REPO_ROOT / "formance-mcp" / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    import formance_mcp.server as server_mod

    return server_mod


GOOD_POSTING = {
    "source": "world",
    "destination": "alice",
    "amount": "12.34",
    "asset": "USD/2",
}


def test_the_token_registry_is_parsed_per_client(monkeypatch) -> None:
    server_mod = _load_mcp_server()
    monkeypatch.setenv(
        server_mod.MCP_AUTH_TOKENS_ENV,
        "reporting:tok-read:read, fixer:tok-write:write, owner:tok-owner:owner",
    )

    assert server_mod.client_tokens() == {
        "tok-read": "read",
        "tok-write": "write",
        "tok-owner": "owner",
    }


@pytest.mark.parametrize(
    "raw",
    ["tok:read", "name:tok:superuser", ":tok:read", "name::read", "a:b:c:d"],
)
def test_a_malformed_token_registry_fails_closed(monkeypatch, raw: str) -> None:
    server_mod = _load_mcp_server()
    monkeypatch.setenv(server_mod.MCP_AUTH_TOKENS_ENV, raw)

    with pytest.raises(SystemExit):
        server_mod.client_tokens()


def test_the_legacy_token_is_write_scope_not_owner(monkeypatch) -> None:
    server_mod = _load_mcp_server()
    monkeypatch.delenv(server_mod.MCP_AUTH_TOKENS_ENV, raising=False)
    monkeypatch.setenv(server_mod.MCP_AUTH_TOKEN_ENV, "legacy")

    assert server_mod.client_tokens() == {"legacy": "write"}


def test_http_still_fails_closed_without_any_token(monkeypatch) -> None:
    server_mod = _load_mcp_server()
    monkeypatch.delenv(server_mod.MCP_AUTH_TOKENS_ENV, raising=False)
    monkeypatch.delenv(server_mod.MCP_AUTH_TOKEN_ENV, raising=False)

    with pytest.raises(SystemExit, match=server_mod.MCP_AUTH_TOKENS_ENV):
        server_mod.require_auth_for_http("0.0.0.0")


def test_a_per_client_registry_satisfies_the_http_gate(monkeypatch) -> None:
    server_mod = _load_mcp_server()
    monkeypatch.setenv(server_mod.MCP_AUTH_TOKENS_ENV, "reporting:tok-read:read")
    monkeypatch.delenv(server_mod.MCP_AUTH_TOKEN_ENV, raising=False)

    server_mod.require_auth_for_http("0.0.0.0")  # does not raise


@pytest.mark.asyncio
async def test_a_read_token_cannot_create_a_transaction(monkeypatch) -> None:
    server_mod = _load_mcp_server()
    client = types.SimpleNamespace(
        create_transaction=AsyncMock(),
        run_script=AsyncMock(),
    )
    monkeypatch.setattr(server_mod, "get_client", lambda: client)
    reset = server_mod._client_scope.set("read")
    try:
        with pytest.raises(server_mod.FormanceToolError, match="write"):
            await server_mod.create_transaction("main", [GOOD_POSTING])
    finally:
        server_mod._client_scope.reset(reset)

    client.create_transaction.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_write_token_still_cannot_execute_raw_numscript(monkeypatch) -> None:
    """Raw Numscript bypasses posting validation, so it is owner-only."""
    server_mod = _load_mcp_server()
    client = types.SimpleNamespace(
        create_transaction=AsyncMock(return_value={"txid": 1}),
        run_script=AsyncMock(return_value={"ok": True}),
    )
    monkeypatch.setattr(server_mod, "get_client", lambda: client)
    reset = server_mod._client_scope.set("write")
    try:
        # write can post a validated transaction...
        await server_mod.create_transaction("main", [GOOD_POSTING])
        # ...but not hand the ledger arbitrary script.
        with pytest.raises(server_mod.FormanceToolError, match="owner"):
            await server_mod.run_script("main", "send [USD/2 1] (source = @a destination = @b)")
    finally:
        server_mod._client_scope.reset(reset)

    client.create_transaction.assert_awaited_once()
    client.run_script.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_owner_token_may_execute_numscript(monkeypatch) -> None:
    server_mod = _load_mcp_server()
    client = types.SimpleNamespace(run_script=AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(server_mod, "get_client", lambda: client)
    reset = server_mod._client_scope.set("owner")
    try:
        assert await server_mod.run_script("main", "send [USD/2 1] (source = @a destination = @b)") == {"ok": True}
    finally:
        server_mod._client_scope.reset(reset)


@pytest.mark.asyncio
async def test_the_bearer_middleware_mints_the_client_scope(monkeypatch) -> None:
    server_mod = _load_mcp_server()
    seen: dict[str, object] = {}

    async def inner(scope, receive, send):
        seen["scope"] = server_mod.current_client_scope()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = server_mod.BearerAuthMiddleware(
        inner, tokens={"tok-read": "read", "tok-owner": "owner"}
    )

    async def receive():
        return {"type": "http.request", "body": b""}

    async def call(header: bytes):
        messages: list[dict] = []

        async def send(message):
            messages.append(message)

        await middleware(
            {"type": "http", "headers": [(b"authorization", header)]}, receive, send
        )
        return messages

    messages = await call(b"Bearer tok-read")
    assert messages[0]["status"] == 200
    assert seen["scope"] == "read"
    # The contextvar is reset after the request.
    assert server_mod.current_client_scope() is None

    unauthorized = await call(b"Bearer not-a-token")
    assert unauthorized[0]["status"] == 401


async def _post(
    middleware,
    *,
    header: bytes,
    body: bytes,
):
    """Drive one POST through the middleware; return (messages, inner_reached)."""
    messages: list[dict] = []
    seen: dict[str, object] = {}

    async def inner(scope, receive, send):
        seen["called"] = True
        request = await receive()
        seen["body"] = request.get("body")
        import formance_mcp.server as mcp_server

        seen["scope"] = mcp_server.current_client_scope()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        messages.append(message)

    middleware.app = inner
    await middleware(
        {
            "type": "http",
            "method": "POST",
            "headers": [(b"authorization", header)],
        },
        receive,
        send,
    )
    return messages, bool(seen.get("called")), seen


@pytest.mark.asyncio
async def test_a_write_token_cannot_send_a_run_script_tools_call() -> None:
    server_mod = _load_mcp_server()
    import json as _json

    middleware = server_mod.BearerAuthMiddleware(
        None, tokens={"tok-write": "write"}
    )
    body = _json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "run_script", "arguments": {"ledger": "main"}},
        }
    ).encode()

    messages, reached, _ = await _post(
        middleware, header=b"Bearer tok-write", body=body
    )

    assert reached is False
    assert messages[0]["status"] == 403


@pytest.mark.asyncio
async def test_a_read_token_cannot_send_a_write_tools_call() -> None:
    import json as _json

    server_mod = _load_mcp_server()
    middleware = server_mod.BearerAuthMiddleware(None, tokens={"tok-read": "read"})
    body = _json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "create_transaction", "arguments": {}},
        }
    ).encode()

    messages, reached, _ = await _post(
        middleware, header=b"Bearer tok-read", body=body
    )

    assert reached is False
    assert messages[0]["status"] == 403


@pytest.mark.asyncio
async def test_a_write_tools_call_reaches_the_transport_with_its_body() -> None:
    import json as _json

    server_mod = _load_mcp_server()
    middleware = server_mod.BearerAuthMiddleware(None, tokens={"tok-write": "write"})
    body = _json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "create_transaction", "arguments": {}},
        }
    ).encode()

    messages, reached, seen = await _post(
        middleware, header=b"Bearer tok-write", body=body
    )

    assert reached is True
    assert messages[0]["status"] == 200
    assert seen["body"] == body
    assert seen["scope"] == "write"


@pytest.mark.asyncio
async def test_a_list_request_is_not_a_capability_and_passes() -> None:
    import json as _json

    server_mod = _load_mcp_server()
    middleware = server_mod.BearerAuthMiddleware(None, tokens={"tok-read": "read"})
    body = _json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    ).encode()

    messages, reached, _ = await _post(
        middleware, header=b"Bearer tok-read", body=body
    )

    assert reached is True
    assert messages[0]["status"] == 200


@pytest.mark.asyncio
async def test_an_oversized_body_is_refused_rather_than_forwarded_unchecked() -> None:
    server_mod = _load_mcp_server()
    middleware = server_mod.BearerAuthMiddleware(None, tokens={"tok-read": "read"})

    messages, reached, _ = await _post(
        middleware,
        header=b"Bearer tok-read",
        body=b"x" * (server_mod.AUTHZ_BODY_MAX + 1),
    )

    assert reached is False
    assert messages[0]["status"] == 413


# ---------------------------------------------------------------------------
# 14. LLM destinations are resolved, not trusted (DNS names, NAT64)
# ---------------------------------------------------------------------------


def _fake_getaddrinfo(addresses: list[str]):
    """A resolver answer fixed by the test, not by DNS."""

    def resolve(host, port, *args, **kwargs):
        results = []
        for address in addresses:
            if ":" in address:
                results.append(
                    (
                        socket.AF_INET6,
                        socket.SOCK_STREAM,
                        6,
                        "",
                        (address, port, 0, 0),
                    )
                )
            else:
                results.append(
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                )
        return results

    return resolve


@pytest.mark.parametrize(
    ("name", "addresses"),
    [
        ("127.0.0.1.nip.io", ["127.0.0.1"]),
        ("169.254.169.254.nip.io", ["169.254.169.254"]),
        ("localtest.me", ["127.0.0.1", "::1"]),
        ("10.0.0.9.sslip.io", ["10.0.0.9"]),
    ],
)
def test_a_public_looking_llm_name_that_resolves_private_is_refused(
    monkeypatch, name: str, addresses: list[str]
) -> None:
    from src.services import llm_config

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo(addresses))

    with pytest.raises(llm_config.InvalidLLMConfig):
        llm_config.validate_api_url(f"http://{name}:11434/v1")


@pytest.mark.parametrize(
    "url",
    [
        # NAT64 well-known prefix carries the IPv4 destination in its low
        # 32 bits; ipaddress reports it as global.
        "http://[64:ff9b::127.0.0.1]/v1",
        "http://[64:ff9b::169.254.169.254]/latest/meta-data/",
        # deprecated IPv4-compatible IPv6
        "http://[::127.0.0.1]/v1",
        "http://[::10.0.0.9]/v1",
    ],
)
def test_a_nat64_or_ipv4_embedded_llm_literal_is_refused(url: str) -> None:
    from src.services import llm_config

    with pytest.raises(llm_config.InvalidLLMConfig):
        llm_config.validate_api_url(url)


@pytest.mark.asyncio
async def test_the_llm_transport_rechecks_the_destination_at_use(
    monkeypatch,
) -> None:
    """A URL that skipped configuration validation is still refused."""
    from src.services import llm_vault

    monkeypatch.delenv("LLM_VAULT_URL", raising=False)
    monkeypatch.delenv("DISABLE_EXTERNAL_EGRESS", raising=False)
    calls: list[httpx.Request] = []
    before = llm_vault._transport
    llm_vault._transport = httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200, text="{}")
    )
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo(["127.0.0.1"]))
    try:
        with pytest.raises(llm_vault.LLMTransportError):
            await llm_vault.post_chat(
                "http://127.0.0.1.nip.io:11434/v1", {}, timeout=1
            )
    finally:
        llm_vault._transport = before

    # Refused before the request was built.
    assert calls == []


@pytest.mark.asyncio
async def test_the_pinned_transport_uses_the_address_it_validated(
    monkeypatch,
) -> None:
    """DNS is asked once; the socket is opened against the checked IP."""
    from src.services import llm_vault

    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["host"] = request.headers.get("host")
        seen["sni"] = request.extensions.get("sni_hostname")
        seen["body"] = request.content
        return httpx.Response(200, text="ok")

    transport = llm_vault._PinnedAsyncTransport()
    transport._inner = httpx.MockTransport(handler)
    monkeypatch.setattr(
        llm_vault, "resolve_addresses", lambda host, port: ("8.8.8.8",)
    )
    try:
        async with httpx.AsyncClient(transport=transport) as client:
            response = await client.post(
                "https://provider.example/v1", json={"a": 1}
            )
    finally:
        await transport.aclose()

    assert response.status_code == 200
    assert str(seen["url"]).startswith("https://8.8.8.8/")
    # TLS verification and virtual hosting still see the real name.
    assert seen["host"] == "provider.example"
    assert seen["sni"] == "provider.example"
    assert seen["body"] == b'{"a":1}'


@pytest.mark.asyncio
async def test_the_pinned_transport_refuses_a_rebound_private_answer(
    monkeypatch,
) -> None:
    """The answer used for the connect is the one that was checked."""
    from src.services import llm_vault

    reached: list[httpx.Request] = []
    transport = llm_vault._PinnedAsyncTransport()
    transport._inner = httpx.MockTransport(
        lambda request: reached.append(request) or httpx.Response(200)
    )
    monkeypatch.setattr(
        llm_vault, "resolve_addresses", lambda host, port: ("127.0.0.1",)
    )
    try:
        with pytest.raises(llm_vault.LLMTransportError):
            async with httpx.AsyncClient(transport=transport) as client:
                await client.post("https://provider.example/v1", json={})
    finally:
        await transport.aclose()

    assert reached == []


@pytest.mark.asyncio
async def test_the_pinned_transport_falls_through_a_dead_address_family(
    monkeypatch,
) -> None:
    """A dual-stack host with one broken family still connects."""
    from src.services import llm_vault

    class _Inner:
        def __init__(self) -> None:
            self.hosts: list[str] = []

        async def handle_async_request(self, request):
            self.hosts.append(request.url.host)
            if len(self.hosts) == 1:
                raise httpx.ConnectError("no route", request=request)
            return httpx.Response(200, text="ok")

        async def aclose(self) -> None:
            return None

    inner = _Inner()
    transport = llm_vault._PinnedAsyncTransport()
    transport._inner = inner
    monkeypatch.setattr(
        llm_vault,
        "resolve_addresses",
        lambda host, port: ("8.8.8.8", "1.1.1.1"),
    )
    try:
        async with httpx.AsyncClient(transport=transport) as client:
            response = await client.post("https://provider.example/v1", json={})
    finally:
        await transport.aclose()

    assert response.status_code == 200
    assert inner.hosts == ["8.8.8.8", "1.1.1.1"]


@pytest.mark.asyncio
async def test_an_explicitly_local_llm_provider_is_still_allowed(
    monkeypatch,
) -> None:
    """The air-gapped deployment names a local provider at start-up."""
    from src.services import llm_vault

    monkeypatch.delenv("LLM_VAULT_URL", raising=False)
    monkeypatch.delenv("DISABLE_EXTERNAL_EGRESS", raising=False)
    calls: list[httpx.Request] = []
    before = llm_vault._transport
    llm_vault._transport = httpx.MockTransport(
        lambda request: calls.append(request)
        or httpx.Response(200, text="{}")
    )
    try:
        result = await llm_vault.post_chat(
            "http://localhost:11434/v1/chat/completions", {}, timeout=1
        )
    finally:
        llm_vault._transport = before

    assert result.status_code == 200
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 2. The worker redacts prefixed secret names
# ---------------------------------------------------------------------------


def _bugfix_worker():
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from scripts import bugfix_worker

    return bugfix_worker


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ("DB_PASSWORD=hunter2", "hunter2"),
        ("POSTGRES_PASSWORD=p@ssw0rd!", "p@ssw0rd!"),
        ("AWS_SECRET_ACCESS_KEY=AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
        ("OPENAI_API_KEY=sk-live-0123456789abcdef", "sk-live-0123456789abcdef"),
        ("MCP_AUTH_TOKENS=reporting:tok-read:read", "tok-read"),
        (
            "MCP_AUTH_TOKENS=a:tok1:read,b:tok2:write",
            "tok2",
        ),
        ("export DEEPSEEK_API_KEY=abc123", "abc123"),
    ],
)
def test_a_prefixed_secret_assignment_is_redacted(line: str, secret: str) -> None:
    worker = _bugfix_worker()

    out = worker.redact_public(line)

    assert secret not in out
    assert "<redacted" in out


def test_a_quoted_secret_value_is_redacted() -> None:
    worker = _bugfix_worker()

    out = worker.redact_public('DB_PASSWORD="hunter2"')

    assert "hunter2" not in out
    assert "<redacted" in out


def test_an_ordinary_assignment_is_not_redacted() -> None:
    worker = _bugfix_worker()

    assert worker.redact_public("model = deepseek-flash") == "model = deepseek-flash"
    assert worker.redact_public("notes: invoice missing") == "notes: invoice missing"


# ---------------------------------------------------------------------------
# 3+4. Upload/bug-report bodies are capped before multipart/JSON parsing
# ---------------------------------------------------------------------------


def _body_limit_scope(path: str, *, content_length: int | None = None) -> dict:
    headers = []
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
    }


async def _drive_body_limit(
    path: str,
    *,
    content_length: int | None = None,
    chunks: tuple[dict, ...] = (),
):
    """Run the middleware with a fake ASGI app; report reached/status."""
    from src.middleware.body_limit import BodyLimitMiddleware

    reached: list[bool] = []
    sent: list[dict] = []
    pending = list(chunks)

    async def app(scope, receive, send) -> None:
        reached.append(True)
        while True:
            message = await receive()
            if message.get("type") != "http.request" or not message.get(
                "more_body"
            ):
                break

    async def receive() -> dict:
        if pending:
            return pending.pop(0)
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    await BodyLimitMiddleware(app)(
        _body_limit_scope(path, content_length=content_length), receive, send
    )
    status = next(
        (
            message["status"]
            for message in sent
            if message["type"] == "http.response.start"
        ),
        None,
    )
    return reached, status, sent


def test_an_oversized_bank_statement_is_refused_before_multipart_parsing() -> None:
    from src.middleware.body_limit import (
        BANK_STATEMENT_MAX_BYTES,
        MULTIPART_OVERHEAD_BYTES,
    )

    reached, status, _ = asyncio.run(
        _drive_body_limit(
            "/api/v1/bank/import/csv",
            content_length=(
                BANK_STATEMENT_MAX_BYTES + MULTIPART_OVERHEAD_BYTES + 1
            ),
        )
    )

    assert reached == []
    assert status == 413

    reached, status, _ = asyncio.run(
        _drive_body_limit(
            "/api/v1/bank/import/ofx",
            content_length=(
                BANK_STATEMENT_MAX_BYTES + MULTIPART_OVERHEAD_BYTES + 1
            ),
        )
    )

    assert reached == []
    assert status == 413


def test_the_mounted_app_refuses_an_oversized_bank_body_before_auth() -> None:
    """The middleware is actually mounted, outermost, with the bank cap."""
    from fastapi.testclient import TestClient

    from src.index import app
    from src.middleware.body_limit import (
        BANK_STATEMENT_MAX_BYTES,
        MULTIPART_OVERHEAD_BYTES,
    )

    payload = b"x" * (
        BANK_STATEMENT_MAX_BYTES + MULTIPART_OVERHEAD_BYTES + 1
    )
    response = TestClient(app).post(
        "/api/v1/bank/import/csv",
        content=payload,
        headers={"content-type": "multipart/form-data; boundary=zzz"},
    )

    assert response.status_code == 413
    assert response.json()["type"] == "request_too_large"


def test_an_oversized_bank_statement_is_cut_off_while_streaming() -> None:
    from src.middleware.body_limit import (
        BANK_STATEMENT_MAX_BYTES,
        MULTIPART_OVERHEAD_BYTES,
    )

    cap = BANK_STATEMENT_MAX_BYTES + MULTIPART_OVERHEAD_BYTES
    reached, status, _ = asyncio.run(
        _drive_body_limit(
            "/api/v1/bank/import/csv",
            chunks=(
                {"type": "http.request", "body": b"x" * cap, "more_body": True},
                {"type": "http.request", "body": b"x", "more_body": False},
            ),
        )
    )

    assert reached == [True]
    assert status == 413


def test_an_oversized_bug_report_body_is_refused_before_validation() -> None:
    from src.middleware.body_limit import (
        BUG_REPORT_BODY_MAX_BYTES,
        MULTIPART_OVERHEAD_BYTES,
    )

    reached, status, _ = asyncio.run(
        _drive_body_limit(
            "/api/v1/bug-reports",
            content_length=(
                BUG_REPORT_BODY_MAX_BYTES + MULTIPART_OVERHEAD_BYTES + 1
            ),
        )
    )

    assert reached == []
    assert status == 413


def test_a_legal_bug_report_body_still_reaches_the_route() -> None:
    reached, status, _ = asyncio.run(
        _drive_body_limit(
            "/api/v1/bug-reports",
            content_length=1024,
            chunks=(
                {"type": "http.request", "body": b"{}", "more_body": False},
            ),
        )
    )

    assert reached == [True]
    assert status is None


# ---------------------------------------------------------------------------
# 6. Asset precision is capped in both clients
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("asset", ["GBP/19", "USD/100", "EUR/99"])
def test_an_asset_precision_over_eighteen_is_refused(asset: str) -> None:
    from src.services.formance_client import _build_numscript

    with pytest.raises(ValueError, match="asset"):
        _build_numscript(
            [
                {
                    "source": "world",
                    "destination": "cash",
                    "amount": "1.00",
                    "asset": asset,
                }
            ]
        )


def test_eighteen_minor_units_is_still_accepted() -> None:
    from src.services.formance_client import _build_numscript

    script = _build_numscript(
        [
            {
                "source": "world",
                "destination": "cash",
                "amount": "1.00",
                "asset": "GBP/18",
            }
        ]
    )

    assert "send [GBP/18 1000000000000000000]" in script


def test_the_mcp_client_refuses_the_same_unbounded_precision() -> None:
    src_dir = REPO_ROOT / "formance-mcp" / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    from formance_mcp.client import is_asset

    assert is_asset("GBP/18") is True
    assert is_asset("GBP/19") is False
    assert is_asset("USD/100") is False


# ---------------------------------------------------------------------------
# 7. alembic.ini carries no committed credential
# ---------------------------------------------------------------------------


def test_alembic_ini_has_no_committed_accounting_credential() -> None:
    source = (API_ROOT / "alembic.ini").read_text()

    assert "accounting:accounting" not in source
    # The real URL comes from DATABASE_URL, never from this file.
    assert "DATABASE_URL" in source
    assert "REPLACE_ME" in source


# ---------------------------------------------------------------------------
# 8. The operator docs name the new credentials and the owner-only tool
# ---------------------------------------------------------------------------


def test_the_operator_docs_document_the_new_credentials() -> None:
    env_example = (REPO_ROOT / ".env.example").read_text()
    assert "BUG_REPORT_REPORTER_SECRET" in env_example
    assert "MCP_AUTH_TOKENS" in env_example

    live = (REPO_ROOT / "docs" / "operations" / "live-deployment.md").read_text()
    assert "BUG_REPORT_REPORTER_SECRET" in live
    assert "MCP_AUTH_TOKENS" in live

    readme = (REPO_ROOT / "formance-mcp" / "README.md").read_text()
    assert "MCP_AUTH_TOKENS" in readme
    assert "owner-only" in readme.lower()


def test_link_local_and_metadata_literals_are_refused_at_use() -> None:
    """The use-time guard must not shelter the cloud metadata service.

    ``169.254.169.254`` and ``fe80::/10`` are "local" to the start-up
    exemption, but they are the metadata service, not the operator's LLM.
    """
    from src.services.llm_vault import DestinationRefused, validate_public_destination

    for url in (
        "http://169.254.169.254/latest/meta-data/",
        "http://[fe80::1]/v1",
        "http://192.0.0.192/",
        "http://[fd00:ec2::254]/latest/meta-data/",
    ):
        with pytest.raises(DestinationRefused):
            validate_public_destination(url)
