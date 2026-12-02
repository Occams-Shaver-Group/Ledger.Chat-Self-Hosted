"""Generate or verify the golden route-isolation manifest (T2).

The manifest is the committed statement of every route's declared isolation contract.  It is
produced from the AST inventory (``src.tenancy.inventory``), never hand-written, so a route
that gains, loses or changes a declaration cannot pass unnoticed:

* ``--check`` regenerates the manifest in memory and compares it byte-for-byte with the
  committed file.  Any difference -- a new route, a removed route, a changed keyword -- prints
  a unified diff and exits 1.  That is the deny-by-default gate: an undeclared route is a
  missing/blank entry and therefore a failure.
* ``--write`` regenerates the file.  The output is deterministic: entries are ordered by
  ``(source module, line)`` and dumped with ``indent=2, sort_keys=True``, so two runs over
  the same tree produce byte-identical bytes.  ``--write`` refuses when any route is
  undeclared: blessing a null entry would make the golden file self-certifying, so the
  offenders are printed and the file is left untouched.

This script records intent only.  It enforces nothing at request time; enforcement is T3
(entity scoping) and T4 (permissions).

Usage::

    python scripts/isolation_manifest.py --write
    python scripts/isolation_manifest.py --check
    python scripts/isolation_manifest.py --check --manifest /tmp/route_manifest.json
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from src.tenancy import Inventory, scan

DEFAULT_MANIFEST = API_DIR / "tests" / "fixtures" / "route_manifest.json"


def build_manifest(inventory: Inventory) -> list[dict[str, object]]:
    """Return the manifest entries for ``inventory``, ordered by (module, line).

    ``line`` is used for ordering only and is not emitted: it moves whenever a neighbouring
    function changes, which would turn every unrelated edit into a manifest diff.
    """
    entries = [
        {
            "module": route.module,
            "function": route.function,
            "method": route.method,
            "path": route.path,
            "auth": route.auth,
            "scope": route.declared_scope,
            "perm_module": route.perm_module,
            "access": route.access,
        }
        for route in sorted(inventory.routes, key=lambda route: (route.module, route.line))
    ]
    return entries


def render(entries: list[dict[str, object]]) -> str:
    """Render entries deterministically as JSON text with a trailing newline."""
    return json.dumps(entries, indent=2, sort_keys=True) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate or verify the golden route-isolation manifest.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--write",
        action="store_true",
        help="Regenerate the manifest from the source tree.",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="Exit 1 if the manifest differs from what the tree declares.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST,
        help=f"Manifest path (default: {DEFAULT_MANIFEST}).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=API_DIR,
        help="API directory containing src/ (default: the directory this script lives in).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run --write or --check.  Returns a process exit code."""
    args = _parser().parse_args(argv)
    inventory = scan(args.root)
    for error in inventory.errors:
        print(f"isolation_manifest: {error.path}: {error.message}", file=sys.stderr)
    if inventory.errors:
        print(
            "isolation_manifest: scan is INCOMPLETE; refusing to treat the tree as "
            "authoritative",
            file=sys.stderr,
        )
        return 1

    undeclared = [route for route in inventory.routes if not route.has_isolation_decl]
    if undeclared:
        print(
            f"isolation_manifest: {len(undeclared)} route(s) carry no isolation declaration; "
            "refusing to write or bless null entries (declare them first)",
            file=sys.stderr,
        )
        for route in undeclared:
            print(
                f"  {route.method} {route.path or '(no path)'}  "
                f"({route.module}:{route.line} {route.function})",
                file=sys.stderr,
            )
        return 1

    generated = render(build_manifest(inventory))

    if args.write:
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(generated, encoding="utf-8")
        print(
            f"isolation_manifest: wrote {len(inventory.routes)} entries to {args.manifest}",
            file=sys.stderr,
        )
        return 0

    if not args.manifest.is_file():
        print(f"isolation_manifest: missing manifest {args.manifest}", file=sys.stderr)
        return 1
    committed = args.manifest.read_text(encoding="utf-8")
    if committed == generated:
        print(f"isolation_manifest: OK ({len(inventory.routes)} entries)")
        return 0

    diff = difflib.unified_diff(
        committed.splitlines(keepends=True),
        generated.splitlines(keepends=True),
        fromfile=f"{args.manifest} (committed)",
        tofile="generated from the source tree",
    )
    sys.stdout.writelines(diff)
    print(
        "isolation_manifest: manifest is STALE; run --write and review the diff",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
