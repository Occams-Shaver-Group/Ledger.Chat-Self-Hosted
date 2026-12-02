"""CLI wrapper for the T1 tenancy isolation inventory.

This is an audit report, not a gate: it always exits 0 so it can be run in a pipeline, a
pre-commit hook or a CI job without turning a finding into a build failure.  Enforcement
belongs to the later tenancy slices (T2 onwards), which read the same scanner.

A scan that could not read or parse every file is never presented as clean: the report header
reads ``scan: INCOMPLETE (N errors)``, an ERRORS section lists them, and each one is also
written to stderr.  Exit code stays 0 -- incomplete is loud, not fatal.

Usage::

    python scripts/isolation_audit.py            # human report
    python scripts/isolation_audit.py --json     # machine-readable inventory
    python scripts/isolation_audit.py --root /path/to/api

The default root is the API directory this script lives in, so it works from any cwd.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from src.tenancy import as_json, scan, summarise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only AST inventory of routes, routers and entity_id columns.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=API_DIR,
        help="API directory containing src/ (default: the directory this script lives in).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the inventory as JSON instead of the human report.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Print the inventory and return 0.  Scan failures are reported, never raised."""
    args = _parser().parse_args(argv)
    try:
        inventory = scan(args.root)
        if args.json:
            output = json.dumps(as_json(inventory), indent=2, sort_keys=True)
        else:
            output = summarise(inventory)
    except Exception as error:  # noqa: BLE001 - audit mode must not fail a pipeline
        print(f"isolation_audit: scan failed: {error}", file=sys.stderr)
        return 0
    for error in inventory.errors:
        print(f"isolation_audit: {error.path}: {error.message}", file=sys.stderr)
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
