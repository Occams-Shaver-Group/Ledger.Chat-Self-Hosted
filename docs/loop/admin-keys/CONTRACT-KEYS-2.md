# CONTRACT-KEYS-2 — admin credential API

Loop: loop-director. Feature: admin credential vault, iteration 2 of 5.
Branch: `cloud-main`. Repository: `/Users/johnpellew/agentic-accounting-v3`.
Read `docs/loop/admin-keys/PLAN.md` and `CONTRACT-KEYS-1.md` first. F1 is committed
(`33cdae1`): the model, migration 065, cipher, catalog and service exist and pass 70
targeted tests. This iteration exposes them over HTTP. No UI and no runtime LLM wiring.

## Goal

Add an authenticated admin API under `/api/v1/admin/credentials`: a provider catalog,
self-service user-key CRUD, owner/admin company-key CRUD, and audit reads. Secrets are
write-only; every response is metadata only. RBAC and entity scoping are enforced by the
existing `PermissionRoute`/`@isolated`/`require_role` machinery, and the golden route
manifest and its tenancy guards move with the new routes.

## Boundaries

Allowed to create:

- `api/src/validators/credential.py`
- `api/src/routes/credentials.py`
- `api/tests/unit/test_credentials_routes.py`
- optionally `api/tests/unit/credential_api_support.py` (shared SQLite fixture/helpers)

Allowed to modify:

- `api/src/index.py` (import the router and `include_router(..., dependencies=_AUTH)`)
- `api/src/middleware/auth.py` (add exactly one `MODULE_PERMISSIONS` row: `"credentials":
  {"read": "viewer", "write": "viewer"}`. The entity routes enforce owner/admin in the
  handler; the user routes are self-only in the service.)
- `api/src/services/credential_service.py` (add `CredentialAuditEntry` and
  `list_audit_entries`; do not change F1 behaviour)
- `api/tests/fixtures/route_manifest.json` (regenerate from the tree)
- `api/tests/test_tenancy_manifest.py` (add the `credentials` TAXONOMY row and three
  override entries; exact values below)
- `api/tests/test_tenancy_context.py` (move the hardcoded entity-scoped route count
  139 -> 144 and update its docstring)
- `api/tests/test_tenancy_adversarial_matrix.py` (move 138 -> 143, 26 -> 32, 164 -> 175
  and update the docstring)
- `api/tests/test_tenancy_permissions.py` (move `len(declared) == 29` -> `30`)
- `scripts/gen_mcp_docs.py` (only the pinned OpenAPI counts: `API_OPERATIONS`
  164 -> 175, `API_PATHS` 135 -> 142)
- `MCP_DOCUMENTATION.md` (regenerate from the script; only the "At a glance" count line
  should change)

**MCP count amendment (after the first verification round).** The 11 new routes make the
live OpenAPI 175 operations over 142 paths. `api/tests/unit/test_mcp_surface.py` pins those
numbers through `scripts/gen_mcp_docs.py`; leaving the script untouched makes the
zero-new-failure DoD unsatisfiable. Update exactly those two constants and regenerate the
documentation with `api/.venv/bin/python scripts/gen_mcp_docs.py --write`. Do not change
the test, hide routes from OpenAPI, or edit any other generated line.

Must NOT modify:

- `api/src/models/*`, `api/src/services/credential_cipher.py`,
  `api/src/services/credential_catalog.py`, migration 065
- `api/src/services/llm_config.py`, `llm_router.py`, `orchestrator.py`, `llm_vault.py`
- `chat-ui/*`, `docs/loop/admin-keys/PLAN.md`, this contract
- any other route, validator, middleware, model, or migration
- any tenancy test other than the four named above; and in those, only the constants
  and docstrings named above. Do not delete, skip, rename, or weaken an assertion.

## API surface

Router prefix `/api/v1/admin/credentials`, `route_class=PermissionRoute`, included with
`dependencies=_AUTH`.

```
GET    /providers                         list_providers
GET    /user                              list_user_credentials
POST   /user                              create_user_credential
PUT    /user/{credential_id}              rotate_user_credential
DELETE /user/{credential_id}              revoke_user_credential
GET    /entity                            list_entity_credentials
POST   /entity                            create_entity_credential
PUT    /entity/{credential_id}            rotate_entity_credential
DELETE /entity/{credential_id}            revoke_entity_credential
GET    /audit/user                        list_user_audit
GET    /audit/entity                      list_entity_audit
```

Isolation declarations:

- `/providers`, all `/user*`, and `/audit/user`:
  `@isolated(auth="authenticated", scope="self", module="credentials", access="read|write")`.
  Any authenticated role may use them; the service scopes every query to the caller's
  `user_id`.
- `/entity*` and `/audit/entity`:
  `@isolated(auth="authenticated", scope="entity:required", module="credentials",
  access="read|write")` and `current_user: User = Depends(require_role("owner","admin"))`.
- GET is `access="read"`; POST/PUT/DELETE are `access="write"`.

Entity id: the handler takes `request: Request` and calls
`resolve_entity_id(request, required=True)` from `src.tenancy.context`. It accepts
`X-Entity-Id` (preferred) or `?entity_id=`, rejects ambiguous signals with 400, and does
not rely on `ENTITY_SCOPE_MODE` being armed. Use the returned UUID as `owner_id`.

Status codes: 201 create; 200 read/rotate/revoke; 401 unauthenticated; 403 wrong role
(entity routes); 404 unknown id or another owner's id; 409 active duplicate name; 422
validation; 503 vault unavailable (missing/invalid master key). `DELETE` is idempotent:
an already revoked row returns 200 with its metadata.

Error mapping: catch `CredentialError` and raise
`HTTPException(status_code=exc.status_code, detail={"type": exc.code, "message":
<safe text>, "field": exc.field})`. The message may name the provider/field/name but
never a field value, ciphertext, nonce or key. Do not catch and re-raise a 500 for a
known service error.

## Requests and responses (`src/validators/credential.py`)

Pydantic v2. Request models `model_config = ConfigDict(extra="forbid")`.

```python
class CredentialCreateRequest(BaseModel):
    provider_id: str = Field(min_length=1, max_length=64)
    name: str = Field(default="default", max_length=100)
    fields: dict[str, str] = Field(default_factory=dict)

class CredentialRotateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    fields: dict[str, str]
```

Responses (never include `ciphertext`, `nonce`, `fields`, or any secret):

```python
class CredentialMetadataResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    provider_id: str
    category: str
    scope_type: str
    name: str
    fingerprint: str
    field_names: list[str]
    status: str
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    rotated_at: datetime | None
    last_used_at: datetime | None

class CredentialListResponse(BaseModel):
    credentials: list[CredentialMetadataResponse]
    total: int

class ProviderFieldResponse(BaseModel):
    name: str
    label: str
    required: bool
    secret: bool
    help: str

class ProviderResponse(BaseModel):
    id: str
    label: str
    category: str
    scopes: list[str]
    fields: list[ProviderFieldResponse]
    env_fallback: str | None
    docs_url: str

class ProviderListResponse(BaseModel):
    providers: list[ProviderResponse]

class AuditEntryResponse(BaseModel):
    id: uuid.UUID
    credential_id: uuid.UUID | None
    actor_user_id: uuid.UUID | None
    action: str
    provider_id: str
    scope_type: str
    name: str
    detail: dict[str, Any]
    created_at: datetime

class AuditListResponse(BaseModel):
    entries: list[AuditEntryResponse]
    total: int
```

`ProviderListResponse` is built from the existing
`credential_catalog.provider_rows()`; confirm that function already returns a JSON-safe
catalog (it did in F1). Do not expose env *values*; `env_fallback` is only the variable
name or `None`.

## Audit service extension

In `src/services/credential_service.py` add:

```python
@dataclass(frozen=True)
class CredentialAuditEntry:
    id: uuid.UUID
    credential_id: uuid.UUID | None
    actor_user_id: uuid.UUID | None
    action: str
    provider_id: str
    scope_type: str
    name: str
    detail: dict[str, Any]
    created_at: datetime

async def list_audit_entries(
    db: AsyncSession,
    *,
    scope_type: ScopeType,
    owner_id: uuid.UUID,
    limit: int = 50,
) -> list[CredentialAuditEntry]: ...
```

- Join `IntegrationCredentialAudit` to `IntegrationCredential` on
  `credential_id == id`; filter `IntegrationCredential.scope_type == scope_type` and the
  owner column (`user_id` / `entity_id`) to `owner_id`; order newest first; limit.
- Select the audit row only; do **not** select the credential row (that would load
  ciphertext into memory unnecessarily). The join is for ownership filtering.
- Return audit detail as stored (field names only); never add a value.
- Validate `scope_type`; limit is clamped by the route (`Query(50, ge=1, le=200)`).

## Tests (`tests/unit/test_credentials_routes.py`)

Use the ASGI app (`src.index.app`) with dependency overrides for `get_db` and
`get_current_user`, an in-memory SQLite schema (minimal `users`, `entities`,
`integration_credentials`, `integration_credential_audit`), and a complete
`CREDENTIALS_MASTER_KEY`. `pytest-asyncio` is in auto mode; use
`.venv/bin/python -m pytest`. Set `ENTITY_SCOPE_MODE=enforce` for entity tests so the
binding is exercised; the handler still resolves the entity itself.

Cover at least:

1. `GET /providers` with auth returns 8 providers, the expected ids/scopes, and no field
   values. Without auth -> 401.
2. user create/list/rotate/revoke: 201/200/200/200; every response body has no secret
   string; the DB row is ciphertext. Rotate is a full replacement (old secret no longer
   resolves via the service; new one does).
3. user isolation: user A creates; user B lists empty and gets 404 rotating/revoking A's
   id. Any authenticated role can manage its own key.
4. entity create/list/rotate/revoke: viewer and accountant -> 403; owner/admin -> success;
   missing entity signal -> 400; a second entity's id cannot list or rotate the first's
   credential (404/empty).
5. duplicate active name -> 409; unknown provider -> 422; missing required field -> 422;
   unknown field -> 422; bad body key (`scope_type` in body) -> 422.
6. missing/invalid `CREDENTIALS_MASTER_KEY` -> 503 on create/rotate; list still 200.
7. audit: after create/rotate/revoke, `GET /audit/user` returns 3 entries with actions
   and no field values; `GET /audit/entity` is owner/admin only; cross-entity audit is
   scoped.
8. `GET /providers` is available to a viewer; entity routes are not.
9. Every response containing metadata is checked for the test secret substring; a
   helper `assert_no_secret(response, secret)` is a good idea.
10. The revoke response is idempotent (second DELETE 200, no duplicate audit row).

Do not use a network. Do not assert on ordering that the contract does not promise,
except audit newest-first.

## Golden manifest and tenancy guard updates (exact)

After the routes exist:

1. `api/src/middleware/auth.py`: add
   `"credentials": {"read": "viewer", "write": "viewer"},` to `MODULE_PERMISSIONS`.
2. `api/tests/test_tenancy_manifest.py`:
   - add `"credentials": ("self", "authenticated"),` to `TAXONOMY`;
   - add these `TAXONOMY_OVERRIDES` entries:
     ```python
     ("credentials", "/api/v1/admin/credentials/entity"): ("entity:required", "authenticated"),
     ("credentials", "/api/v1/admin/credentials/entity/{credential_id}"): ("entity:required", "authenticated"),
     ("credentials", "/api/v1/admin/credentials/audit/entity"): ("entity:required", "authenticated"),
     ```
3. Regenerate the golden manifest:
   `cd api && .venv/bin/python scripts/isolation_manifest.py --write --manifest tests/fixtures/route_manifest.json`
   Then `--check` must pass.
4. `api/tests/test_tenancy_context.py`: `len(scoped) == 139` -> `144`; update the
   docstring to say five new credential entity routes moved it 139 -> 144.
5. `api/tests/test_tenancy_adversarial_matrix.py`: `138 -> 143`, `26 -> 32`,
   `164 -> 175`; update the docstring to name the five new entity routes.
6. `api/tests/test_tenancy_permissions.py`: `len(declared) == 29` -> `30`; the
   `credentials` matrix row is the new module.

If the generator count differs from these numbers, stop and report it as a contract
defect rather than inventing a different number. The numbers assume the 11 routes above:
5 entity (`GET/POST /entity`, `PUT/DELETE /entity/{id}`, `GET /audit/entity`) and 6
non-entity (`GET /providers`, 4 user routes, `GET /audit/user`).

## Verification commands

```bash
cd api
.venv/bin/python -m pytest tests/unit/test_credentials_routes.py -q
.venv/bin/python -m pytest tests/test_tenancy_manifest.py tests/test_tenancy_context.py \
  tests/test_tenancy_adversarial_matrix.py tests/test_tenancy_permissions.py -q
.venv/bin/python scripts/isolation_manifest.py --check --manifest tests/fixtures/route_manifest.json
.venv/bin/python -m pytest -q                 # full suite
.venv/bin/python -m alembic heads             # still 065
```

Baseline: **4059 passed / 27 failed / 50 skipped** on `cloud-main` at F1 commit
`33cdae1`. The 27 are pre-existing environment failures; zero new failures is the bar.
The verifier runs the full suite independently.

## Definition of done

- All 11 routes exist with the exact isolation declarations and RBAC.
- No secret in any response, error, log, or audit row; no read-back path.
- User routes are self-only; entity routes are owner/admin and entity-scoped.
- Golden manifest regenerated and `--check` passes; the four tenancy guard counts move
  exactly as above.
- Full suite has zero new failures; targeted API tests pass.
- No forbidden file changed; F1 model/cipher/catalog/migration untouched.

## Report schema (Generator)

```json
{
  "files_created": ["..."],
  "files_modified": ["..."],
  "tests_written": ["..."],
  "tests_passing": 0,
  "full_suite": {"passed": 0, "failed": 0, "new_failures": []},
  "manifest_check": "pass|fail",
  "alembic_head": "065",
  "known_limitations": ["..."],
  "summary": "..."
}
```
