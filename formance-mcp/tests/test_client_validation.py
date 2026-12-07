"""H7 — posting fields are validated before they become Numscript.

The tool schema only proves that ``source``, ``destination`` and ``asset`` are
present.  ``_build_numscript`` interpolates them into a ``send`` statement, so a
``]``, newline or ``@`` used to be enough to end the statement and append one.
These tests pin both layers: the client that writes the script and the tool
validator that feeds it.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from formance_mcp.client import (
    FormanceClient,
    FormanceError,
    _build_numscript,
    is_account_address,
    is_asset,
)

try:  # the tool layer needs the MCP SDK; the client layer does not
    import formance_mcp.server as server_mod
except ModuleNotFoundError:  # pragma: no cover — exercised by the deploy env
    server_mod = None

requires_mcp = pytest.mark.skipif(
    server_mod is None, reason="the tool layer requires the MCP SDK"
)

GOOD = {
    "source": "world",
    "destination": "alice",
    "amount": "12.34",
    "asset": "USD/2",
}

INJECTIONS = [
    "world] send [USD/2 100] (source = @world destination = @mallory)",
    "world\nsend [USD/2 100] (source = @world destination = @mallory)",
    "world@mallory",
    "wor(ld",
    "world)",
    "world'",
    'world"',
    "world;",
    "world ",
    "",
    None,
    7,
]


@pytest.mark.parametrize("field", ["source", "destination"])
@pytest.mark.parametrize("value", INJECTIONS)
def test_an_account_field_cannot_break_out_of_the_send_statement(
    field: str, value: Any
) -> None:
    posting = {**GOOD, field: value}

    with pytest.raises(ValueError, match=field):
        _build_numscript([posting])


@pytest.mark.parametrize(
    "value",
    [
        "USD/2] send [USD/2 100] (source = @world destination = @mallory)",
        "USD/2\nsend",
        "USD 2",
        "USD/2/2",
        "USD/",
        None,
        7,
    ],
)
def test_an_asset_cannot_break_out_of_the_send_statement(value: Any) -> None:
    with pytest.raises(ValueError, match="asset"):
        _build_numscript([{**GOOD, "asset": value}])


def test_segmented_account_addresses_and_precise_assets_are_accepted() -> None:
    assert is_account_address("users:alice")
    assert is_account_address("bank:current-account.1")
    assert is_asset("GBP")
    assert is_asset("USD/2")

    script = _build_numscript(
        [
            {
                "source": "users:alice",
                "destination": "bank:current-account.1",
                "amount": "1.50",
                "asset": "GBP/2",
            }
        ]
    )
    assert "source = @users:alice allowing unbounded overdraft" in script
    assert "destination = @bank:current-account.1" in script
    assert "send [GBP/2 150]" in script


@pytest.mark.parametrize("field", ["source", "destination"])
def test_the_client_refuses_to_post_a_script_it_would_not_build(field: str) -> None:
    """Defence in depth: no HTTP request is made for an invalid posting."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": [{"txid": 1}]})

    client = FormanceClient(
        base_url="http://formance.test", transport=httpx.MockTransport(handler)
    )
    posting = {
        **GOOD,
        field: "world] send [USD/2 100] (source = @world destination = @mallory)",
    }

    with pytest.raises(FormanceError, match="invalid posting amounts"):
        import asyncio

        asyncio.run(client.create_transaction("main", [posting]))

    assert calls == []


@pytest.mark.parametrize("field", ["source", "destination"])
@requires_mcp
def test_the_tool_validator_refuses_the_same_values(field: str) -> None:
    posting = {**GOOD, field: "world] send [USD/2 100] (source = @world destination = @mallory)"}

    with pytest.raises(server_mod.FormanceToolError, match=field):
        server_mod._validate_postings([posting])


@requires_mcp
def test_the_tool_validator_refuses_an_invalid_asset() -> None:
    with pytest.raises(server_mod.FormanceToolError, match="asset"):
        server_mod._validate_postings([{**GOOD, "asset": "USD/2]"}])


def test_a_valid_posting_still_produces_the_pinned_wire_script() -> None:
    assert _build_numscript([GOOD]) == (
        "send [USD/2 1234] (\n"
        "\tsource = @world allowing unbounded overdraft\n"
        "\tdestination = @alice\n"
        ")"
    )


def test_ledger_and_path_segments_refuse_traversal() -> None:
    from formance_mcp.client import _ledger_path, _path_segment

    with pytest.raises(ValueError):
        _ledger_path("../main")
    with pytest.raises(ValueError):
        _ledger_path("main/accounts")
    with pytest.raises(ValueError):
        _path_segment("a/b", "account address")
    with pytest.raises(ValueError):
        _path_segment("..", "account address")
    assert _ledger_path("entity-abc123") == "entity-abc123"
    assert _path_segment(42, "transaction id") == "42"
