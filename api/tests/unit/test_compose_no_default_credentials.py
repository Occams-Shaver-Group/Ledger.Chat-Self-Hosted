"""Regression guard: no default credentials in the deployment manifests.

Review findings 12 and 32 — ``docker-compose.yml`` shipped working
defaults (``accounting``/``accounting``, ``minioadmin``, the Katra keys)
and even hardcoded the Katra service credentials as literals. A stack
started that way exposes the books and the documents to anyone who can
reach the port, and nothing in the suite noticed.

These tests read the YAML as text/structures and assert that every
secret-bearing variable is REQUIRED (``${VAR:?...}``) rather than
defaulted, that the old weak literals are gone, and that ``.env.example``
documents each required variable.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = REPO_ROOT / "docker-compose.yml"
ENV_EXAMPLE = REPO_ROOT / ".env.example"

#: Variables that carry a credential. Each must be REQUIRED in compose.
SECRET_VARS = (
    "DB_PASSWORD",
    "MINIO_USER",
    "MINIO_PASSWORD",
    "KATRA_API_KEY",
    "KATRA_MONGO_PASS",
    "KATRA_MINIO_USER",
    "KATRA_MINIO_PASS",
    "MCP_API_KEY",
    "JWT_PRIVATE_KEY",
    "JWT_PUBLIC_KEY",
)

#: Values that used to be usable defaults / literals. None may appear.
WEAK_VALUES = (
    "minioadmin",
    "katra-mcp-key-2026",
    "katra-admin-key-2026",
    "katra-accounting-2026",
)


@pytest.fixture(scope="module")
def compose_text() -> str:
    return COMPOSE.read_text()


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text())


def test_compose_is_valid_yaml(compose: dict) -> None:
    assert isinstance(compose.get("services"), dict) and compose["services"]


def test_every_secret_variable_is_required(compose_text: str) -> None:
    """A secret must fail the start, never fall back to a default."""
    for var in SECRET_VARS:
        required = f"${{{var}:?"
        defaulted = re.findall(rf"\$\{{{var}:-[^}}]*\}}", compose_text)
        assert required in compose_text, f"{var} is not marked required"
        assert not defaulted, f"{var} still has a default: {defaulted}"


def test_no_weak_credential_literals_remain(compose_text: str) -> None:
    for weak in WEAK_VALUES:
        assert weak not in compose_text, (
            f"weak credential literal {weak!r} is back in docker-compose.yml"
        )


def test_credentials_are_never_hardcoded_in_services(compose: dict) -> None:
    """Every credential-bearing env value must be an interpolation."""
    secret_keys = {
        "POSTGRES_PASSWORD",
        "MINIO_ROOT_PASSWORD",
        "MINIO_ROOT_USER",
        "MINIO_ACCESS_KEY",
        "MINIO_SECRET_KEY",
        "KATRA_API_KEY",
        "MCP_API_KEY",
        "MONGO_INITDB_ROOT_PASSWORD",
        # SEC-F14: chat-ui's owner service-account fallback has no default in
        # its source; the manifest must supply the operator's value or nothing.
        "OWNER_PASSWORD",
    }
    for name, service in compose["services"].items():
        env = service.get("environment") or {}
        items = env.items() if isinstance(env, dict) else (
            pair.split("=", 1) for pair in env if "=" in pair
        )
        for key, value in items:
            if key in secret_keys:
                assert isinstance(value, str) and value.startswith("${"), (
                    f"{name}.{key} is not interpolated from the environment: "
                    f"{value!r}"
                )


def test_env_example_documents_every_required_variable() -> None:
    assert ENV_EXAMPLE.exists(), ".env.example is missing"
    text = ENV_EXAMPLE.read_text()
    for var in SECRET_VARS:
        assert re.search(rf"^{var}=", text, re.MULTILINE), (
            f"{var} is required by compose but absent from .env.example"
        )


def test_api_has_no_hardcoded_katra_credential() -> None:
    """Finding 32: tool_executor used to send a literal Katra key."""
    source = (
        REPO_ROOT / "api" / "src" / "services" / "tool_executor.py"
    ).read_text()
    for weak in ("katra-admin-key-2026", "katra-mcp-key-2026"):
        assert weak not in source, f"hardcoded credential {weak!r} in tool_executor"
    assert "KATRA_ADMIN_KEY" in source
