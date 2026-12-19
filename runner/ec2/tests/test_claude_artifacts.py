"""An opted-in agent's turn gets Claude Code's `claude-artifacts` tools (box.env `RUNNER_CLAUDE_ARTIFACTS`).

Claude Code leaves the artifacts server out of every Agent SDK session unless `CLAUDE_CODE_ARTIFACT=1`, and the
server refuses the CLI the ACP adapter bundles, so the turn also runs on the box's own, newer `claude`. Off unless
the box names the agent; never for a caller's turn; never half-on with a CLI the server would refuse."""
from __future__ import annotations

import os


def _fake_claude(tmp_path, version: str):
    path = tmp_path / "bin" / "claude"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n")
    path.chmod(0o755)
    return path


def _box(cloud_runner, monkeypatch, tmp_path, *, agents: str, version: str = "2.1.353"):
    claude = _fake_claude(tmp_path, version)
    monkeypatch.setattr(cloud_runner, "CLAUDE_ARTIFACT_AGENTS", agents)
    monkeypatch.setenv("PATH", f"{claude.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    cloud_runner._CLAUDE_VERSIONS.clear()
    return claude


def test_an_opted_in_agents_turn_gets_artifacts_on_the_boxs_claude(cloud_runner, monkeypatch, tmp_path):
    claude = _box(cloud_runner, monkeypatch, tmp_path, agents="ace, hal")
    assert cloud_runner._artifact_env({"id": "t", "agent_slug": "ace"}) == {
        "CLAUDE_CODE_ARTIFACT": "1", "CLAUDE_CODE_EXECUTABLE": str(claude)}


def test_every_other_turn_is_unchanged(cloud_runner, monkeypatch, tmp_path):
    _box(cloud_runner, monkeypatch, tmp_path, agents="ace")
    assert cloud_runner._artifact_env({"id": "t", "agent_slug": "ada"}) == {}
    assert cloud_runner._artifact_env({"id": "t"}) == {}                 # a repo turn names no agent
    _box(cloud_runner, monkeypatch, tmp_path, agents="")
    assert cloud_runner._artifact_env({"id": "t", "agent_slug": "ace"}) == {}   # the default: off


def test_star_opts_in_every_agent(cloud_runner, monkeypatch, tmp_path):
    _box(cloud_runner, monkeypatch, tmp_path, agents="*")
    assert cloud_runner._artifact_env({"id": "t", "agent_slug": "anyone"})["CLAUDE_CODE_ARTIFACT"] == "1"


def test_a_claude_the_server_refuses_gets_no_artifacts_at_all(cloud_runner, monkeypatch, tmp_path):
    """2.1.330 (adapter 0.109.1's bundled CLI) gets a 404 from the artifacts server: adding a server that fails
    every turn is noise, so the turn runs exactly as before."""
    _box(cloud_runner, monkeypatch, tmp_path, agents="ace", version="2.1.330")
    assert cloud_runner._artifact_env({"id": "t", "agent_slug": "ace"}) == {}


def test_a_newer_claude_counts_numerically(cloud_runner, monkeypatch, tmp_path):
    _box(cloud_runner, monkeypatch, tmp_path, agents="ace", version="2.10.0")
    assert cloud_runner._artifact_env({"id": "t", "agent_slug": "ace"})["CLAUDE_CODE_ARTIFACT"] == "1"


def test_the_box_env_reaches_each_runner(cloud_runner):
    assert "RUNNER_CLAUDE_ARTIFACTS" in cloud_runner.BOX_ENV_KEYS
    runner = {"id": "r1", "kind": "agent", "slug": "ace", "name": "box-ace", "workspace": "connect",
              "home": "/home/r1", "user": "r1"}
    env = cloud_runner.runner_env(runner, [runner], {"RUNNER_CLAUDE_ARTIFACTS": "ace"}, uid=1001, locked=False)
    assert env["RUNNER_CLAUDE_ARTIFACTS"] == "ace"
