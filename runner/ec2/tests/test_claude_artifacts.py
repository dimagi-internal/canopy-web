"""Every full turn gets Claude Code's `claude-artifacts` tools, a caller's (confined) turn never does;
every turn runs on the box's own current Claude Code, and the health page says when that one is below
the minimum.

Claude Code leaves the artifacts server out of every Agent SDK session unless `CLAUDE_CODE_ARTIFACT=1`,
and the server refuses the CLI the ACP adapter bundles. Never half-on with a CLI the server would refuse."""
from __future__ import annotations

import os

import pytest


def _fake_claude(tmp_path, version: str):
    path = tmp_path / "bin" / "claude"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def box(cloud_runner, monkeypatch, tmp_path):
    core = cloud_runner._acp_core()
    if core is None or not hasattr(core, "claude_cli_status"):
        pytest.skip("canopy_acp not importable here")

    def make(version: str = "2.1.353"):
        claude = _fake_claude(tmp_path / version, version)
        monkeypatch.setenv("PATH", f"{claude.parent}{os.pathsep}/usr/bin:/bin")
        monkeypatch.delenv("CLAUDE_CODE_EXECUTABLE", raising=False)
        core.client._CLAUDE_VERSIONS.clear()
        cloud_runner._HEALTH.pop("claude_cli", None)
        return claude
    return make


def test_every_full_turn_gets_artifacts_on_the_boxs_claude(cloud_runner, box):
    claude = box()
    for turn in ({"id": "t", "agent_slug": "ace"}, {"id": "t", "agent_slug": "hal"}, {"id": "t"}):
        assert cloud_runner._artifact_env(turn) == {"CLAUDE_CODE_ARTIFACT": "1", "CLAUDE_CODE_EXECUTABLE": str(claude)}


def test_a_callers_turn_is_switched_off_with_claude_codes_own_switch(cloud_runner):
    assert cloud_runner.CONFINED_ARTIFACT_ENV == {"CLAUDE_CODE_DISABLE_ARTIFACT": "1"}
    core = cloud_runner._acp_core()
    if core is not None and hasattr(core, "artifacts_env"):
        assert core.artifacts_env(confined=True) == cloud_runner.CONFINED_ARTIFACT_ENV


def test_a_claude_below_the_minimum_gives_no_artifacts_and_fails_the_health_check(cloud_runner, box):
    """2.1.330 (the adapter's bundled CLI) gets a 404 from the artifacts server: adding a server that
    fails every turn is noise, so the turn runs as before and the runner's health page says why."""
    box("2.1.330")
    assert cloud_runner._artifact_env({"id": "t", "agent_slug": "ace"}) == {}
    check = cloud_runner._HEALTH["claude_cli"]
    assert check["status"] == "fail" and "2.1.330" in check["detail"] and "below the minimum" in check["detail"]


def test_the_health_check_names_the_cli_every_turn_runs_on(cloud_runner, box):
    claude = box("2.10.0")                                  # numerically newer, not as a string
    cloud_runner._claude_cli_check()
    assert cloud_runner._HEALTH["claude_cli"] == {
        "name": "claude_cli", "status": "ok", "detail": f"Claude Code 2.10.0 ({claude})"}


def test_the_box_env_holds_no_artifacts_switch(cloud_runner):
    """Artifacts are always on: there is no per-box (or per-agent) switch to set."""
    assert not any("ARTIFACT" in k for k in cloud_runner.BOX_ENV_KEYS)


def test_every_acp_turn_gets_the_boxs_claude(cloud_runner, box):
    claude = box()
    assert cloud_runner._claude_executable_env() == {"CLAUDE_CODE_EXECUTABLE": str(claude)}
    box("2.1.330")
    assert cloud_runner._claude_executable_env() == {}       # the adapter's own CLI, and the health check says why


def test_an_older_canopy_acp_still_gets_the_boxs_claude(cloud_runner, box, monkeypatch):
    """The bootstrap refreshes the clone canopy_acp is imported from AFTER the daemon starts, so the
    first start after a bump runs the previous canopy_acp: this file checks the CLI itself then."""
    claude = box()
    monkeypatch.setattr(cloud_runner, "_acp_core", lambda: object())          # a canopy_acp without the check
    assert cloud_runner._claude_executable_env() == {"CLAUDE_CODE_EXECUTABLE": str(claude)}
    box("2.1.330")
    monkeypatch.setattr(cloud_runner, "_acp_core", lambda: object())
    cli = cloud_runner._claude_cli()
    assert cli["status"] == "old" and "below the minimum" in cli["detail"]


def test_the_minimum_here_is_the_pinned_one(cloud_runner):
    import json
    import pathlib
    pins = pathlib.Path(cloud_runner.__file__).resolve().parents[1] / "packaging" / "versions.json"
    assert json.loads(pins.read_text())["claude_code"]["min_version"] == cloud_runner.CLAUDE_MIN_VERSION
