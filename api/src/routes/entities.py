"""FastAPI router for Entity + initial-ledger setup (Contract F11/F12)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user, require_role
from src.models.tax import EntityTaxRegistration, TaxJurisdiction
from src.models.user import User
from src.services.coa_service import CoaService, CoaServiceError, TemplateNotFoundError
from src.services.entity_service import (
    EntityNotFoundError,
    EntityService,
    EntityServiceError,
)
from src.services.jurisdiction_profiles import (
    profile_for,
    resolve_template_name,
    setup_options,
)
from src.services.report_presentation import tax_labels_for
from src.services.setup_service import (
    SetupError,
    get_entity_status,
    setup_entity,
)
from src.services.tax_registration_service import (
    TaxRegistrationError,
    resolve_state_jurisdictions,
)
from src.services.tax_registration_service import (
    register as register_tax,
)
from src.validators.entity import (
    EntityCreateWithSetup,
    EntityResponse,
    EntitySetupResponse,
    EntityStatus,
    EntityUpdate,
    SetupRequest,
    SetupResult,
)
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1/entities", tags=["Entities"], route_class=PermissionRoute)
#: The only genuinely public route in this module. It lives on its own router
#: so the module can stay behind the router-level auth guard: GET / was never
#: actually public (the guard 401'd it), and F23's docstring notwithstanding,
#: making it public would hand seller identity — address, email, phone, VAT
#: number (F52) — to an unauthenticated caller on a publicly reachable host.
public_router = APIRouter(prefix="/api/v1/entities", tags=["Entities"], route_class=PermissionRoute)


async def _run_setup(
    db: AsyncSession,
    entity_id: uuid.UUID,
    setup: SetupRequest,
    *,
    template_name: str | None = None,
) -> SetupResult | JSONResponse:
    """Execute setup_entity and translate service errors into HTTP errors.

    CoaServiceError (incl. TemplateNotFoundError) → 404 {type:"coa_error"};
    SetupError → 409 {type:"setup_error"}; EntityServiceError → its status
    code (404 as today).  No uncaught escape.

    ``template_name`` overrides ``setup.template_name``: on CREATE the name was
    already resolved and existence-checked by the caller. On the dedicated
    setup route nothing resolves it, and an omitted name is a missing
    template (404) — never the empty glob that would load an arbitrary chart.
    """
    name = template_name if template_name is not None else setup.template_name
    try:
        if not name:
            raise TemplateNotFoundError(name or "")
        return await setup_entity(
            db,
            entity_id,
            name,
            bank_accounts=setup.bank_accounts,
            opening_balances=setup.opening_balances,
        )
    except CoaServiceError as exc:
        return JSONResponse(
            status_code=404,
            content={"type": "coa_error", "message": exc.message},
        )
    except SetupError as exc:
        return JSONResponse(
            status_code=409,
            content={"type": "setup_error", "message": exc.message},
        )
    except EntityServiceError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"type": "entity_error", "message": exc.message},
        )


# ---------------------------------------------------------------------------
# POST / — Create entity (optionally with immediate setup)
# ---------------------------------------------------------------------------
@router.post(
    "/",
    response_model=EntitySetupResponse,
    summary="Create an accounting entity",
    status_code=status.HTTP_201_CREATED,
    responses={
        400: {"description": "Entity name is required"},
        409: {"description": "Duplicate entity name or already set up"},
        404: {"description": "COA template or account not found"},
        422: {"description": "COA template unavailable, or an unknown tax registration"},
    },
)
@isolated(auth="authenticated", scope="tenant", module="entities", access="write")
async def create_entity(
    data: EntityCreateWithSetup,
    # F2 — creating a company is administration, not bookkeeping. Every mode
    # requires owner/admin; the sandbox guard only makes that non-negotiable.
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> EntitySetupResponse | JSONResponse:
    """Create the entity (created_by = current user) and, when `setup` is
    provided, run the initial-ledger setup immediately.

    F63-3 — everything that can refuse the setup is checked BEFORE the entity
    row exists: the template is resolved server-side from the jurisdiction
    profile, its existence is checked against CoaService, and any requested
    US state must be a seeded tax jurisdiction. A failure here writes
    nothing, so the old defect (a committed company with no books, 404 after
    the fact) cannot recur.
    """
    resolved_template: str | None = None
    if data.setup is not None:
        resolved_template = data.setup.template_name or resolve_template_name(
            data.jurisdiction, data.legal_type, data.vat_registered
        )
        if resolved_template not in CoaService.list_available_templates():
            return JSONResponse(
                status_code=422,
                content={
                    "type": "coa_error",
                    "message": f"COA template '{resolved_template}' is not available",
                },
            )
        profile = profile_for(data.jurisdiction)
        if profile.tax_registration == "states" and data.setup.tax_registrations:
            try:
                await resolve_state_jurisdictions(
                    db, profile.code, data.setup.tax_registrations
                )
            except TaxRegistrationError as exc:
                return JSONResponse(
                    status_code=422,
                    content={
                        "type": "tax_registration_error",
                        "message": exc.message,
                    },
                )

    try:
        entity = await EntityService.create_entity(
            db, data, created_by=current_user.id
        )
    except EntityServiceError as exc:
        if exc.error_type is not None:
            return JSONResponse(
                status_code=exc.status_code,
                content={"type": exc.error_type, "message": exc.message},
            )
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    setup_result: SetupResult | None = None
    if data.setup is not None:
        setup_result = await _run_setup(
            db, entity.id, data.setup, template_name=resolved_template
        )
        if isinstance(setup_result, JSONResponse):
            # The entity row was committed by create_entity above, before
            # setup ran. On setup failure it remains created — a documented,
            # acceptable consequence: the client receives the mapped error
            # (404/409) and can re-run setup via POST /{entity_id}/setup.
            return setup_result
        # Registrations are the entity's own fact, written only once it has
        # books. Idempotent on (entity_id, tax_jurisdiction_id).
        #
        # C.6: state codes belong to a ``states`` jurisdiction. A GB/EU
        # create that sends them must ignore them — forwarding "OH" to the
        # GB registrar raised after the entity was committed (a 500 for a
        # field the contract says is ignored).
        profile = profile_for(data.jurisdiction)
        registration_states = (
            data.setup.tax_registrations
            if profile.tax_registration == "states"
            else None
        )
        try:
            await register_tax(
                db, entity, profile.code, registration_states
            )
        except TaxRegistrationError as exc:
            # Belt and braces: the codes were pre-flight-checked before the
            # entity was written, so this should be unreachable — but an
            # error here must never escape as a 500 on a created entity.
            return JSONResponse(
                status_code=422,
                content={
                    "type": "tax_registration_error",
                    "message": exc.message,
                },
            )

    return EntitySetupResponse(
        entity=EntityResponse.model_validate(entity),
        setup=setup_result,
        resolved_template=resolved_template,
    )


# ---------------------------------------------------------------------------
# GET / — List entities
# ---------------------------------------------------------------------------
@router.get(
    "/",
    response_model=list[EntityResponse],
    summary="List all entities",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="tenant", module="entities", access="read")
async def list_entities(
    include_inactive: bool = Query(
        False, description="Include inactive entities in the listing"
    ),
    db: AsyncSession = Depends(get_db),
) -> list[EntityResponse]:
    """Return accounting entities, newest first. Active-only by default.

    Contract F23: the LIST is public under the v2 local-trust model (the
    chat UI populates its entity dropdown before any user session exists).
    Detail, setup and status routes keep auth.
    """
    entities = await EntityService.list_entities(db, include_inactive=include_inactive)
    return [EntityResponse.model_validate(e) for e in entities]


# ---------------------------------------------------------------------------
# GET /setup-options — what the Add Company form may offer (F63-3)
# ---------------------------------------------------------------------------
@public_router.get(
    "/setup-options",
    response_model=list[dict],
    summary="Jurisdictions, legal types and tax registrations for Add Company",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="public", scope="tenant", module="entities", access="read")
async def setup_options_route(db: AsyncSession = Depends(get_db)) -> list[dict]:
    """The profile table plus the seeded state rates for a ``states`` system.

    Public by contract D.1 — the Add Company form must load its options before
    any other entity call. It is on ``public_router``, NOT ``router``: the
    module's other routes keep the router-level guard, and GET / in particular
    must not become public, because its payload carries seller identity.
    Included before the entity router in ``index.py`` so the literal path wins
    over the UUID path parameter.

    States come from ``tax_jurisdictions`` (the profile has no database), are
    attached only where ``tax_registration == "states"``, and are ordered by
    state code so the list is stable. Every option also carries
    ``tax_labels`` — the words its tax fields print (issue #17), from the
    same table the invoice PDF renders from.
    """
    result = await db.execute(
        select(
            TaxJurisdiction.country,
            TaxJurisdiction.state,
            TaxJurisdiction.label,
            TaxJurisdiction.rate_bp,
        )
        .where(TaxJurisdiction.state.is_not(None))
        .order_by(TaxJurisdiction.country, TaxJurisdiction.state)
    )
    states_by_country: dict[str, list[dict]] = {}
    for country, state, label, rate_bp in result.all():
        states_by_country.setdefault(country, []).append(
            {"state": state, "label": label, "rate_bp": rate_bp}
        )

    options = setup_options()
    for option in options:
        # Issue #17 — the Add Company form labels its tax fields from here,
        # before any entity exists: "VAT scheme" for GB, "Sales tax permit"
        # for the US. The same table the invoice PDF renders from.
        option["tax_labels"] = tax_labels_for(option["code"], option["tax_system"])
        if option["tax_registration"] == "states":
            option["states"] = states_by_country.get(option["code"], [])
    return options


# ---------------------------------------------------------------------------
# GET /{entity_id} — Get entity by ID
# ---------------------------------------------------------------------------
@router.get(
    "/{entity_id}",
    response_model=EntityResponse,
    summary="Get entity by ID",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Entity not found"}},
)
@isolated(auth="authenticated", scope="tenant", module="entities", access="read")
async def get_entity_route(
    entity_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EntityResponse:
    """Return a single entity by its UUID."""
    entity = await EntityService.get_entity(db, entity_id)
    if entity is None:
        raise HTTPException(status_code=404, detail=f"Entity '{entity_id}' not found")
    return EntityResponse.model_validate(entity)


# ---------------------------------------------------------------------------
# GET /{entity_id}/tax-registrations — where the entity may charge tax (F63-4)
# ---------------------------------------------------------------------------
@router.get(
    "/{entity_id}/tax-registrations",
    response_model=list[dict],
    summary="List an entity's active tax registrations",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Entity not found"}},
)
@isolated(auth="authenticated", scope="entity:required", module="entities", access="read")
async def entity_tax_registrations_route(
    entity_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """The ACTIVE nexus rows of one entity, joined to their rates.

    F63-4: the invoice line's sales-tax control is a jurisdiction <select>,
    and a UI that cannot read the entity's registrations cannot offer one.
    Read-only — registrations are written by the create/setup path, never
    here. Ordered by country then state so the option list is stable.
    """
    entity = await EntityService.get_entity(db, entity_id)
    if entity is None:
        raise HTTPException(status_code=404, detail=f"Entity '{entity_id}' not found")

    result = await db.execute(
        select(EntityTaxRegistration, TaxJurisdiction)
        .join(
            TaxJurisdiction,
            EntityTaxRegistration.tax_jurisdiction_id == TaxJurisdiction.id,
        )
        .where(
            EntityTaxRegistration.entity_id == entity_id,
            EntityTaxRegistration.is_active.is_(True),
        )
        .order_by(TaxJurisdiction.country, TaxJurisdiction.state)
    )
    return [
        {
            "id": registration.id,
            "tax_jurisdiction_id": jurisdiction.id,
            "country": jurisdiction.country,
            "state": jurisdiction.state,
            "label": jurisdiction.label,
            "rate_bp": jurisdiction.rate_bp,
            "registration_number": registration.registration_number,
            "is_active": registration.is_active,
        }
        for registration, jurisdiction in result.all()
    ]


# ---------------------------------------------------------------------------
# PATCH /{entity_id} — Update entity details (Contract F27)
# ---------------------------------------------------------------------------
@router.patch(
    "/{entity_id}",
    response_model=EntityResponse,
    summary="Update entity details",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Entity not found"},
        409: {"description": "Duplicate entity name"},
        403: {"description": "Insufficient role"},
    },
)
@isolated(auth="authenticated", scope="tenant", module="entities", access="write")
async def update_entity_route(
    entity_id: uuid.UUID,
    data: EntityUpdate,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> EntityResponse:
    """Partially update an entity's details. Owner/Admin only.

    Contract F27: 404 EntityNotFoundError mapping, 200 with the updated
    EntityResponse, 403 from the role guard.
    """
    try:
        entity = await EntityService.update_entity(db, entity_id, data)
    except EntityNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except EntityServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return EntityResponse.model_validate(entity)


# ---------------------------------------------------------------------------
# DELETE /{entity_id} — Delete an unused company (issue #9)
# ---------------------------------------------------------------------------
@router.delete(
    "/{entity_id}",
    response_model=EntityResponse,
    summary="Delete an unused company",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Entity not found"},
        409: {"description": "Entity has transactions and cannot be deleted"},
        403: {"description": "Insufficient role"},
    },
)
@isolated(auth="authenticated", scope="tenant", module="entities", access="write")
async def delete_entity_route(
    entity_id: uuid.UUID,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> EntityResponse:
    """Delete a company created by mistake. Owner/Admin only.

    Issue #9 — the reporter asked for exactly this guard: a company with no
    transactions can be deleted; one that has any is refused with 409. The
    delete is the existing soft-delete flag (``is_active=False``), so the
    books and audit trail remain; the entity disappears from the switcher
    (GET / is active-only by default).
    """
    try:
        entity = await EntityService.delete_entity(db, entity_id)
    except EntityServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return EntityResponse.model_validate(entity)


# ---------------------------------------------------------------------------
# POST /{entity_id}/setup — Run the initial-ledger setup
# ---------------------------------------------------------------------------
@router.post(
    "/{entity_id}/setup",
    response_model=SetupResult,
    summary="Set up the initial ledger for an entity",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Entity not found"},
        409: {"description": "Entity already set up"},
        403: {"description": "Insufficient role"},
    },
)
@isolated(auth="authenticated", scope="tenant", module="entities", access="write")
async def setup_entity_route(
    entity_id: uuid.UUID,
    data: SetupRequest,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> SetupResult | JSONResponse:
    """Load COA, create bank accounts, ensure the ledger, draft opening balances.

    F63-3: a resume must also apply the tax registrations the create route
    applied, or a company whose first setup failed would keep its books but
    never register the US state / VAT number the caller asked for. The
    pre-flight on CREATE and this write share the same ``register_tax``.
    """
    result = await _run_setup(db, entity_id, data)
    if isinstance(result, JSONResponse):
        return result

    entity = await EntityService.get_entity(db, entity_id)
    if entity is None:
        return result
    profile = profile_for(entity.jurisdiction)
    registration_states = (
        data.tax_registrations if profile.tax_registration == "states" else None
    )
    try:
        await register_tax(db, entity, profile.code, registration_states)
    except TaxRegistrationError as exc:
        return JSONResponse(
            status_code=422,
            content={"type": "tax_registration_error", "message": exc.message},
        )
    return result


# ---------------------------------------------------------------------------
# GET /{entity_id}/status — Setup status snapshot
# ---------------------------------------------------------------------------
@router.get(
    "/{entity_id}/status",
    response_model=EntityStatus,
    summary="Get entity setup status",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Entity not found"}},
)
@isolated(auth="authenticated", scope="tenant", module="entities", access="read")
async def entity_status_route(
    entity_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EntityStatus:
    """COA/bank/draft counts, ledger name, Formance reachability and parity."""
    try:
        return await get_entity_status(db, entity_id)
    except EntityServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
