"""Operator CLI for the tenant lifecycle (T6b).

    python -m src.tenancy.bootstrap provision acme --name "Acme Ltd"
    python -m src.tenancy.bootstrap deprovision acme --confirm acme
    python -m src.tenancy.bootstrap report [--upgrade]

WHY A CLI AND NOT A ROUTE
-------------------------
Creating and destroying a customer's database is not something the application
should be able to do in response to a request: every route that could reach it
would be a new way to delete a business.  It is an operator action, run from a
shell with the deployment's own ``DATABASE_URL``, and the ``--confirm`` flag on
``deprovision`` is there because shell history is not a confirmation dialogue.

EXIT CODES
----------
``report`` exits 1 when any tenant is not at head, so a deploy step can gate on
it.  ``provision``/``deprovision`` exit 1 on a refused operation.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence

from src.tenancy.fanout import (
    DriftReport,
    head_revision,
    report_drift,
    targets_from_registry,
    upgrade_targets,
)
from src.tenancy.provisioning import (
    PostgresTenantAdmin,
    ProvisioningError,
    deprovision_tenant,
    provision_tenant,
)
from src.tenancy.tenant_resolution import TenantNotFound


def _control_url() -> str:
    url = os.getenv("DATABASE_URL", "")
    if not url:
        raise SystemExit("DATABASE_URL is not set")
    return url


def _session_factory() -> object:
    from src.config.database import get_session_factory

    return get_session_factory()


def _migrate(database_name: str) -> None:
    """Bring one database to head.  Sync: ``provision`` runs it in a thread."""
    from src.tenancy.fanout import upgrade_target
    from src.tenancy.tenant_db import database_url_for

    upgrade_target(database_url_for(_control_url(), database_name))


def _format(report: DriftReport) -> str:
    if report.state == "current":
        where = f"{report.current}"
    elif report.state == "behind":
        where = f"{report.current} -> {report.head}"
    elif report.state == "unmigrated":
        where = f"no version table -> {report.head}"
    else:
        where = report.detail or "unreadable"
    return f"{report.slug:<24} {report.database_name:<24} {report.state:<12} {where}"


async def _provision(args: argparse.Namespace) -> int:
    try:
        result = await provision_tenant(
            slug=args.slug,
            name=args.name,
            admin=PostgresTenantAdmin(_control_url()),
            session_factory=_session_factory(),
            migrate=_migrate,
        )
    except (ProvisioningError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    verb = "created" if result.created else "resumed"
    print(f"{verb} {result.slug} -> {result.database_name}")
    return 0


async def _deprovision(args: argparse.Namespace) -> int:
    try:
        await deprovision_tenant(
            slug=args.slug,
            admin=PostgresTenantAdmin(_control_url()),
            session_factory=_session_factory(),
            confirm_slug=args.confirm,
        )
    except (ProvisioningError, ValueError, TenantNotFound) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(f"dropped {args.slug} (the registry row remains as a tombstone)")
    return 0


async def _report(args: argparse.Namespace) -> int:
    control_url = _control_url()  # checked first: a missing DATABASE_URL must
    # read as a refusal, not as a traceback from the engine factory.
    targets = await targets_from_registry(_session_factory(), control_url)
    if not targets:
        print("no active tenants")
        return 0

    if args.upgrade:
        failures = await upgrade_targets(targets)
        for slug, error in failures:
            print(f"upgrade failed for {slug}: {error}", file=sys.stderr)

    reports = await report_drift(targets, head=head_revision())
    for report in reports:
        print(_format(report))
    return 0 if all(report.at_head for report in reports) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bootstrap",
        description="Tenant lifecycle: provision, deprovision, drift report.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("provision", help="create and migrate a tenant database")
    create.add_argument("slug")
    create.add_argument("--name", required=True, help="display name")
    create.set_defaults(handler=_provision)

    drop = sub.add_parser("deprovision", help="stop resolving, then drop the database")
    drop.add_argument("slug")
    drop.add_argument(
        "--confirm",
        required=True,
        help="must repeat the slug; deleting a business is not a default",
    )
    drop.set_defaults(handler=_deprovision)

    report = sub.add_parser("report", help="show drift across every active tenant")
    report.add_argument("--upgrade", action="store_true", help="bring stragglers to head first")
    report.set_defaults(handler=_report)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(args.handler(args))


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())


__all__ = ["build_parser", "main"]
