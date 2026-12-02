"""The Formance client against the **recorded** wire shapes of ledger v2.3.21.

WHY THIS FILE EXISTS
--------------------
The client was tested only through mocks of ``create_transaction`` itself --
`tests/unit/test_ledger_outbox.py` patches it, the report tests fake the ledger.
So nothing exercised *response parsing*, and three defects survived to the live
server:

* ``create_transaction`` indexed ``data[0]`` when a create answers ``{"data":
  {"id": ...}}`` -- a ``KeyError`` raised **after** the transaction had been
  committed, so every retry created another one;
* ``_normalise_transaction`` read ``txid``; the wire field is ``id``, so every
  transaction came back with ``txid: null``;
* ``get_balances`` requested ``/{ledger}/balances``, which does not exist in
  v2.3.21 (404) -- so the parity verifier could not read a live ledger at all.

Every payload below was captured from the running server on thebrick
(``ghcr.io/formancehq/ledger`` v2.3.21). They are recorded, not invented: that is
the whole point, and it is why this file lives beside the unit tests instead of
inside them.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from src.services.formance_client import (
    FormanceClient,
    _created_transaction_id,
    _normalise_transaction,
)

# --- recorded from the live server ---------------------------------------

CREATE_ONE = {
    "data": {
        "postings": [
            {"source": "4000", "destination": "1100", "amount": 1000, "asset": "GBP/2"}
        ],
        "metadata": {},
        "timestamp": "2026-12-02T22:27:30.942307Z",
        "reference": "probe-shape",
        "id": 6,
        "insertedAt": "2026-12-02T22:27:30.942307Z",
        "updatedAt": "2026-12-02T22:27:30.942307Z",
        "reverted": False,
    }
}

ACCOUNTS_WITH_VOLUMES = {
    "cursor": {
        "pageSize": 15,
        "hasMore": True,
        "next": "eyJjb2x1bW4iOiJhZGRyZXNzIn0=",
        "data": [
            {
                "address": "1000",
                "metadata": {},
                "firstUsage": "2025-08-31T00:00:00Z",
                "insertionDate": "2026-10-11T08:42:35.773599Z",
                "updatedAt": "2026-10-11T17:38:09.685938Z",
                "volumes": {
                    "GBP/2": {"input": 1120000, "output": 825250, "balance": 294750}
                },
            },
            {
                "address": "4000",
                "metadata": {},
                "volumes": {"GBP/2": {"input": 0, "output": 2000, "balance": -2000}},
            },
        ],
    }
}


def _patch_transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    """Point the client's internally-built AsyncClient at a mock transport."""
    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> Any:
        kwargs.pop("transport", None)
        return real(*args, transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


# ---------------------------------------------------------------------------
# The id of a created transaction
# ---------------------------------------------------------------------------


def test_a_create_returns_the_id_from_the_v2321_envelope() -> None:
    assert _created_transaction_id(CREATE_ONE) == 6


def test_a_legacy_list_envelope_still_works() -> None:
    assert _created_transaction_id({"data": [{"txid": 5}]}) == 5
    assert _created_transaction_id({"data": [{"id": 7}]}) == 7


def test_an_unrecognised_envelope_returns_none_instead_of_raising() -> None:
    """A successful post with a shape we did not expect must not look like a
    failure -- that is what turned one transaction into many."""
    for payload in ({}, {"data": None}, {"data": []}, {"data": "x"}, None):
        assert _created_transaction_id(payload) is None


async def test_create_transaction_returns_the_txid_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        recorded["path"] = request.url.path
        recorded["body"] = json.loads(request.content)
        return httpx.Response(200, json=CREATE_ONE)

    _patch_transport(monkeypatch, handler)
    client = FormanceClient(base_url="http://ledger/v2")

    result = await client.create_transaction(
        "main",
        [{"source": "4000", "destination": "1100", "amount": "10.00", "asset": "GBP/2"}],
        reference="JE-2026-0001",
    )

    assert result == {"txid": 6}
    assert recorded["path"] == "/v2/main/transactions"
    # The wire form is Numscript in MINOR units -- 10.00 GBP/2 -> 1000.
    assert "send [GBP/2 1000]" in recorded["body"]["script"]["plain"]
    assert recorded["body"]["reference"] == "JE-2026-0001"


# ---------------------------------------------------------------------------
# Reading one back
# ---------------------------------------------------------------------------


def test_the_wire_id_becomes_the_canonical_txid() -> None:
    normalised = _normalise_transaction(CREATE_ONE["data"])
    assert normalised["txid"] == 6
    assert normalised["postings"][0]["amount"] == "10.00"


async def test_get_transaction_keeps_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transport(monkeypatch, lambda request: httpx.Response(200, json=CREATE_ONE))
    client = FormanceClient(base_url="http://ledger/v2")

    tx = await client.get_transaction("main", 6)
    assert tx["txid"] == 6
    assert tx["reference"] == "probe-shape"


# ---------------------------------------------------------------------------
# Balances
# ---------------------------------------------------------------------------


async def test_balances_come_from_the_accounts_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/balances`` 404s on v2.3.21; balances are an expansion of accounts."""
    recorded: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        recorded["path"] = request.url.path
        recorded["params"] = dict(request.url.params)
        return httpx.Response(200, json=ACCOUNTS_WITH_VOLUMES)

    _patch_transport(monkeypatch, handler)
    client = FormanceClient(base_url="http://ledger/v2")

    result = await client.get_balances("main")

    assert recorded["path"] == "/v2/main/accounts"
    assert recorded["params"]["expand"] == "volumes"
    assert recorded["params"]["pageSize"] == "1000"

    balances = {row["address"]: row["balances"] for row in result["data"]}
    assert balances["1000"] == {"GBP/2": "2947.50"}
    assert balances["4000"] == {"GBP/2": "-20.00"}


async def test_balances_accept_a_bare_number_as_well(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defensive: a shape that reports the balance directly must not crash."""
    payload = {
        "cursor": {
            "data": [{"address": "1000", "volumes": {"GBP/2": 1500}}],
            "hasMore": False,
        }
    }
    _patch_transport(monkeypatch, lambda request: httpx.Response(200, json=payload))
    client = FormanceClient(base_url="http://ledger/v2")

    result = await client.get_balances("main")
    assert result["data"] == [{"address": "1000", "balances": {"GBP/2": "15.00"}}]


async def test_balances_filter_by_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        recorded["params"] = dict(request.url.params)
        return httpx.Response(200, json={"cursor": {"data": [], "hasMore": False}})

    _patch_transport(monkeypatch, handler)
    client = FormanceClient(base_url="http://ledger/v2")

    await client.get_balances("main", address="1000")
    assert recorded["params"]["address"] == "1000"
