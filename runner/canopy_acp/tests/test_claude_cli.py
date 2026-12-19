"""A turn runs on the machine's own Claude Code, never the adapter's bundled one, when that one is at
the declared minimum (`CLAUDE_MIN_VERSION`, pinned in runner/packaging/versions.json)."""
import json
import os
import pathlib

import pytest

from canopy_acp import client
from canopy_acp.client import CLAUDE_MIN_VERSION, AcpAgent, claude_cli_status

VERSIONS = pathlib.Path(__file__).resolve().parents[2] / "packaging" / "versions.json"


def _claude(tmp_path, version):
    """A fake `claude` that prints its version: a .cmd on Windows (found through PATHEXT)."""
    folder = tmp_path / version
    folder.mkdir(parents=True)
    if os.name == "nt":
        path = folder / "claude.cmd"
        path.write_text(f"@echo {version} (Claude Code)\r\n")
    else:
        path = folder / "claude"
        path.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n")
        path.chmod(0o755)
    return path


def _same(path) -> str:
    """A path as the OS compares it: Windows' `which` may hand back `claude.CMD`."""
    return os.path.normcase(str(path))


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    client._CLAUDE_VERSIONS.clear()
    # A turn on a runner already carries these (this suite may run inside one).
    for name in ("CLAUDE_CODE_EXECUTABLE", "CLAUDE_CODE_ARTIFACT", "CLAUDE_CODE_DISABLE_ARTIFACT"):
        monkeypatch.delenv(name, raising=False)


def test_the_minimum_is_pinned_in_one_place():
    assert json.loads(VERSIONS.read_text())["claude_code"]["min_version"] == CLAUDE_MIN_VERSION


def test_a_current_claude_on_path_is_the_one_turns_run_on(tmp_path):
    claude = _claude(tmp_path, CLAUDE_MIN_VERSION)
    status = claude_cli_status({"PATH": str(claude.parent)})
    assert (status["status"], _same(status["path"]), status["version"]) == ("ok", _same(claude), CLAUDE_MIN_VERSION)
    agent = AcpAgent(cwd=tmp_path, argv=["true"], env={"PATH": str(claude.parent)})
    assert _same(agent._env["CLAUDE_CODE_EXECUTABLE"]) == _same(claude)


def test_an_old_claude_is_not_used_and_says_why(tmp_path):
    claude = _claude(tmp_path, "2.1.330")
    status = claude_cli_status({"PATH": str(claude.parent)})
    assert status["status"] == "old" and status["path"] == ""
    assert "below the minimum" in status["detail"] and "2.1.330" in status["detail"]
    agent = AcpAgent(cwd=tmp_path, argv=["true"],
                     env={"PATH": str(claude.parent), "CLAUDE_CODE_EXECUTABLE": ""})
    assert "CLAUDE_CODE_EXECUTABLE" not in agent._env     # the adapter falls back to its own


def test_no_claude_at_all_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "CLAUDE_INSTALL_PATHS", ())
    status = claude_cli_status({"PATH": str(tmp_path)})
    assert status["status"] == "missing" and "no `claude` on PATH" in status["detail"]


def test_versions_compare_as_numbers_not_strings(tmp_path):
    claude = _claude(tmp_path, "2.10.0")
    assert claude_cli_status({"PATH": str(claude.parent)})["status"] == "ok"


def test_an_explicit_executable_is_checked_like_any_other(tmp_path):
    claude = _claude(tmp_path, "9.0.0")
    status = claude_cli_status({"PATH": os.defpath, "CLAUDE_CODE_EXECUTABLE": str(claude)})
    assert _same(status["path"]) == _same(claude)


def test_a_bare_path_still_finds_claude_where_it_installs_itself(tmp_path, monkeypatch):
    """launchd starts a laptop runner with the bare system PATH: `claude` is found where it installs."""
    claude = _claude(tmp_path, CLAUDE_MIN_VERSION)
    monkeypatch.setattr(client, "CLAUDE_INSTALL_PATHS", (tmp_path / "nope" / "claude", claude))
    status = claude_cli_status({"PATH": str(tmp_path / "empty")})
    assert status["status"] == "ok" and _same(status["path"]) == _same(claude)


def test_every_turn_on_a_current_claude_gets_artifacts(tmp_path):
    claude = _claude(tmp_path, CLAUDE_MIN_VERSION)
    agent = AcpAgent(cwd=tmp_path, argv=["true"], env={"PATH": str(claude.parent)})
    assert agent._env["CLAUDE_CODE_ARTIFACT"] == "1"


def test_a_callers_turn_keeps_claude_codes_off_switch_and_never_gets_artifacts(tmp_path):
    claude = _claude(tmp_path, CLAUDE_MIN_VERSION)
    agent = AcpAgent(cwd=tmp_path, argv=["true"],
                     env={"PATH": str(claude.parent), "CLAUDE_CODE_DISABLE_ARTIFACT": "1"})
    assert agent._env["CLAUDE_CODE_DISABLE_ARTIFACT"] == "1" and "CLAUDE_CODE_ARTIFACT" not in agent._env


def test_an_old_claude_gets_no_artifacts(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_ARTIFACT", raising=False)
    claude = _claude(tmp_path, "2.1.330")
    agent = AcpAgent(cwd=tmp_path, argv=["true"], env={"PATH": str(claude.parent), "CLAUDE_CODE_EXECUTABLE": ""})
    assert "CLAUDE_CODE_ARTIFACT" not in agent._env
