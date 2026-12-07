"""The API's browser-origin policy (L1).

The live defect: ``allow_origins=["*"]`` together with
``allow_credentials=True`` makes Starlette reflect whatever ``Origin`` the
request carries and stamp ``Access-Control-Allow-Credentials: true`` on it.

The policy now comes from configuration. Unset means no browser origin at
all (the chat-ui reaches the API over its server-side proxy, not as a
browser); an explicit list is named; ``*`` is a public, token-only choice and
therefore drops credentials.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src import index

# ---------------------------------------------------------------------------
# cors_settings — the configuration
# ---------------------------------------------------------------------------

def test_unset_means_no_browser_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(index.CORS_ALLOW_ORIGINS_ENV, raising=False)
    assert index.cors_settings() == ([], False)


def test_an_explicit_list_is_honoured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        index.CORS_ALLOW_ORIGINS_ENV,
        " https://books.example , http://localhost:3002 ,, ",
    )
    assert index.cors_settings() == (
        ["https://books.example", "http://localhost:3002"],
        True,
    )


def test_the_wildcard_never_travels_with_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(index.CORS_ALLOW_ORIGINS_ENV, "*")
    origins, credentials = index.cors_settings()

    assert origins == ["*"]
    assert credentials is False


def test_the_wildcard_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(index.CORS_ALLOW_ORIGINS_ENV, "*")
    with caplog.at_level("WARNING"):
        index.cors_settings()

    assert "credentials are disabled" in caplog.text


# ---------------------------------------------------------------------------
# The built application — the behaviour a browser sees
# ---------------------------------------------------------------------------

def test_an_arbitrary_origin_is_not_reflected() -> None:
    """The regression: the app must not echo any Origin with credentials."""
    resp = TestClient(index.app).get(
        "/health", headers={"Origin": "https://evil.example"}
    )

    allow_origin = resp.headers.get("access-control-allow-origin")
    allow_credentials = resp.headers.get("access-control-allow-credentials")

    assert allow_origin != "*"
    assert allow_origin != "https://evil.example"
    assert allow_credentials != "true"


def test_a_preflight_does_not_grant_an_arbitrary_origin() -> None:
    resp = TestClient(index.app).options(
        "/api/v1/transactions/",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )

    assert resp.headers.get("access-control-allow-origin") != "*"
    assert resp.headers.get("access-control-allow-origin") != "https://evil.example"
