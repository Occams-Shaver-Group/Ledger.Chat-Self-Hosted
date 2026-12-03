"""API route tests for the admin credential vault (CONTRACT-KEYS-2).

WHAT THESE PROVE
----------------
* The 11 routes exist with their declared isolation: the catalog and the
  user routes are `self` (any authenticated role, own rows only), the entity
  routes are `entity:required` plus owner/admin.
* A secret is write-only.  Every response -- success, error and audit -- is
  searched for the literal test secret and for the words ``ciphertext`` and
  ``nonce``; the stored row is checked to be ciphertext.
* Ownership is part of the query: another user's id and an unknown id both
  produce 404, and another entity's header produces an empty list or a 404.
* The lifecycle: 201 create, 200 read/rotate/revoke, 409 duplicate, 422
  validation, 503 vault unavailable, and an idempotent revoke that writes one
  audit row.

The database is a real in-memory SQLite schema (the exact shape migration 065
creates), not a mock: the properties under test are storage facts.
"""

# The ``api`` fixture is imported into this module so pytest discovers it; a
# test's ``api`` parameter is then the same name, which ruff reads as a
# redefinition. That is the pytest idiom, not a bug.
# ruff: noqa: F811

from __future__ import annotations

import re
import uuid
from datetime import datetime

import pytest

from src.services import credential_catalog as catalog
from tests.unit.credential_api_support import (
    ADMIN_ID,
    ENTITY_A,
    ENTITY_B,
    USER_A,
    USER_B,
    VIEWER_ID,
    api,  # noqa: F401 -- imported so pytest discovers the fixture
    assert_no_secret,
    entity_headers,
    make_user,
)

OWNER = uuid.UUID("55555555-5555-4555-8555-555555555555")

BASE = "/api/v1/admin/credentials"
PROVIDERS_URL = f"{BASE}/providers"
USER_URL = f"{BASE}/user"
ENTITY_URL = f"{BASE}/entity"
USER_AUDIT_URL = f"{BASE}/audit/user"
ENTITY_AUDIT_URL = f"{BASE}/audit/entity"

SECRET = "sk-test-user-secret-000000000001"
SECRET_ROTATED = "sk-test-rotated-secret-0000000001"
SECRET_ENTITY = "sk-test-entity-secret-00000000001"
SECRET_ENTITY_ROTATED = "sk-test-entity-rotated-secret-0001"

METADATA_KEYS = {
    "id",
    "provider_id",
    "category",
    "scope_type",
    "name",
    "fingerprint",
    "field_names",
    "status",
    "created_by",
    "created_at",
    "updated_at",
    "rotated_at",
    "last_used_at",
}


def _assert_metadata_shape(body: dict) -> None:
    """A metadata body is exactly the contract's fields -- no read-back path."""
    assert set(body) == METADATA_KEYS, sorted(set(body) ^ METADATA_KEYS)


def _user_payload(secret: str = SECRET, **overrides: object) -> dict:
    payload: dict = {
        "provider_id": "llm.deepseek",
        "name": "default",
        "fields": {"api_key": secret},
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# Provider catalog
# ---------------------------------------------------------------------------


async def test_providers_requires_authentication(api) -> None:
    with api.anonymous():
        response = await api.client.get(PROVIDERS_URL)
    assert response.status_code == 401


async def test_providers_returns_the_catalog_without_values(api) -> None:
    response = await api.client.get(PROVIDERS_URL)
    assert response.status_code == 200

    providers = response.json()["providers"]
    assert len(providers) == 8
    assert [p["id"] for p in providers] == list(catalog.PROVIDER_ORDER)

    by_id = {p["id"]: p for p in providers}
    assert by_id["llm.deepseek"]["scopes"] == ["user", "entity"]
    assert by_id["llm.jev"]["scopes"] == ["user", "entity"]
    assert by_id["payments.stripe"]["scopes"] == ["entity"]
    assert by_id["ecommerce.gumroad"]["scopes"] == ["entity"]
    assert by_id["llm.deepseek"]["env_fallback"] == "LLM_API_KEY"
    assert by_id["payments.stripe"]["env_fallback"] is None
    assert [f["name"] for f in by_id["llm.deepseek"]["fields"]] == [
        "api_key",
        "base_url",
    ]
    assert by_id["ecommerce.whop"]["fields"][1]["name"] == "company_id"

    for provider in providers:
        for field in provider["fields"]:
            assert set(field) == {"name", "label", "required", "secret", "help"}
            assert "value" not in field

    assert_no_secret(response, SECRET, SECRET_ENTITY)


# ---------------------------------------------------------------------------
# User-scope lifecycle
# ---------------------------------------------------------------------------


async def test_user_credential_lifecycle_is_metadata_only(api) -> None:
    api.set_user(make_user(USER_A, "viewer"))

    created = await api.client.post(USER_URL, json=_user_payload())
    assert created.status_code == 201
    meta = created.json()
    _assert_metadata_shape(meta)
    assert meta["provider_id"] == "llm.deepseek"
    assert meta["category"] == "llm"
    assert meta["scope_type"] == "user"
    assert meta["name"] == "default"
    assert meta["status"] == "active"
    assert meta["field_names"] == ["api_key"]
    assert re.fullmatch(r"[0-9a-f]{16}", meta["fingerprint"])
    assert meta["created_by"] == str(USER_A)
    assert meta["rotated_at"] is None
    assert meta["last_used_at"] is None
    assert_no_secret(created, SECRET)

    credential_id = uuid.UUID(meta["id"])
    row = await api.credential_row(credential_id)
    assert row is not None
    assert row.user_id == USER_A
    assert row.entity_id is None
    assert row.ciphertext != SECRET.encode()
    assert SECRET.encode() not in row.ciphertext
    assert len(row.nonce) == 12
    assert row.key_version == "v1"

    listed = await api.client.get(USER_URL)
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["credentials"][0]["id"] == meta["id"]
    assert_no_secret(listed, SECRET)

    rotated = await api.client.put(
        f"{USER_URL}/{credential_id}",
        json={
            "fields": {
                "api_key": SECRET_ROTATED,
                "base_url": "https://llm.example.test",
            }
        },
    )
    assert rotated.status_code == 200
    rotated_meta = rotated.json()
    _assert_metadata_shape(rotated_meta)
    assert rotated_meta["field_names"] == ["api_key", "base_url"]
    assert rotated_meta["fingerprint"] != meta["fingerprint"]
    assert rotated_meta["rotated_at"] is not None
    assert_no_secret(rotated, SECRET, SECRET_ROTATED)

    resolved = await api.resolve("llm.deepseek", user_id=USER_A)
    assert resolved is not None
    assert resolved.fields["api_key"] == SECRET_ROTATED
    assert resolved.fields["api_key"] != SECRET
    assert resolved.fields["base_url"] == "https://llm.example.test"

    # A rotate is a *full* replacement: an omitted optional field is gone.
    replaced = await api.client.put(
        f"{USER_URL}/{credential_id}", json={"fields": {"api_key": SECRET_ROTATED}}
    )
    assert replaced.status_code == 200
    assert replaced.json()["field_names"] == ["api_key"]
    resolved_again = await api.resolve("llm.deepseek", user_id=USER_A)
    assert resolved_again is not None
    assert "base_url" not in resolved_again.fields

    revoked = await api.client.delete(f"{USER_URL}/{credential_id}")
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"
    assert revoked.json()["id"] == meta["id"]
    assert_no_secret(revoked, SECRET, SECRET_ROTATED)

    # Idempotent: the second DELETE is a 200 with the same metadata and writes
    # no second audit row.  Four events exist: created, two rotates, revoked.
    again = await api.client.delete(f"{USER_URL}/{credential_id}")
    assert again.status_code == 200
    assert again.json()["status"] == "revoked"
    assert await api.audit_count_for(credential_id) == 4

    assert (await api.client.get(USER_URL)).json()["total"] == 0


async def test_rotate_accepts_a_rename(api) -> None:
    api.set_user(make_user(USER_A, "owner"))
    created = await api.client.post(USER_URL, json=_user_payload())
    credential_id = created.json()["id"]

    renamed = await api.client.put(
        f"{USER_URL}/{credential_id}",
        json={"name": "work", "fields": {"api_key": SECRET_ROTATED}},
    )
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "work"


@pytest.mark.parametrize(
    "role", ["viewer", "bookkeeper", "accountant", "admin", "owner"]
)
async def test_every_authenticated_role_may_keep_its_own_key(api, role: str) -> None:
    user = make_user(uuid.uuid4(), role)
    api.set_user(user)

    created = await api.client.post(
        USER_URL,
        json={
            "provider_id": "llm.jev",
            "fields": {"api_key": f"sk-{role}-secret-0000000000001"},
        },
    )
    assert created.status_code == 201
    assert created.json()["created_by"] == str(user.id)

    listed = await api.client.get(USER_URL)
    assert listed.json()["total"] == 1


async def test_one_user_cannot_see_or_touch_anothers_credential(api) -> None:
    api.set_user(make_user(USER_A, "viewer"))
    created = await api.client.post(USER_URL, json=_user_payload())
    assert created.status_code == 201
    credential_id = created.json()["id"]

    api.set_user(make_user(USER_B, "accountant"))
    assert (await api.client.get(USER_URL)).json()["total"] == 0
    assert (await api.client.get(USER_AUDIT_URL)).json()["total"] == 0

    rotate = await api.client.put(
        f"{USER_URL}/{credential_id}", json={"fields": {"api_key": "sk-other-user"}}
    )
    assert rotate.status_code == 404
    assert rotate.json()["detail"]["type"] == "credential_not_found"
    assert_no_secret(rotate, "sk-other-user")

    delete = await api.client.delete(f"{USER_URL}/{credential_id}")
    assert delete.status_code == 404

    # The failed attempts changed nothing and were not audited.
    assert await api.audit_count_for(uuid.UUID(credential_id)) == 1

    api.set_user(make_user(USER_A, "viewer"))
    assert (await api.client.get(USER_URL)).json()["total"] == 1
    resolved = await api.resolve("llm.deepseek", user_id=USER_A)
    assert resolved is not None
    assert resolved.fields["api_key"] == SECRET


# ---------------------------------------------------------------------------
# Entity-scope lifecycle and RBAC
# ---------------------------------------------------------------------------


async def test_entity_routes_are_owner_admin_only(api, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")

    # An owner creates the key the refused writes below target, so the 403 is
    # proved on a real, active credential rather than an id that could 404.
    api.set_user(make_user(OWNER, "owner"))
    seeded = await api.client.post(
        ENTITY_URL,
        headers=entity_headers(ENTITY_A),
        json={
            "provider_id": "payments.stripe",
            "fields": {"secret_key": SECRET_ENTITY},
        },
    )
    assert seeded.status_code == 201
    credential_id = seeded.json()["id"]

    for role in ("viewer", "accountant"):
        api.set_user(make_user(uuid.uuid4(), role))
        listed = await api.client.get(ENTITY_URL, headers=entity_headers(ENTITY_A))
        assert listed.status_code == 403, role
        denied_create = await api.client.post(
            ENTITY_URL,
            headers=entity_headers(ENTITY_A),
            json={
                "provider_id": "payments.stripe",
                "fields": {"secret_key": SECRET_ENTITY},
            },
        )
        assert denied_create.status_code == 403, role
        assert_no_secret(denied_create, SECRET_ENTITY)

        denied_rotate = await api.client.put(
            f"{ENTITY_URL}/{credential_id}",
            headers=entity_headers(ENTITY_A),
            json={"fields": {"secret_key": SECRET_ENTITY_ROTATED}},
        )
        assert denied_rotate.status_code == 403, role
        assert_no_secret(denied_rotate, SECRET_ENTITY, SECRET_ENTITY_ROTATED)

        denied_revoke = await api.client.delete(
            f"{ENTITY_URL}/{credential_id}", headers=entity_headers(ENTITY_A)
        )
        assert denied_revoke.status_code == 403, role

        denied_audit = await api.client.get(
            ENTITY_AUDIT_URL, headers=entity_headers(ENTITY_A)
        )
        assert denied_audit.status_code == 403, role

    for role, user_id in (("owner", OWNER), ("admin", ADMIN_ID)):
        api.set_user(make_user(user_id, role))
        listed = await api.client.get(ENTITY_URL, headers=entity_headers(ENTITY_A))
        assert listed.status_code == 200, role
        assert listed.json()["total"] == 1

    # The refused rotate and revoke changed nothing: the seeded secret still
    # resolves and the row is still active.
    api.set_user(make_user(OWNER, "owner"))
    active = await api.resolve("payments.stripe", entity_id=ENTITY_A)
    assert active is not None
    assert active.fields == {"secret_key": SECRET_ENTITY}


@pytest.mark.parametrize(("role", "user_id"), [("owner", OWNER), ("admin", ADMIN_ID)])
async def test_entity_create_rotate_revoke_succeed_for_owner_and_admin(
    api, monkeypatch: pytest.MonkeyPatch, role: str, user_id: uuid.UUID
) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    api.set_user(make_user(user_id, role))

    created = await api.client.post(
        ENTITY_URL,
        headers=entity_headers(ENTITY_A),
        json={"provider_id": "payments.stripe", "fields": {"secret_key": SECRET_ENTITY}},
    )
    assert created.status_code == 201, role
    credential_id = created.json()["id"]

    rotated = await api.client.put(
        f"{ENTITY_URL}/{credential_id}",
        headers=entity_headers(ENTITY_A),
        json={"fields": {"secret_key": SECRET_ENTITY_ROTATED}},
    )
    assert rotated.status_code == 200, role
    assert rotated.json()["status"] == "active"
    assert rotated.json()["rotated_at"] is not None

    resolved = await api.resolve("payments.stripe", entity_id=ENTITY_A)
    assert resolved is not None
    assert resolved.fields == {"secret_key": SECRET_ENTITY_ROTATED}

    revoked = await api.client.delete(
        f"{ENTITY_URL}/{credential_id}", headers=entity_headers(ENTITY_A)
    )
    assert revoked.status_code == 200, role
    assert revoked.json()["status"] == "revoked"

    assert_no_secret(created, SECRET_ENTITY)
    assert_no_secret(rotated, SECRET_ENTITY, SECRET_ENTITY_ROTATED)
    assert_no_secret(revoked, SECRET_ENTITY, SECRET_ENTITY_ROTATED)


async def test_entity_credential_lifecycle_is_metadata_only(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    api.set_user(make_user(OWNER, "owner"))

    created = await api.client.post(
        ENTITY_URL,
        headers=entity_headers(ENTITY_A),
        json={
            "provider_id": "payments.stripe",
            "fields": {"secret_key": SECRET_ENTITY},
        },
    )
    assert created.status_code == 201
    meta = created.json()
    _assert_metadata_shape(meta)
    assert meta["scope_type"] == "entity"
    assert meta["category"] == "payments"
    assert meta["name"] == "default"
    assert meta["field_names"] == ["secret_key"]
    assert meta["created_by"] == str(OWNER)
    assert_no_secret(created, SECRET_ENTITY)

    credential_id = uuid.UUID(meta["id"])
    row = await api.credential_row(credential_id, entity_id=ENTITY_A)
    assert row is not None
    assert row.entity_id == ENTITY_A
    assert row.user_id is None
    assert SECRET_ENTITY.encode() not in row.ciphertext

    listed = await api.client.get(ENTITY_URL, headers=entity_headers(ENTITY_A))
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert_no_secret(listed, SECRET_ENTITY)

    rotated = await api.client.put(
        f"{ENTITY_URL}/{credential_id}",
        headers=entity_headers(ENTITY_A),
        json={"fields": {"secret_key": SECRET_ENTITY_ROTATED}},
    )
    assert rotated.status_code == 200
    assert rotated.json()["fingerprint"] != meta["fingerprint"]
    assert_no_secret(rotated, SECRET_ENTITY, SECRET_ENTITY_ROTATED)

    resolved = await api.resolve("payments.stripe", entity_id=ENTITY_A)
    assert resolved is not None
    assert resolved.fields == {"secret_key": SECRET_ENTITY_ROTATED}

    revoked = await api.client.delete(
        f"{ENTITY_URL}/{credential_id}", headers=entity_headers(ENTITY_A)
    )
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"

    again = await api.client.delete(
        f"{ENTITY_URL}/{credential_id}", headers=entity_headers(ENTITY_A)
    )
    assert again.status_code == 200
    assert again.json()["status"] == "revoked"
    assert await api.audit_count_for(credential_id) == 3


async def test_entity_routes_work_with_the_scope_switch_off(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handler resolves the entity itself; ``ENTITY_SCOPE_MODE`` is not it."""
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "off")
    api.set_user(make_user(OWNER, "owner"))

    created = await api.client.post(
        ENTITY_URL,
        headers=entity_headers(ENTITY_A),
        json={"provider_id": "payments.stripe", "fields": {"secret_key": SECRET_ENTITY}},
    )
    assert created.status_code == 201
    credential_id = uuid.UUID(created.json()["id"])

    listed = await api.client.get(ENTITY_URL, headers=entity_headers(ENTITY_A))
    assert listed.status_code == 200
    assert listed.json()["total"] == 1

    rotated = await api.client.put(
        f"{ENTITY_URL}/{credential_id}",
        headers=entity_headers(ENTITY_A),
        json={"fields": {"secret_key": SECRET_ENTITY_ROTATED}},
    )
    assert rotated.status_code == 200
    assert_no_secret(rotated, SECRET_ENTITY, SECRET_ENTITY_ROTATED)


async def test_user_and_entity_lists_do_not_mix(api) -> None:
    api.set_user(make_user(OWNER, "owner"))

    user_key = await api.client.post(USER_URL, json=_user_payload())
    assert user_key.status_code == 201
    entity_key = await api.client.post(
        ENTITY_URL,
        headers=entity_headers(ENTITY_A),
        json={"provider_id": "payments.stripe", "fields": {"secret_key": SECRET_ENTITY}},
    )
    assert entity_key.status_code == 201

    mine = await api.client.get(USER_URL)
    assert mine.json()["total"] == 1
    assert mine.json()["credentials"][0]["id"] == user_key.json()["id"]

    company = await api.client.get(ENTITY_URL, headers=entity_headers(ENTITY_A))
    assert company.json()["total"] == 1
    assert company.json()["credentials"][0]["id"] == entity_key.json()["id"]


async def test_entity_can_be_selected_by_query_parameter(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    api.set_user(make_user(OWNER, "owner"))

    created = await api.client.post(
        ENTITY_URL,
        params={"entity_id": str(ENTITY_A)},
        json={
            "provider_id": "ecommerce.gumroad",
            "fields": {"access_token": SECRET_ENTITY},
        },
    )
    assert created.status_code == 201

    listed = await api.client.get(ENTITY_URL, params={"entity_id": str(ENTITY_A)})
    assert listed.status_code == 200
    assert listed.json()["total"] == 1


async def test_entity_routes_refuse_a_missing_signal_with_the_switch_off(api) -> None:
    """The handler resolves the entity itself; it does not depend on the mode."""
    api.set_user(make_user(OWNER, "owner"))

    response = await api.client.post(
        ENTITY_URL,
        json={"provider_id": "payments.stripe", "fields": {"secret_key": SECRET_ENTITY}},
    )
    assert response.status_code == 400
    assert "X-Entity-Id" in response.text
    assert_no_secret(response, SECRET_ENTITY)


async def test_entity_routes_refuse_a_missing_signal_in_enforce(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    api.set_user(make_user(OWNER, "owner"))

    response = await api.client.get(ENTITY_URL)
    assert response.status_code == 400
    assert "X-Entity-Id" in response.text


async def test_entity_routes_refuse_conflicting_signals(api) -> None:
    api.set_user(make_user(OWNER, "owner"))

    response = await api.client.get(
        ENTITY_URL,
        headers=entity_headers(ENTITY_A),
        params={"entity_id": str(ENTITY_B)},
    )
    assert response.status_code == 400


async def test_one_entity_cannot_reach_anothers_credential(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    api.set_user(make_user(OWNER, "owner"))

    created = await api.client.post(
        ENTITY_URL,
        headers=entity_headers(ENTITY_A),
        json={"provider_id": "payments.stripe", "fields": {"secret_key": SECRET_ENTITY}},
    )
    assert created.status_code == 201
    credential_id = created.json()["id"]

    # Listing and the audit trail with the other entity's header are empty.
    listed = await api.client.get(ENTITY_URL, headers=entity_headers(ENTITY_B))
    assert listed.status_code == 200
    assert listed.json()["total"] == 0

    audit = await api.client.get(ENTITY_AUDIT_URL, headers=entity_headers(ENTITY_B))
    assert audit.status_code == 200
    assert audit.json()["total"] == 0

    # The other entity's header cannot rotate or revoke A's credential.
    rotate = await api.client.put(
        f"{ENTITY_URL}/{credential_id}",
        headers=entity_headers(ENTITY_B),
        json={"fields": {"secret_key": "sk-other-entity"}},
    )
    assert rotate.status_code == 404
    assert rotate.json()["detail"]["type"] == "credential_not_found"
    assert_no_secret(rotate, "sk-other-entity")

    delete = await api.client.delete(
        f"{ENTITY_URL}/{credential_id}", headers=entity_headers(ENTITY_B)
    )
    assert delete.status_code == 404

    # A's credential is untouched and still active.
    still_there = await api.client.get(ENTITY_URL, headers=entity_headers(ENTITY_A))
    assert still_there.json()["total"] == 1
    resolved = await api.resolve("payments.stripe", entity_id=ENTITY_A)
    assert resolved is not None
    assert resolved.fields["secret_key"] == SECRET_ENTITY


# ---------------------------------------------------------------------------
# Validation, conflicts, vault availability
# ---------------------------------------------------------------------------


async def test_duplicate_active_name_is_a_conflict(api) -> None:
    api.set_user(make_user(USER_A, "owner"))
    first = await api.client.post(USER_URL, json=_user_payload())
    assert first.status_code == 201

    second = await api.client.post(USER_URL, json=_user_payload())
    assert second.status_code == 409
    detail = second.json()["detail"]
    assert detail["type"] == "duplicate_name"
    assert detail["field"] is None
    assert await api.credential_count() == 1
    assert_no_secret(second, SECRET)


async def test_a_revoked_name_may_be_reused(api) -> None:
    """The partial unique index covers active rows only: revoke then re-create."""
    api.set_user(make_user(USER_A, "owner"))
    first = await api.client.post(USER_URL, json=_user_payload())
    credential_id = first.json()["id"]
    assert (await api.client.delete(f"{USER_URL}/{credential_id}")).status_code == 200

    replacement = await api.client.post(USER_URL, json=_user_payload())
    assert replacement.status_code == 201


async def test_unknown_provider_is_422(api) -> None:
    api.set_user(make_user(USER_A, "owner"))
    response = await api.client.post(
        USER_URL,
        json={"provider_id": "llm.missing", "fields": {"api_key": SECRET}},
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == "unknown_provider"
    assert detail["field"] is None
    assert_no_secret(response, SECRET)


async def test_missing_required_field_is_422(api) -> None:
    api.set_user(make_user(USER_A, "owner"))
    response = await api.client.post(
        USER_URL, json={"provider_id": "llm.deepseek", "fields": {}}
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == "required_field"
    assert detail["field"] == "api_key"


async def test_unknown_field_is_422_and_never_echoes_the_secret(api) -> None:
    api.set_user(make_user(USER_A, "owner"))
    response = await api.client.post(
        USER_URL,
        json={
            "provider_id": "llm.deepseek",
            "fields": {"api_key": SECRET, "bogus": "x"},
        },
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == "unknown_field"
    assert detail["field"] == "bogus"
    assert_no_secret(response, SECRET)


async def test_extra_body_key_is_refused(api) -> None:
    """The body may not choose the scope; that is the route's decision."""
    api.set_user(make_user(USER_A, "owner"))
    response = await api.client.post(
        USER_URL, json={**_user_payload(), "scope_type": "user"}
    )
    assert response.status_code == 422
    assert_no_secret(response, SECRET)


async def test_scope_not_allowed_for_a_user_is_422(api) -> None:
    """Payment keys are company-level: a user cannot attach a personal one."""
    api.set_user(make_user(USER_A, "owner"))
    response = await api.client.post(
        USER_URL,
        json={"provider_id": "payments.stripe", "fields": {"secret_key": SECRET}},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["type"] == "scope_not_allowed"


async def test_invalid_credential_id_is_422(api) -> None:
    api.set_user(make_user(USER_A, "owner"))
    response = await api.client.put(
        f"{USER_URL}/not-a-uuid", json={"fields": {"api_key": SECRET}}
    )
    assert response.status_code == 422


async def test_missing_master_key_makes_create_503_but_list_200(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.set_user(make_user(USER_A, "owner"))
    monkeypatch.delenv("CREDENTIALS_MASTER_KEY")

    response = await api.client.post(USER_URL, json=_user_payload())
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["type"] == "vault_unavailable"
    assert_no_secret(response, SECRET)

    # Nothing was stored, and metadata reads do not need the key.
    assert await api.credential_count() == 0
    listed = await api.client.get(USER_URL)
    assert listed.status_code == 200
    assert listed.json()["total"] == 0


async def test_invalid_master_key_makes_create_503(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.set_user(make_user(USER_A, "owner"))
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY", "definitely-not-a-base64-key!!")

    response = await api.client.post(USER_URL, json=_user_payload())
    assert response.status_code == 503
    assert response.json()["detail"]["type"] == "vault_unavailable"
    assert await api.credential_count() == 0


async def test_rotate_returns_503_when_the_vault_is_unavailable(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.set_user(make_user(USER_A, "owner"))
    created = await api.client.post(USER_URL, json=_user_payload())
    assert created.status_code == 201
    credential_id = uuid.UUID(created.json()["id"])

    monkeypatch.delenv("CREDENTIALS_MASTER_KEY")
    response = await api.client.put(
        f"{USER_URL}/{credential_id}", json={"fields": {"api_key": SECRET_ROTATED}}
    )
    assert response.status_code == 503
    assert response.json()["detail"]["type"] == "vault_unavailable"
    assert_no_secret(response, SECRET, SECRET_ROTATED)

    # The stored row was not touched by the refused rotation.
    row = await api.credential_row(credential_id)
    assert row is not None
    assert row.status == "active"
    assert row.fingerprint == created.json()["fingerprint"]


# ---------------------------------------------------------------------------
# Audit trail
# ---------------------------------------------------------------------------


async def _create_rotate_revoke(api) -> uuid.UUID:
    created = await api.client.post(USER_URL, json=_user_payload())
    assert created.status_code == 201
    credential_id = created.json()["id"]

    rotated = await api.client.put(
        f"{USER_URL}/{credential_id}", json={"fields": {"api_key": SECRET_ROTATED}}
    )
    assert rotated.status_code == 200
    revoked = await api.client.delete(f"{USER_URL}/{credential_id}")
    assert revoked.status_code == 200
    return uuid.UUID(credential_id)


async def test_user_audit_is_newest_first_and_carries_no_values(api) -> None:
    api.set_user(make_user(USER_A, "viewer"))
    credential_id = await _create_rotate_revoke(api)

    response = await api.client.get(USER_AUDIT_URL)
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert [entry["action"] for entry in body["entries"]] == [
        "revoked",
        "rotated",
        "created",
    ]

    for entry in body["entries"]:
        assert uuid.UUID(entry["credential_id"]) == credential_id
        assert entry["actor_user_id"] == str(USER_A)
        assert entry["provider_id"] == "llm.deepseek"
        assert entry["scope_type"] == "user"
        assert entry["name"] == "default"
        assert entry["detail"]["field_names"] == ["api_key"]
        assert set(entry) == {
            "id",
            "credential_id",
            "actor_user_id",
            "action",
            "provider_id",
            "scope_type",
            "name",
            "detail",
            "created_at",
        }

    timestamps = [datetime.fromisoformat(e["created_at"]) for e in body["entries"]]
    assert timestamps == sorted(timestamps, reverse=True)

    assert_no_secret(response, SECRET, SECRET_ROTATED)


async def test_user_audit_is_self_only(api) -> None:
    api.set_user(make_user(USER_A, "viewer"))
    await _create_rotate_revoke(api)

    api.set_user(make_user(USER_B, "owner"))
    response = await api.client.get(USER_AUDIT_URL)
    assert response.status_code == 200
    assert response.json()["total"] == 0


async def test_audit_limit_is_bounded(api) -> None:
    api.set_user(make_user(USER_A, "viewer"))
    for limit in (0, 201):
        response = await api.client.get(USER_AUDIT_URL, params={"limit": limit})
        assert response.status_code == 422, limit


async def test_entity_audit_is_owner_admin_only_and_entity_scoped(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")

    api.set_user(make_user(OWNER, "owner"))
    created = await api.client.post(
        ENTITY_URL,
        headers=entity_headers(ENTITY_A),
        json={"provider_id": "payments.stripe", "fields": {"secret_key": SECRET_ENTITY}},
    )
    assert created.status_code == 201

    for role in ("viewer", "accountant"):
        api.set_user(make_user(uuid.uuid4(), role))
        denied = await api.client.get(
            ENTITY_AUDIT_URL, headers=entity_headers(ENTITY_A)
        )
        assert denied.status_code == 403, role

    api.set_user(make_user(OWNER, "owner"))
    scoped = await api.client.get(ENTITY_AUDIT_URL, headers=entity_headers(ENTITY_A))
    assert scoped.status_code == 200
    assert scoped.json()["total"] == 1
    assert scoped.json()["entries"][0]["action"] == "created"
    assert scoped.json()["entries"][0]["scope_type"] == "entity"
    assert scoped.json()["entries"][0]["actor_user_id"] == str(OWNER)
    assert_no_secret(scoped, SECRET_ENTITY)

    other = await api.client.get(ENTITY_AUDIT_URL, headers=entity_headers(ENTITY_B))
    assert other.status_code == 200
    assert other.json()["total"] == 0


async def test_a_viewer_may_read_the_catalog_but_not_company_keys(api) -> None:
    api.set_user(make_user(VIEWER_ID, "viewer"))

    assert (await api.client.get(PROVIDERS_URL)).status_code == 200

    listed = await api.client.get(ENTITY_URL, headers=entity_headers(ENTITY_A))
    assert listed.status_code == 403

    audit = await api.client.get(ENTITY_AUDIT_URL, headers=entity_headers(ENTITY_A))
    assert audit.status_code == 403
