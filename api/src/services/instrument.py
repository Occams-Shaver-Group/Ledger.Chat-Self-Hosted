"""Phase 2 instrumentation — structured contract-check logging.

Adds correlation_id-aware JSON logging at all instrumentation targets.
Imports as: from src.services.instrument import log_event

The snapshot is an allow-list, not a pass-through (Kolega SEC-R4): this
logger writes at WARNING to a sink that is usually retained and forwarded, so
it must carry identifiers, counters and codes — never business or personal
data. A key that is not in :data:`_ALLOWED_SNAPSHOT_KEYS` is dropped, and a
value with the wrong shape (nested/opaque) is dropped with it, so a future
caller cannot leak a contact name, a document reference or free prose by
putting it under an existing key.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("accounting-api.instrument")

#: Snapshot keys that may reach the log sink. Deliberately narrow: every key
#: names an identifier, a counter, a boolean, a role/code or a machine name.
#: Add a key only after checking its value cannot carry business or personal
#: data; a human-readable name or a free-text reference does not qualify.
_ALLOWED_SNAPSHOT_KEYS = frozenset(
    {
        # identifiers
        "by",
        "contact_id",
        "entity_id",
        "previous_contact_id",
        "session_id",
        "skill_id",
        "skill_ids",
        "source_id",
        "target_id",
        "transaction_id",
        "user_id",
        # counters / sizes
        "gateway_tool_count_hint",
        "history_turns",
        "max_tokens",
        "message_chars",
        "prompt_chars",
        "response_prompt_chars",
        "response_turn_chars",
        "system_prompt_chars",
        "tool_count",
        "total_payload_chars",
        "user_message_chars",
        "yaml_tool_count",
        # codes / flags / machine names
        "approval_required",
        "authenticated",
        "carried",
        "context_keys",
        "created",
        "docs_loaded",
        "handler_exists",
        "has_architecture_context",
        "has_formance_context",
        "has_katra_context",
        "has_tool_context",
        "model",
        "moved",
        "params_keys",
        "registry_path",
        "response_prompt_sections",
        "sections",
        "success",
        "temperature",
        "user_role",
        "via_mcp_gateway",
    }
)

#: A loggable error is a machine token (an exception code/type), not prose:
#: prose may contain a customer name, an account number or a database message.
_SAFE_ERROR = re.compile(r"^[A-Za-z0-9_.:/-]{1,80}$")

_MAX_STRING = 200
_MAX_LIST = 50
_DROP = object()


def _safe_value(value: Any) -> Any:
    """Return a loggable form of ``value``, or ``_DROP``.

    Scalars are fine. Strings are bounded (they are ids, roles and paths).
    Lists are bounded and may contain scalars only. Dicts are accepted only
    as flat ``str -> int`` counters (what ``ContactService.merge`` logs), so a
    nested payload cannot smuggle arbitrary book data through an allowed key.
    """
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:_MAX_STRING]
    if isinstance(value, (list, tuple)):
        out: list[Any] = []
        for item in list(value)[:_MAX_LIST]:
            if item is None or isinstance(item, (bool, int, float, str)):
                out.append(item[:_MAX_STRING] if isinstance(item, str) else item)
            else:
                return _DROP
        return out
    if isinstance(value, dict):
        if len(value) > _MAX_LIST:
            return _DROP
        if all(
            isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)
            for k, v in value.items()
        ):
            return dict(value)
        return _DROP
    return _DROP


def _safe_snapshot(state_snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    """Filter a caller's snapshot down to the allow-listed, safe fields."""
    if state_snapshot is None:
        return None
    safe: dict[str, Any] = {}
    for key, value in state_snapshot.items():
        if key not in _ALLOWED_SNAPSHOT_KEYS:
            continue
        candidate = _safe_value(value)
        if candidate is not _DROP:
            safe[key] = candidate
    return safe


def _safe_error(error: str | None) -> str | None:
    """Keep an error only when it is a code/type, never free prose."""
    if error is None:
        return None
    text = str(error).strip()
    if not text:
        return None
    return text if _SAFE_ERROR.match(text) else "<redacted>"


class InstrumentLog:
    """Structured JSON logger for Phase 2 contract checks."""

    def __init__(self) -> None:
        self._current_correlation_id: str | None = None

    def set_correlation_id(self, cid: str) -> None:
        self._current_correlation_id = cid

    def new_correlation_id(self) -> str:
        cid = str(uuid.uuid4())
        self._current_correlation_id = cid
        return cid

    @property
    def correlation_id(self) -> str:
        return self._current_correlation_id or "no-correlation-id"

    def event(
        self,
        module: str,
        function: str,
        event: str,
        state_snapshot: dict[str, Any] | None = None,
        error: str | None = None,
        contract: str | None = None,
        contract_held: bool | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "correlation_id": self.correlation_id,
            "module": module,
            "function": function,
            "event": event,
        }
        snapshot = _safe_snapshot(state_snapshot)
        if snapshot:
            entry["state_snapshot"] = snapshot
        safe_error = _safe_error(error)
        if safe_error is not None:
            entry["error"] = safe_error
        if contract is not None:
            entry["contract"] = contract
            entry["contract_held"] = contract_held
        logger.warning("INSTRUMENT %s", json.dumps(entry, default=str))


_instrument = InstrumentLog()


def log_event(
    module: str,
    function: str,
    event: str,
    state_snapshot: dict[str, Any] | None = None,
    error: str | None = None,
    contract: str | None = None,
    contract_held: bool | None = None,
) -> None:
    _instrument.event(module, function, event, state_snapshot, error, contract, contract_held)


def set_correlation_id(cid: str) -> None:
    _instrument.set_correlation_id(cid)


def new_correlation_id() -> str:
    return _instrument.new_correlation_id()


def get_correlation_id() -> str:
    return _instrument.correlation_id
