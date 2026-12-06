"""SEC-F8/F9/F10 — every image that runs a server runs it unprivileged.

The three findings are one pattern in three deployables: the image installed as
root, ran its server as root, and never dropped privileges. Any process
compromise then starts with root in the container and whatever the container
was granted — a dependency RCE, a crafted document in the WeasyPrint path, an
untrusted deserialisation.

The register also names two images the scanner did not number: ``chat-ui``
(which DevSec's triage marked ignored while marking the same finding open
elsewhere) and ``api/Dockerfile.sandbox`` (not reported at all). Both are
covered here, because the inconsistency in the triage was itself the defect.

These tests read the Dockerfiles rather than build them: no Docker daemon is
required, and the property under test — "the last USER is not root" — is a
property of the file. Whether the built image actually STARTS as that user is a
container-runtime check.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]

#: Every image in this repository that runs a long-lived server.
DOCKERFILES = (
    "api/Dockerfile",
    "api/Dockerfile.sandbox",
    "gateway/Dockerfile",
    "formance-mcp/Dockerfile",
    "chat-ui/Dockerfile",
)

#: Values that mean "did not drop privileges".
ROOTISH = {"root", "0", "0:0", "0:root", "root:0", "root:root"}


def _directives(path: Path) -> list[tuple[str, str]]:
    """(INSTRUCTION, arguments) in file order, comments and blanks dropped."""
    out: list[tuple[str, str]] = []
    pending = ""
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if pending:
            line = pending + " " + line
            pending = ""
        if line.endswith("\\"):
            pending = line[:-1].rstrip()
            continue
        instruction, _, args = line.partition(" ")
        out.append((instruction.upper(), args.strip()))
    return out


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_the_container_ends_as_a_non_root_user(dockerfile: str) -> None:
    users = [
        args for instr, args in _directives(REPO_ROOT / dockerfile) if instr == "USER"
    ]

    assert users, f"{dockerfile} has no USER directive: the server runs as root"
    final = users[-1].split()[0]
    assert final not in ROOTISH, (
        f"{dockerfile} ends as {final!r}; the server must not run as root"
    )


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_the_runtime_user_is_created_by_the_image(dockerfile: str) -> None:
    """A USER naming an account that does not exist is a build error, not a fix."""
    directives = _directives(REPO_ROOT / dockerfile)
    final_user = next(
        (args.split()[0] for instr, args in reversed(directives) if instr == "USER"),
        None,
    )
    assert final_user, f"{dockerfile} has no USER directive"

    created = any(
        instr == "RUN"
        and re.search(rf"adduser\b[^\n]*\b{re.escape(final_user)}\b", args)
        for instr, args in directives
    )
    assert created, f"{dockerfile} names user {final_user!r} but never creates it"


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_the_drop_happens_after_the_last_install(dockerfile: str) -> None:
    """USER before the install steps would leave pip/apt running as the user."""
    directives = _directives(REPO_ROOT / dockerfile)
    user_at = max(i for i, (instr, _) in enumerate(directives) if instr == "USER")
    last_install = max(
        (
            i
            for i, (instr, args) in enumerate(directives)
            if instr in {"RUN", "COPY", "ADD"} and "adduser" not in args
        ),
        default=-1,
    )
    assert user_at > last_install, (
        f"{dockerfile} drops privileges before its last RUN/COPY/ADD"
    )
