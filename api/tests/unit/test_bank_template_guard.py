"""Kolega M36 — a bank-template name may not leave ``bank_templates``.

The defect: ``_load_template`` built ``templates_dir / f'{name.lower()}.json'``
and opened it with no containment check, while the route accepted an
unrestricted string. ``template=../../<dir>/<file>`` read and parsed any
``.json`` file outside the templates directory.

The fix requires a bare file stem (``^[a-z0-9_]+$``) AND a resolved path
inside the directory, so ``..`` segments, path separators and symlinks that
escape are all refused before the file is opened.
"""

from __future__ import annotations

import inspect
import json
import re
import uuid
from pathlib import Path

import pytest

from src.routes import bank
from src.services import bank_service
from src.services.bank_service import (
    BankService,
    BankServiceError,
    _load_template,
)


class _AccountOnlyDb:
    """Answers the account lookup, then refuses any further database work.

    ``import_csv`` verifies the account before it loads the template, so the
    hostile name must be refused between those two steps — before parsing or
    writing anything.
    """

    class _Result:
        def __init__(self, rows) -> None:
            self._rows = list(rows)

        def scalar_one_or_none(self):
            return self._rows[0] if self._rows else None

        def scalars(self):
            return self

        def all(self):
            return self._rows

    async def execute(self, stmt):
        if "FROM bank_accounts" in str(stmt):
            from types import SimpleNamespace

            return self._Result([SimpleNamespace(id=uuid.uuid4())])
        raise AssertionError("reached the database with a hostile template name")

    async def get(self, model, pk, **kwargs):
        raise AssertionError("reached the database with a hostile template name")

    def add(self, obj) -> None:
        raise AssertionError("reached the database with a hostile template name")


def test_a_real_template_still_loads() -> None:
    template = _load_template("barclays")
    assert template["name"] == "Barclays"
    assert template["column_mappings"]["date"] == "Date"


def test_the_name_is_case_insensitive_as_before() -> None:
    assert _load_template("BARCLAYS") == _load_template("barclays")


@pytest.mark.parametrize(
    "name",
    [
        "../../etc/passwd",
        "../bank_templates/barclays",
        "barclays/../../barclays",
        "barclays/../hsbc",
        "sub/barclays",
        "barclays\\..\\hsbc",
        "barclays\x00",
        "barclays.json",
        "a" * 5000,  # an over-long name must not reach the filesystem
    ],
)
def test_a_name_that_is_a_path_is_refused(name: str) -> None:
    with pytest.raises(BankServiceError) as exc_info:
        _load_template(name)

    assert exc_info.value.status_code == 422


def test_an_unknown_but_valid_name_is_a_404() -> None:
    with pytest.raises(BankServiceError) as exc_info:
        _load_template("no_such_bank")

    assert exc_info.value.status_code == 404


def test_a_symlink_that_escapes_the_directory_is_refused(
    monkeypatch, tmp_path
) -> None:
    """A planted symlink is why the containment check exists.

    The regex alone would accept ``evil``; only the resolved-path test
    notices that ``evil.json`` points at a file outside ``bank_templates``.
    """
    templates_dir = tmp_path / "bank_templates"
    templates_dir.mkdir()
    (templates_dir / "acme.json").write_text(
        json.dumps({"name": "Acme", "column_mappings": {}})
    )
    secret = tmp_path / "customer-data.json"
    secret.write_text(json.dumps({"name": "secret"}))
    (templates_dir / "evil.json").symlink_to(secret)
    monkeypatch.setattr(bank_service, "_BANK_TEMPLATES_DIR", templates_dir)

    # A normal file inside the directory still loads.
    assert _load_template("acme")["name"] == "Acme"

    with pytest.raises(BankServiceError) as exc_info:
        _load_template("evil")

    assert exc_info.value.status_code == 422
    assert "escapes" in exc_info.value.message


@pytest.mark.asyncio
async def test_the_csv_import_refuses_a_traversal_name_before_the_database() -> None:
    with pytest.raises(BankServiceError) as exc_info:
        await BankService.import_csv(
            _AccountOnlyDb(),
            account_id=uuid.uuid4(),
            file_content=b"Date,Description,Amount\n01/01/2026,Rent,-100\n",
            template_name="../../etc/passwd",
        )

    assert exc_info.value.status_code == 422


# ---------------------------------------------------------------------------
# M36 defence in depth — the route refuses a path-shaped name first
# ---------------------------------------------------------------------------


def test_the_route_bounds_the_template_name_to_a_bare_file_stem() -> None:
    """The service guard is second; the request edge must refuse it too.

    ``template=../../etc/passwd`` used to reach ``BankService``. The query
    parameter now carries the same stem pattern, so FastAPI answers 422
    before the endpoint, the file read, or the database is reached.
    """
    query = inspect.signature(bank.import_csv).parameters["template"].default
    patterns = [
        metadata.pattern
        for metadata in query.metadata
        if getattr(metadata, "pattern", None)
    ]

    assert patterns == [r"^[a-z0-9_]+$"]
    assert "bare file stem" in query.description


# ---------------------------------------------------------------------------
# M15 and the deployment manifests — the shipped files keep safe defaults
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_the_formance_mcp_image_binds_loopback_by_default() -> None:
    """M15 — the image used to publish the mutation tools on 0.0.0.0.

    The server refuses a non-loopback bind without ``MCP_AUTH_TOKEN`` (a
    fail-closed startup check), so the shipped default must be loopback. A
    networked deployment overrides ``MCP_HOST`` and sets the token.
    """
    text = (REPO_ROOT / "formance-mcp" / "Dockerfile").read_text()
    directives = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )

    assert "MCP_HOST=127.0.0.1" in directives
    assert "MCP_HOST=0.0.0.0" not in directives
    assert "MCP_AUTH_TOKEN" in text


def test_env_example_documents_the_request_boundaries() -> None:
    text = (REPO_ROOT / ".env.example").read_text()

    for var in (
        "CORS_ALLOW_ORIGINS",
        "REPORT_RECIPIENT_ALLOWLIST",
        "WS_ALLOW_QUERY_TOKEN",
        "CHAT_SESSION_COOKIE",
        "MCP_AUTH_TOKEN",
    ):
        assert re.search(rf"^#?\s*{var}=", text, re.MULTILINE), (
            f"{var} is a deployment boundary but .env.example does not name it"
        )


def test_compose_passes_the_boundaries_with_safe_defaults() -> None:
    text = (REPO_ROOT / "docker-compose.yml").read_text()

    for setting in (
        "${CORS_ALLOW_ORIGINS:-}",
        "${REPORT_RECIPIENT_ALLOWLIST:-}",
        "${WS_ALLOW_QUERY_TOKEN:-0}",
        "${CHAT_SESSION_COOKIE:-aa_session}",
    ):
        assert setting in text, f"docker-compose.yml does not pass {setting}"
    assert "${MCP_AUTH_TOKEN:?" in text
