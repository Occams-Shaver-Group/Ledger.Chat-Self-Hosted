"""M35 — the persisted LLM config is private to its owner.

``Path.write_text`` created the file with the process umask (typically 0644),
so every local user could read the provider key in direct mode.  The file must
be 0600 and its directory 0700 on every write, including a rewrite of a file
that already existed with a wider mode.
"""

from __future__ import annotations

import json
import os
import stat

import pytest

from src.services import llm_config


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    before = dict(llm_config._config)
    before_path = llm_config.CONFIG_PATH
    yield
    llm_config._config.clear()
    llm_config._config.update(before)
    llm_config.CONFIG_PATH = before_path


def test_a_new_config_file_is_0600(tmp_path, monkeypatch) -> None:
    path = tmp_path / "llm_config.json"
    monkeypatch.setattr(llm_config, "CONFIG_PATH", str(path))

    llm_config.update_config({"api_key": "sk-private", "model": "deepseek-flash"})

    assert path.exists()
    assert _mode(path) == 0o600
    assert "sk-private" in path.read_text()


def test_the_parent_directory_is_0700(tmp_path, monkeypatch) -> None:
    directory = tmp_path / "cfg"
    monkeypatch.setattr(llm_config, "CONFIG_PATH", str(directory / "llm.json"))

    llm_config.update_config({"model": "deepseek-flash"})

    assert directory.is_dir()
    assert _mode(directory) == 0o700


def test_rewriting_a_world_readable_file_repairs_its_mode(tmp_path, monkeypatch) -> None:
    path = tmp_path / "llm_config.json"
    path.write_text(json.dumps({"model": "old", "api_key": "sk-old"}))
    path.chmod(0o644)
    monkeypatch.setattr(llm_config, "CONFIG_PATH", str(path))

    llm_config.update_config({"model": "deepseek-flash"})

    assert _mode(path) == 0o600


def test_a_bare_filename_does_not_chmod_the_working_directory(
    tmp_path, monkeypatch
) -> None:
    """``CONFIG_PATH=llm.json`` has ``Path('.')`` as parent; leave it alone."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(llm_config, "CONFIG_PATH", "llm.json")
    before = _mode(tmp_path)

    llm_config.update_config({"model": "deepseek-flash"})

    assert (tmp_path / "llm.json").exists()
    assert _mode(tmp_path) == before
    assert _mode(tmp_path / "llm.json") == 0o600


def test_the_written_file_is_still_valid_json(tmp_path, monkeypatch) -> None:
    path = tmp_path / "llm_config.json"
    monkeypatch.setattr(llm_config, "CONFIG_PATH", str(path))

    llm_config.update_config({"api_url": "https://provider.example/v1"})

    saved = json.loads(path.read_text())
    assert saved["api_url"] == "https://provider.example/v1"
