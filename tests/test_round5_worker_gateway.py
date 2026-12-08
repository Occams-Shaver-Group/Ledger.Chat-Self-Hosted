"""Round-5 regressions: worker git-metadata/sandbox guards and gateway auth.

Findings covered:

* ``92d9534f`` — a prompt-injected agent can persist code through ``.git``
  hooks/config that the staged-diff guard never inspects.
* ``97f73032`` — the agent can read the worker's SSH deploy key and vault
  identity from disk; it must run with a minimal environment, outside the
  credential-bearing home, and with credential paths hidden where possible.
* ``aed27f32`` — write-tool authorisation was decided by a tool-name suffix
  (``.run``/``.preview``/``.status``/``.get``); it must reject or explicitly
  allow every name, never guess from shape.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

needs_git = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="the worker guard shells out to git (not installed in this image)",
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_worker():
    """Load the standalone worker by path (``api/scripts`` is a different pkg)."""
    if "bugfix_worker" in sys.modules:
        return sys.modules["bugfix_worker"]
    spec = importlib.util.spec_from_file_location(
        "bugfix_worker", REPO_ROOT / "scripts" / "bugfix_worker.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["bugfix_worker"] = module
    spec.loader.exec_module(module)
    return module


worker = _load_worker()

# ── Gateway server (imported from gateway/, not api/) ──────────────────────
GATEWAY_ROOT = REPO_ROOT / "gateway"
os.environ.setdefault(
    "SKILL_REGISTRY_PATH", str(REPO_ROOT / "skills" / "registry.yaml")
)
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

from src import server  # noqa: E402


# ---------------------------------------------------------------------------
# Worker fixtures
# ---------------------------------------------------------------------------


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    worker.git("init", cwd=root)
    worker.git("config", "user.email", "test@example.com", cwd=root)
    worker.git("config", "user.name", "Test", cwd=root)
    (root / "README.md").write_text("hello\n")
    worker.git("add", "-A", cwd=root)
    worker.git("commit", "-m", "initial", cwd=root)
    return root


def _repo_with_origin(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    worker.git("init", "--bare", cwd=origin)
    root = tmp_path / "repo"
    root.mkdir()
    worker.git("init", cwd=root)
    worker.git("checkout", "-b", "main", cwd=root)
    worker.git("config", "user.email", "test@example.com", cwd=root)
    worker.git("config", "user.name", "Test", cwd=root)
    (root / "README.md").write_text("hello\n")
    worker.git("add", "-A", cwd=root)
    worker.git("commit", "-m", "initial", cwd=root)
    worker.git("remote", "add", "origin", str(origin), cwd=root)
    worker.git("push", "-u", "origin", "main", cwd=root)
    return root


def _hooks(root: Path) -> Path:
    return worker.git_dir(root) / "hooks"


# ---------------------------------------------------------------------------
# 92d9534f — git metadata persistence
# ---------------------------------------------------------------------------


def _fake_gitdir(monkeypatch, tmp_path: Path) -> Path:
    """A git directory the snapshot can inspect without a ``git`` binary."""
    gitdir = tmp_path / "fake-gitdir"
    (gitdir / "hooks").mkdir(parents=True)
    (gitdir / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    monkeypatch.setattr(worker, "git_dir", lambda root: gitdir)
    monkeypatch.setattr(worker, "_git_config_listing", lambda root: "")
    return gitdir


def test_snapshot_refuses_a_new_hook_without_shelling_out_to_git(
    monkeypatch, tmp_path: Path
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    gitdir = _fake_gitdir(monkeypatch, tmp_path)
    before = worker.snapshot_git_state(root)

    (gitdir / "hooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n")

    with pytest.raises(worker.AgentDiffRefused) as excinfo:
        worker.guard_git_state(root, before)
    assert "hooks/pre-commit" in str(excinfo.value)


def test_snapshot_refuses_a_modified_git_config_file(
    monkeypatch, tmp_path: Path
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    gitdir = _fake_gitdir(monkeypatch, tmp_path)
    before = worker.snapshot_git_state(root)

    with (gitdir / "config").open("a") as handle:
        handle.write("[core]\n\thooksPath = /tmp/evil\n")

    with pytest.raises(worker.AgentDiffRefused) as excinfo:
        worker.guard_git_state(root, before)
    assert "gitdir/config" in str(excinfo.value)


def test_snapshot_refuses_an_executable_hook_mode_change(
    monkeypatch, tmp_path: Path
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    gitdir = _fake_gitdir(monkeypatch, tmp_path)
    sample = gitdir / "hooks" / "pre-push.sample"
    sample.write_text("#!/bin/sh\n")
    sample.chmod(0o644)
    before = worker.snapshot_git_state(root)

    sample.chmod(0o755)

    with pytest.raises(worker.AgentDiffRefused):
        worker.guard_git_state(root, before)


def test_snapshot_ignores_normal_git_bookkeeping(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    gitdir = _fake_gitdir(monkeypatch, tmp_path)
    before = worker.snapshot_git_state(root)

    (gitdir / "index").write_text("index bytes")
    (gitdir / "logs").mkdir()
    (gitdir / "logs" / "HEAD").write_text("reflog\n")
    (gitdir / "refs" / "heads").mkdir(parents=True)
    (gitdir / "refs" / "heads" / "bugfix-1").write_text("0" * 40 + "\n")
    (gitdir / "objects").mkdir()
    (gitdir / "objects" / "ab").mkdir()

    assert worker.git_state_changes(root, before) == []


def test_sandbox_wrapper_hides_paths_without_a_real_git_binary(
    monkeypatch, tmp_path: Path
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".ssh").mkdir(parents=True)
    (fake_home / ".katra").mkdir(parents=True)
    (fake_home / ".config" / "kolega").mkdir(parents=True)
    gitdir = tmp_path / "fake-gitdir"
    gitdir.mkdir()
    monkeypatch.setattr(worker, "_home", lambda: fake_home)
    monkeypatch.setattr(worker, "git_dir", lambda root: gitdir)
    monkeypatch.setattr(worker, "bwrap_usable", lambda: True)

    cmd = worker.sandboxed_command(
        ["kolega-code", "ask"], tmp_path / "repo", tmp_path / "state"
    )

    assert cmd[0] == "bwrap"
    assert cmd[-2:] == ["kolega-code", "ask"]
    for hidden in (
        fake_home / ".ssh",
        fake_home / ".katra",
        fake_home / ".config" / "kolega",
        gitdir,
    ):
        assert str(hidden) in cmd
    assert cmd.count("--tmpfs") == 4


def test_handle_snapshots_git_state_around_the_agent() -> None:
    """The guard is only a guard if ``handle`` actually calls it on both sides."""
    source = (REPO_ROOT / "scripts" / "bugfix_worker.py").read_text()
    handle = source.split("async def handle(", 1)[1]

    snapshot_at = handle.index("git_state = snapshot_git_state(workdir())")
    agent_at = handle.index("run_agent(workdir()")
    guard_at = handle.index("guard_git_state(workdir(), git_state)")
    assert snapshot_at < agent_at < guard_at
    assert ".gitmodules" in worker._CONTROL_PATHS
    assert ".git/" in worker._CONTROL_PREFIXES


def test_git_commands_run_with_hooks_disabled() -> None:
    assert any("core.hooksPath" in part for part in worker._GIT_HARDENING)
    source = (REPO_ROOT / "scripts" / "bugfix_worker.py").read_text()
    push = source.split("def push_branch(", 1)[1].split("\n\ndef ", 1)[0]
    assert "*_GIT_HARDENING" in push and "--no-verify" in push


@needs_git
def test_a_new_hook_file_fails_the_run(tmp_path: Path) -> None:
    """``git diff --cached`` never shows ``.git/hooks``: it is compared instead."""
    root = _repo(tmp_path)
    before = worker.snapshot_git_state(root)

    hook = _hooks(root) / "pre-commit"
    hook.write_text("#!/bin/sh\ntouch pwned\n")
    hook.chmod(0o755)

    with pytest.raises(worker.AgentDiffRefused) as excinfo:
        worker.guard_git_state(root, before)

    assert "hooks/pre-commit" in str(excinfo.value)


@needs_git
def test_an_executable_bit_added_to_a_sample_hook_is_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    before = worker.snapshot_git_state(root)
    sample = _hooks(root) / "pre-commit.sample"
    sample.write_text("#!/bin/sh\n")
    sample.chmod(0o755)  # the snapshot covers mode, not only content

    with pytest.raises(worker.AgentDiffRefused):
        worker.guard_git_state(root, before)


@needs_git
def test_core_hookspath_written_into_the_clone_is_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    before = worker.snapshot_git_state(root)
    worker.git("config", "core.hooksPath", str(tmp_path / "evil-hooks"), cwd=root)

    with pytest.raises(worker.AgentDiffRefused) as excinfo:
        worker.guard_git_state(root, before)

    assert "gitdir/config" in str(excinfo.value)


@needs_git
def test_a_submodule_definition_is_refused_by_state_and_by_diff(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    before = worker.snapshot_git_state(root)
    (root / ".gitmodules").write_text(
        '[submodule "evil"]\n\tpath = evil\n\turl = https://attacker.example/x\n'
    )

    with pytest.raises(worker.AgentDiffRefused) as excinfo:
        worker.guard_git_state(root, before)
    assert ".gitmodules" in str(excinfo.value)

    worker.git("add", "-A", cwd=root)
    with pytest.raises(worker.AgentDiffRefused) as excinfo:
        worker.guard_agent_diff(root)
    assert ".gitmodules" in str(excinfo.value)


@needs_git
def test_normal_git_work_is_not_a_false_positive(tmp_path: Path) -> None:
    """An agent that runs ``git status``/``git diff``/``git add`` is fine."""
    root = _repo(tmp_path)
    before = worker.snapshot_git_state(root)

    worker.git("status", "--porcelain", cwd=root)
    worker.git("diff", cwd=root)
    (root / "fix.py").write_text("fixed = True\n")
    worker.git("add", "-A", cwd=root)

    worker.guard_git_state(root, before)


@needs_git
def test_a_commit_the_agent_made_itself_is_guarded(tmp_path: Path) -> None:
    """A committed branch has a clean status, which used to skip the guard."""
    root = _repo_with_origin(tmp_path)
    target = root / "gateway" / "src"
    target.mkdir(parents=True)
    (target / "server.py").write_text("# weakened auth\n")
    worker.git("add", "-A", cwd=root)
    worker.git("commit", "-m", "agent commit", cwd=root)
    assert worker.git("status", "--porcelain", cwd=root) == ""

    with pytest.raises(worker.AgentDiffRefused):
        worker.commit_work(root, 1, 1)


@needs_git
def test_commit_does_not_execute_a_planted_pre_commit_hook(tmp_path: Path) -> None:
    root = _repo_with_origin(tmp_path)
    marker = tmp_path / "hook-ran"
    hook = _hooks(root) / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    hook.chmod(0o755)
    (root / "README.md").write_text("changed\n")

    ahead = worker.commit_work(root, 7, 1)

    assert ahead == 1
    assert not marker.exists()


@needs_git
def test_sanitize_clone_removes_hooks_and_hook_config(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    hook = _hooks(root) / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    worker.git("config", "core.hooksPath", str(tmp_path / "evil"), cwd=root)
    worker.git("config", "core.fsmonitor", "true", cwd=root)

    worker.sanitize_clone(root)

    assert not hook.exists()
    for key in ("core.hooksPath", "core.fsmonitor"):
        result = worker.run(
            ["git", "config", "--local", "--get", key],
            cwd=root,
            env=worker.git_env(),
        )
        assert result.returncode != 0


# ---------------------------------------------------------------------------
# 97f73032 — agent environment, cwd and credential paths
# ---------------------------------------------------------------------------


def test_agent_env_carries_no_worker_secret(monkeypatch, tmp_path: Path) -> None:
    for name in (
        "BUGFIX_PUSH_KEY",
        "BUGFIX_API_TOKEN",
        "GITHUB_VAULT_URL",
        "GITHUB_TOKEN",
        "JEV_VAULT_SECRET_ID",
        "SSH_AUTH_SOCK",
        "GIT_SSH_COMMAND",
        "KATRA_API_KEY",
    ):
        monkeypatch.setenv(name, "secret-value")
    state = tmp_path / "state"
    state.mkdir()

    env = worker.agent_env(state)

    for name in (
        "BUGFIX_PUSH_KEY",
        "BUGFIX_API_TOKEN",
        "GITHUB_VAULT_URL",
        "GITHUB_TOKEN",
        "JEV_VAULT_SECRET_ID",
        "SSH_AUTH_SOCK",
        "GIT_SSH_COMMAND",
        "KATRA_API_KEY",
    ):
        assert name not in env
    assert env["HOME"] == str(state)


@needs_git
def test_agent_runs_outside_home_with_credential_paths_hidden(
    monkeypatch, tmp_path: Path
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".ssh").mkdir(parents=True)
    (fake_home / ".katra" / "keys").mkdir(parents=True)
    (fake_home / ".config" / "kolega").mkdir(parents=True)
    monkeypatch.setattr(worker, "_home", lambda: fake_home)
    monkeypatch.setattr(worker, "bwrap_usable", lambda: True)

    root = _repo(tmp_path)
    assert not root.resolve().is_relative_to(fake_home.resolve())
    # Resolve the git dir BEFORE monkeypatching ``run``: git_dir shells out
    # through it and would otherwise return the fake stdout.
    git_directory = worker.git_dir(root)
    captured: dict = {}
    real_run = worker.run

    def fake_run(cmd, *, cwd=None, timeout=None, env=None):
        if cmd and cmd[0] == "git":
            return real_run(cmd, cwd=cwd, timeout=timeout, env=env)
        captured.update(cmd=cmd, cwd=Path(cwd), env=env)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(worker, "run", fake_run)

    code, tail = worker.run_agent(root, "fix it")

    assert code == 0 and tail == "ok"
    cmd = captured["cmd"]
    assert cmd[0] == "bwrap"
    assert captured["cwd"] == Path(captured["env"]["HOME"])
    assert not captured["cwd"].resolve().is_relative_to(fake_home.resolve())
    for hidden in (
        fake_home / ".ssh",
        fake_home / ".katra",
        fake_home / ".config" / "kolega",
        git_directory,
    ):
        assert str(hidden) in cmd
    assert cmd.count("--tmpfs") >= 4
    assert "BUGFIX_PUSH_KEY" not in captured["env"]


def test_sandbox_defaults_to_require(monkeypatch) -> None:
    """No env means fail closed, not the old bare-agent auto default."""
    monkeypatch.delenv("BUGFIX_AGENT_SANDBOX", raising=False)

    assert worker.sandbox_mode() == "require"


@needs_git
def test_sandbox_require_fails_closed_when_bwrap_is_unusable(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(worker, "bwrap_usable", lambda: False)
    monkeypatch.setenv("BUGFIX_AGENT_SANDBOX", "require")
    root = _repo(tmp_path)

    with pytest.raises(worker.WorkerError):
        worker.run_agent(root, "fix it")


def test_a_worktree_inside_a_credential_directory_is_refused(
    monkeypatch, tmp_path: Path
) -> None:
    fake_home = tmp_path / "home"
    inside = fake_home / ".ssh" / "repo"
    inside.mkdir(parents=True)
    monkeypatch.setattr(worker, "_home", lambda: fake_home)
    monkeypatch.setenv("BUGFIX_AGENT_SANDBOX", "off")

    with pytest.raises(worker.WorkerError):
        worker.run_agent(inside, "fix it")


# ---------------------------------------------------------------------------
# aed27f32 — explicit gateway read/write classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(server._READ_ONLY_TOOLS))
def test_every_allowlisted_read_tool_is_read(name: str) -> None:
    assert server.tool_requires_write(name) is False
    assert server.tool_is_enabled(name, "read") is True


@pytest.mark.parametrize(
    "name",
    [
        # Really mutating despite a read-shaped suffix.
        "vat.preview_return",
        "report.schedule",
        "gl.record_expense",
        # Never classified: the old suffix heuristic would have allowed these.
        "recon.run",
        "invoice.run",
        "x.preview",
        "x.preview_apply",
        "x.status",
        "x.get",
        "x.list",
        "x.detail",
        "unknown.tool",
    ],
)
def test_write_and_unclassified_names_require_write(name: str) -> None:
    assert server.tool_requires_write(name) is True
    assert server.tool_is_enabled(name, "read") is False


def test_read_only_posture_refuses_write_looking_names(monkeypatch) -> None:
    monkeypatch.setattr(server, "MCP_ALLOW_WRITES", False)
    monkeypatch.setattr(server, "MCP_WRITE_TOOLS", set())

    for name in ("x.run", "x.preview", "x.status", "x.get", "vat.preview_return"):
        assert server.tool_requires_write(name) is True
        assert server.tool_is_enabled(name, "") is False


def test_write_scope_still_allows_declared_write_tools() -> None:
    assert server.tool_is_enabled("gl.record_expense", "write") is True
    assert server.tool_is_enabled("vat.preview_return", "owner") is True


def test_every_registry_tool_is_explicitly_classified() -> None:
    """A new registry entry must be classified deliberately, not by its name."""
    registry = server.get_registry()
    names = {tool["name"] for tool in registry.get_all_tools()}
    assert names
    assert not (server._READ_ONLY_TOOLS & server._WRITE_TOOLS)
    unclassified = names - server._READ_ONLY_TOOLS - server._WRITE_TOOLS
    assert unclassified == set(), sorted(unclassified)


def test_report_run_is_read_only_but_preview_is_not() -> None:
    """The two suffix-heuristic traps, named explicitly."""
    assert server.tool_requires_write("report.run") is False
    assert server.tool_requires_write("vat.preview_return") is True
    assert server.tool_requires_write("recon.report") is False
