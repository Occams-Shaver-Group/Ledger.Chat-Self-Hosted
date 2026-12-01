"""The direct GitHub transport used by the public sandbox.

The sandbox cannot reach thebrick's tailnet capability broker, so it carries
its own fine-grained token. These tests pin the wire contract and the
failure modes; no request leaves the process.
"""

from __future__ import annotations

import json

import httpx
import pytest

from src.services import bug_report_service as svc

_VAULT_ENV = ("GITHUB_VAULT_URL", "GITHUB_VAULT_SECRET_ID", "GITHUB_VAULT_SERVICE")


class _Response:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text


class _Client:
    response = _Response(201, "{}")
    last: tuple | None = None

    def __init__(self, **_kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args) -> bool:
        return False

    async def post(self, url, json=None, headers=None):
        type(self).last = (url, json, headers)
        return type(self).response


class _BadClient(_Client):
    async def post(self, url, json=None, headers=None):
        raise httpx.InvalidURL("bad repo")


def _configure(monkeypatch, response: _Response) -> None:
    monkeypatch.setenv(svc.DIRECT_TOKEN_ENV, "test-token")
    monkeypatch.setenv("BUG_REPORT_GITHUB_REPO", "acme/test")
    for key in _VAULT_ENV:
        monkeypatch.delenv(key, raising=False)
    _Client.response = response
    _Client.last = None
    monkeypatch.setattr(svc.httpx, "AsyncClient", _Client)


@pytest.mark.asyncio
async def test_a_direct_token_files_an_issue(monkeypatch) -> None:
    _configure(
        monkeypatch,
        _Response(
            201,
            json.dumps(
                {"number": 77, "html_url": "https://github.com/acme/test/issues/77"}
            ),
        ),
    )

    number, url, error = await svc.file_issue(
        {"title": "[bug] test", "body": "body", "labels": ["bug"]}
    )

    assert (number, url, error) == (
        77,
        "https://github.com/acme/test/issues/77",
        None,
    )
    called_url, payload, headers = _Client.last
    assert called_url == "https://api.github.com/repos/acme/test/issues"
    assert headers["Authorization"] == "Bearer test-token"
    assert payload["title"] == "[bug] test"


@pytest.mark.asyncio
async def test_a_github_refusal_is_reported_not_claimed_filed(monkeypatch) -> None:
    _configure(monkeypatch, _Response(401, '{"message":"Bad credentials"}'))

    number, url, error = await svc.file_issue({"title": "[bug] test"})

    assert number is None
    assert url is None
    assert "401" in (error or "")


@pytest.mark.asyncio
async def test_a_malformed_repo_is_reported_not_raised(monkeypatch) -> None:
    _configure(monkeypatch, _Response(201, "{}"))
    monkeypatch.setattr(svc.httpx, "AsyncClient", _BadClient)

    number, url, error = await svc.file_issue({"title": "[bug] test"})

    assert number is None
    assert url is None
    assert "InvalidURL" in (error or "")


def test_github_is_configured_by_a_direct_token(monkeypatch) -> None:
    monkeypatch.setenv(svc.DIRECT_TOKEN_ENV, "test-token")
    for key in _VAULT_ENV:
        monkeypatch.delenv(key, raising=False)

    assert svc.github_configured() is True


def test_github_is_unconfigured_with_neither_transport(monkeypatch) -> None:
    monkeypatch.delenv(svc.DIRECT_TOKEN_ENV, raising=False)
    for key in _VAULT_ENV:
        monkeypatch.delenv(key, raising=False)

    assert svc.github_configured() is False
