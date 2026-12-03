# CONTRACT-KEYS-1 — credential store core

Loop: loop-director. Feature: admin credential vault, iteration 1 of 5.
Branch: `cloud-main`. Repository: `/Users/johnpellew/agentic-accounting-v3`.
This contract is self-contained. Read `docs/loop/admin-keys/PLAN.md` for the full design.

## Goal

Implement the encrypted-at-rest credential store: one model module, one Alembic
migration, an AES-256-GCM cipher, a provider catalog, and a service that creates,
lists, rotates, revokes and resolves credentials with strict scope ownership. No HTTP
routes, no UI, no `llm_config` changes in this iteration.

## Boundaries

Allowed to create:

- `api/src/models/credential.py`
- `api/src/services/credential_cipher.py`
- `api/src/services/credential_catalog.py`
- `api/src/services/credential_service.py`
- `api/alembic/versions/065_integration_credentials.py`
- `api/tests/unit/test_credential_cipher.py`
- `api/tests/unit/test_credential_catalog.py`
- `api/tests/unit/test_credential_service.py`
- optionally `api/tests/unit/test_migration_065_integration_credentials.py`

Allowed to modify:

- `api/src/models/__init__.py` (export the two new models)
- `api/src/services/__init__.py` only if it already exports services (do not invent an
  export convention)
- `api/tests/test_tenancy_fanout.py`
- `api/tests/test_tenancy_scope.py`
- `api/tests/test_tenancy_inventory.py`
- `api/tests/test_tenancy_adversarial_matrix.py`

The four tenancy guard files are a **contract amendment** after the first verification
round. They hard-code the pre-F1 tree (Alembic head `064`, 34 `entity_id` models, 34
entity-scoped classes, nine unscoped tables). Every prior model/migration slice in this
repository moved these same guards; the repo convention is explicit in
`test_migration_057_is_the_head`'s docstring. Update **only** the guard constants:

- head `064` -> `065`, add `065` to the revision set, add `064` to the parents chain and
  assert `065` is not a parent;
- `34` -> `35` for the entity-scoped/`entity_id` counts;
- add `integration_credential_audit` to the unscoped table set (it belongs to the
  credential that is scoped and has no entity column of its own).

Do not weaken, delete, rename or skip any assertion; do not change any route, model or
migration to make a guard pass.

Must NOT modify:

- `api/src/index.py`, `api/src/routes/*`, `api/src/validators/*`
- `api/src/middleware/*` (do not add the `credentials` permission row yet)
- `api/src/services/llm_config.py`, `llm_router.py`, `orchestrator.py`, `llm_vault.py`
- `chat-ui/*`
- `api/pyproject.toml` (`cryptography` is already a dependency)
- existing migrations 001-064
- `docs/loop/admin-keys/PLAN.md` or this contract

Do not add network calls. Do not add a database dependency beyond SQLAlchemy.

## Interfaces

### `api/src/models/credential.py`

Two SQLAlchemy 2.x models, both on `src.config.database.Base`.

`IntegrationCredential` (`__tablename__ = "integration_credentials"`):

- `id: UUID` PK, `default=uuid.uuid4` (no server default; AAD needs it before insert)
- `provider_id: str(64)`, not null
- `category: str(32)`, not null
- `scope_type: str(16)`, not null
- `user_id: UUID | None`, FK `users.id` `ondelete="CASCADE"`
- `entity_id: UUID | None`, FK `entities.id` `ondelete="CASCADE"`
- `name: str(100)`, not null, default `"default"`
- `ciphertext: bytes`, `LargeBinary`, not null
- `nonce: bytes`, `LargeBinary(12)`, not null
- `key_version: str(32)`, not null
- `fingerprint: str(32)`, not null
- `field_names: list[str]`, `JSON`, not null
- `status: str(16)`, not null, default `"active"`
- `created_by: UUID | None`, FK `users.id` `ondelete="SET NULL"`
- `created_at: datetime`, `DateTime(timezone=True)`, server default `now()`
- `updated_at: datetime`, server default `now()`, `onupdate=...`
- `rotated_at: datetime | None`
- `last_used_at: datetime | None`

Table args:

- check `scope_type IN ('user','entity')`
- check `status IN ('active','revoked')`
- check exactly one owner:
  `(scope_type='user' AND user_id IS NOT NULL AND entity_id IS NULL) OR
   (scope_type='entity' AND entity_id IS NOT NULL AND user_id IS NULL)`
- partial unique indexes (both Postgres and SQLite `WHERE` clauses for tests):
  - `(provider_id, user_id, name)` where `scope_type='user' AND status='active'`
  - `(provider_id, entity_id, name)` where `scope_type='entity' AND status='active'`
- non-unique indexes `(user_id, provider_id)` and `(entity_id, provider_id)`
- `__repr__` may include id/provider/scope/name; must not include ciphertext, nonce,
  fingerprint or fields.

`IntegrationCredentialAudit` (`__tablename__ = "integration_credential_audit"`):

- `id: UUID` PK default `uuid.uuid4`
- `credential_id: UUID | None`, FK `integration_credentials.id` `ondelete="RESTRICT"`
  (nullable so a future hard-delete migration does not break; the service never deletes)
- `actor_user_id: UUID | None`, FK `users.id` `ondelete="SET NULL"`
- `action: str(16)`, not null (`created|rotated|revoked`)
- `provider_id: str(64)`, not null
- `scope_type: str(16)`, not null
- `name: str(100)`, not null
- `detail: dict`, `JSON`, not null, default `{}`
- `created_at: datetime`, server default `now()`
- check `action IN ('created','rotated','revoked')`
- `__repr__` must not include `detail` values (there are none, but keep it thin).

### `api/src/services/credential_cipher.py`

```python
class CredentialCipherError(Exception): ...
class CredentialCipherUnavailable(CredentialCipherError): ...   # missing/bad env key
class CredentialKeyVersionUnavailable(CredentialCipherUnavailable): ...
class CredentialDecryptionError(CredentialCipherError): ...     # tamper/AAD mismatch

@dataclass(frozen=True)
class EncryptedSecret:
    ciphertext: bytes
    nonce: bytes
    key_version: str
    fingerprint: str
    field_names: tuple[str, ...]

def generate_master_key() -> str: ...   # base64 of 32 random bytes

class CredentialCipher:
    def __init__(self, key: bytes, key_version: str = "v1") -> None: ...
    @classmethod
    def from_env(cls) -> "CredentialCipher": ...
    def encrypt(
        self,
        fields: Mapping[str, str],
        *,
        credential_id: uuid.UUID,
        provider_id: str,
        scope_type: str,
        owner_id: uuid.UUID,
    ) -> EncryptedSecret: ...
    def decrypt(
        self,
        *,
        ciphertext: bytes,
        nonce: bytes,
        key_version: str,
        credential_id: uuid.UUID,
        provider_id: str,
        scope_type: str,
        owner_id: uuid.UUID,
    ) -> dict[str, str]: ...
```

Behavior:

- AES-256-GCM; 12-byte random nonce per `encrypt`; 32-byte key required.
- `from_env` reads `CREDENTIALS_MASTER_KEY` (base64, standard alphabet, whitespace
  stripped) and `CREDENTIALS_MASTER_KEY_ID` (default `v1`). Missing, empty, non-base64,
  or not 32 bytes => `CredentialCipherUnavailable` with a stable reason; never a
  default key and never plaintext.
- Plaintext: `json.dumps(dict(fields), sort_keys=True, separators=(",", ":"))`
  encoded UTF-8. Reject non-string values and empty field names.
- AAD: canonical JSON of `{credential_id, provider_id, scope_type, owner_id,
  key_version}` with the same `sort_keys`/compact separators; UUIDs as `str`.
- `fingerprint = hashlib.sha256(plaintext).hexdigest()[:16]`; `field_names` sorted.
- `decrypt` checks `key_version == self.key_version` first
  (`CredentialKeyVersionUnavailable`), then AESGCM; any `InvalidTag` =>
  `CredentialDecryptionError("authentication_failed")`. Never include ciphertext,
  nonce, key, or plaintext in an error message.
- The class is testable with a raw key; tests must not depend on the process env.

### `api/src/services/credential_catalog.py`

```python
@dataclass(frozen=True)
class CredentialField:
    name: str
    label: str
    required: bool = True
    secret: bool = True
    help: str = ""

@dataclass(frozen=True)
class ProviderSpec:
    id: str
    label: str
    category: str           # "llm" | "payments" | "ecommerce"
    scopes: tuple[str, ...] # subset of ("user","entity")
    fields: tuple[CredentialField, ...]
    env_fallback: str | None = None
    docs_url: str = ""

PROVIDERS: dict[str, ProviderSpec]
PROVIDER_ORDER: tuple[str, ...]
PROVIDER_CATEGORIES: tuple[str, ...] = ("llm", "payments", "ecommerce")

class CredentialValidationError(ValueError): ...  # stable .code, .field
class UnknownProvider(CredentialValidationError): ...

def get_provider(provider_id: str) -> ProviderSpec: ...
def provider_rows() -> list[dict]: ...   # JSON-safe catalog for a future GET
def validate_fields(provider: ProviderSpec, fields: Mapping[str, object]) -> dict[str, str]: ...
def allowed_scopes(provider: ProviderSpec) -> tuple[str, ...]: ...
```

Catalog entries (exact ids/fields/scopes):

| id | label | category | scopes | required fields | optional fields | env_fallback |
|---|---|---|---|---|---|---|
| `llm.deepseek` | DeepSeek | llm | user, entity | `api_key` | `base_url` | `LLM_API_KEY` |
| `llm.jev` | JEV | llm | user, entity | `api_key` | `base_url` | `JEV_API_KEY` |
| `payments.stripe` | Stripe | payments | entity | `secret_key` | `webhook_secret` | None |
| `payments.paddle` | Paddle | payments | entity | `api_key` | `webhook_secret` | None |
| `payments.lemonsqueezy` | Lemon Squeezy | payments | entity | `api_key` | `webhook_secret` | None |
| `ecommerce.whop` | Whop | ecommerce | entity | `api_key` | `company_id`, `webhook_secret` | None |
| `ecommerce.gumroad` | Gumroad | ecommerce | entity | `access_token` | — | None |
| `ecommerce.kajabi` | Kajabi | ecommerce | entity | `api_key` | `webhook_secret` | None |

`validate_fields`:

- provider unknown -> `UnknownProvider("unknown_provider")`.
- field not in the spec -> `CredentialValidationError("unknown_field", field=name)`.
- required missing/empty/whitespace -> `...("required_field", field=name)`.
- non-string value -> `...("invalid_type", field=name)`.
- each value max 4096 chars; total plaintext max 16384 bytes -> `...("too_large")`.
- optional empty string is dropped (not stored); optional non-empty retained.
- return a new dict with exactly the known keys, preserving secret values verbatim
  (do not strip secrets; strip only the outer `name`, not field values).
- never put a field value in the exception message.

### `api/src/services/credential_service.py`

```python
ScopeType = Literal["user", "entity"]

@dataclass(frozen=True)
class CredentialMetadata:
    id: uuid.UUID
    provider_id: str
    category: str
    scope_type: str
    name: str
    fingerprint: str
    field_names: tuple[str, ...]
    status: str
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    rotated_at: datetime | None
    last_used_at: datetime | None

@dataclass(frozen=True)
class ResolvedCredential:
    credential_id: uuid.UUID
    provider_id: str
    scope_type: str
    name: str
    fields: dict[str, str]
    source: str   # "user" | "entity"

class CredentialError(Exception):
    status_code: int
    code: str
class CredentialValidationError(CredentialError): ...   # 422
class CredentialNotFound(CredentialError): ...          # 404
class CredentialConflict(CredentialError): ...          # 409
class CredentialForbidden(CredentialError): ...         # 403
class CredentialUnavailable(CredentialError): ...       # 503

async def create_credential(
    db: AsyncSession,
    *,
    provider_id: str,
    scope_type: ScopeType,
    owner_id: uuid.UUID,
    name: str = "default",
    fields: Mapping[str, str],
    actor_id: uuid.UUID | None,
) -> CredentialMetadata: ...

async def list_credentials(
    db: AsyncSession,
    *,
    scope_type: ScopeType,
    owner_id: uuid.UUID,
    include_revoked: bool = False,
) -> list[CredentialMetadata]: ...

async def rotate_credential(
    db: AsyncSession,
    *,
    credential_id: uuid.UUID,
    scope_type: ScopeType,
    owner_id: uuid.UUID,
    fields: Mapping[str, str],
    actor_id: uuid.UUID | None,
    name: str | None = None,
) -> CredentialMetadata: ...

async def revoke_credential(
    db: AsyncSession,
    *,
    credential_id: uuid.UUID,
    scope_type: ScopeType,
    owner_id: uuid.UUID,
    actor_id: uuid.UUID | None,
) -> CredentialMetadata: ...

async def resolve_credential(
    db: AsyncSession,
    *,
    provider_id: str,
    user_id: uuid.UUID | None = None,
    entity_id: uuid.UUID | None = None,
    name: str = "default",
) -> ResolvedCredential | None: ...
```

Behavior:

- `owner_id` is the `user_id` for `scope_type="user"` and the `entity_id` for
  `scope_type="entity"`. Validate this; never infer the other column.
- Validate the provider exists and the scope is allowed (`user`/`entity`). A provider
  that does not allow the scope is a 422 (`scope_not_allowed`).
- `name`: strip; default `"default"`; non-empty; max 100 chars; reject control chars.
  `create` rejects an active duplicate `(provider, scope, owner, name)` with
  `CredentialConflict("duplicate_name")`; the partial unique index is the backstop
  (catch `IntegrityError`, rollback, raise conflict).
- `create`: generate `id=uuid.uuid4()`, encrypt the validated fields with AAD, insert
  the row, insert audit `created`, commit, return metadata. If the cipher is
  unavailable, raise `CredentialUnavailable("vault_unavailable")` before writing.
- `list`: active-only by default; owner-scoped; ordered by `category, provider_id,
  name`; returns metadata only. Never loads/decrypts ciphertext for a list.
- `rotate`: find an **active** row by id + scope + owner; 404 otherwise (do not disclose
  another owner's id). Validate/re-encrypt all fields; update ciphertext, nonce,
  key_version, fingerprint, field_names, `rotated_at=now`, `updated_at=now`, and
  `name` if supplied. Audit `rotated`. Commit. A rotate is a full replacement, not a
  merge: omitted optional fields are removed.
- `revoke`: find by id + scope + owner; 404 if unknown. Set `status="revoked"` and
  `updated_at`; audit `revoked`; commit; return metadata. Idempotent: an already
  revoked row returns its metadata without a second audit row.
- `resolve`: only active rows. If the provider allows user scope and `user_id` is
  given, look for `(provider, user, name)`; if found, decrypt and return
  `source="user"`. Only if no user row exists, try the entity row when allowed and
  `entity_id` is given; return `source="entity"`. If neither exists, return `None`.
  If a row exists but decryption fails, raise `CredentialUnavailable` (fail closed; do
  not fall through to the next scope). Do not apply env fallback here; F3 owns it.
- Decryption failure messages are generic (`vault_unavailable`); log at warning level
  with the credential id and provider only, never the exception's ciphertext.
- Audit row detail: `{"provider_id": ..., "scope_type": ..., "name": ...,
  "field_names": [...]}`. No field values, no fingerprint, no ciphertext.
- All writes use one transaction; `await db.commit()` on success and `await db.rollback()`
  on an integrity/validation failure that has already touched the session. Do not leave
  the session in a failed state.
- `CredentialMetadata.from_row(row)` must never include `ciphertext`/`nonce`.

## Migration `065_integration_credentials.py`

- `revision = "065"`, `down_revision = "064"` (latest is `064_transaction_mirror_hub.py`).
- Create `integration_credentials` then `integration_credential_audit` with the columns,
  checks, indexes and partial unique indexes above. Use `postgresql.UUID(as_uuid=True)`,
  `sa.LargeBinary`, `sa.JSON`, `sa.DateTime(timezone=True)`, `server_default=sa.text("now()")`.
- FK targets: `users.id`, `entities.id`, `integration_credentials.id`; use
  `ondelete="CASCADE"` / `"SET NULL"` / `"RESTRICT"` exactly as the model says.
- Downgrade drops the audit table then the credential table. No data backfill.
- The migration must be importable and visible to `alembic heads`; do not run
  `alembic upgrade` against a real database in this iteration unless a scratch Postgres
  is already available (not required for F1's unit tests).

## Tests

Use the project venv: `cd api && .venv/bin/python -m pytest ...`.
`pytest-asyncio` is in auto mode. Use SQLite `sqlite+aiosqlite://` with `StaticPool`,
as the existing entity API test does. Set a test master key with `monkeypatch.setenv`
before constructing the cipher. Do not rely on `python` being on PATH.

`test_credential_cipher.py` — at least:

1. round-trip returns the same dict; ciphertext does not contain the plaintext bytes;
   nonce is 12 bytes; key_version is `v1`; fingerprint is stable for the same fields.
2. wrong key fails (`CredentialDecryptionError`).
3. AAD mismatch on provider / scope / owner / credential_id each fails.
4. tampered ciphertext fails; tampered nonce fails.
5. `from_env` missing key raises `CredentialCipherUnavailable`.
6. non-base64 / 31-byte key raises `CredentialCipherUnavailable`.
7. `generate_master_key()` decodes to 32 bytes.
8. decrypt with a different `key_version` raises `CredentialKeyVersionUnavailable`.
9. a secret value never appears in `repr(EncryptedSecret)` or in an error string.

`test_credential_catalog.py` — at least:

1. all eight provider ids exist, in order, with the expected categories/scopes.
2. DeepSeek and JEV allow user+entity; every payment/ecommerce provider is entity-only.
3. unknown provider raises `UnknownProvider`.
4. unknown field, missing required, empty required, non-string, too-large value each
   raise `CredentialValidationError` with the right field/code and no value in the text.
5. optional empty is dropped; optional value retained; required value kept verbatim.
6. `provider_rows()` is JSON-serialisable and contains no field values.

`test_credential_service.py` — at least:

1. create a user credential; return metadata; no ciphertext/nonce/secret in metadata;
   the DB row has ciphertext, and the plaintext bytes are not in it.
2. create an entity credential; list returns it; revoke; default list excludes it;
   include_revoked includes it; recreate the same name after revoke succeeds.
3. duplicate active name raises `CredentialConflict`; the second row is not committed.
4. rotate changes ciphertext/fingerprint and `rotated_at`; `resolve` returns the new
   secret; the old secret no longer resolves.
5. list/rotate/revoke with the wrong owner (user A vs B, entity A vs B) is 404/empty.
6. provider/scope mismatch (payment at user scope, LLM at entity is allowed) raises
   `scope_not_allowed`.
7. `resolve` returns user over entity; entity when no user row; `None` when neither;
   user row + entity row both exist -> source `user`.
8. a stored row with a broken/tampered ciphertext raises `CredentialUnavailable` and
   does **not** fall back to the entity row.
9. audit rows: create/rotate/revoke each add exactly one; detail has field names only;
   an idempotent revoke adds no second audit row.
10. `list` never selects `ciphertext` (optional: assert the SQL statement's selected
    columns, or simply assert metadata has no such attribute).

Tests must not print or assert a real secret. Use `sk-test-...` constants.

## Verification commands

```bash
cd api
.venv/bin/python -m pytest tests/unit/test_credential_cipher.py \
  tests/unit/test_credential_catalog.py tests/unit/test_credential_service.py -q
.venv/bin/python -m pytest -q                      # full suite; compare to baseline
.venv/bin/python -m alembic heads                  # must show 065 as head
.venv/bin/python -m compileall -q src              # import sanity
```

Baseline on `cloud-main` is recorded in the work-log. The 27 known environment failures
are pre-existing; the feature must add **zero new failures**. The verifier will run the
full suite independently.

## Definition of done

- All new tests pass; full suite has no new failures.
- `alembic heads` shows `065`.
- No route/UI/`llm_config` file changed.
- No plaintext secret in any DB column, response object, `repr`, log line, or test
  output.
- The service's ownership checks are enforced for list/rotate/revoke/resolve.
- The generator reports: files created/modified, test counts, command output summary,
  any known limitations, and whether the full suite was run.

## Report schema (Generator)

```json
{
  "files_created": ["..."],
  "files_modified": ["..."],
  "tests_written": ["..."],
  "tests_passing": 0,
  "full_suite": {"passed": 0, "failed": 0, "new_failures": []},
  "alembic_head": "065",
  "known_limitations": ["..."]
}
```
