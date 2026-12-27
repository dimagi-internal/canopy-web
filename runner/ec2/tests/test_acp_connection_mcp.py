"""A turn's connection MCP servers (an agent's own or a lent connection's, rendered by
`canopy cred mcp-config`) reach a session over ACP, not only `claude -p`.

Before this, `run_acp` never read `_TURN_ENV.connection_mcp`: every fleet turn (they run
over ACP) started without its connection tools, though the token and config were staged."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

SERVERS = {
    "google-calendar": {"type": "http", "url": "https://calendarmcp.googleapis.com/mcp/v1",
                        "headersHelper": "canopy cred mcp-headers --provider google"},
    "google-gmail": {"type": "http", "url": "https://gmailmcp.googleapis.com/mcp/v1",
                     "headersHelper": "canopy cred mcp-headers --provider google"},
}


def _config(tmp_path, servers=SERVERS):
    path = tmp_path / "turn.json"
    path.write_text(json.dumps({"mcpServers": servers}))
    return str(path)


def _run(cloud_runner, monkeypatch, tmp_path, *, connection_mcp, lean=False):
    made = []

    class Agent:
        session_id = "acp-conn"

        def __init__(self, *, cwd, env, on_update, session_meta=None, **kw):
            made.append(session_meta)
            self.on_update = on_update
            self._session_meta = session_meta

        def start(self):
            return {}

        def new_session(self, timeout=None):
            return self.session_id

        def set_mode(self, mode):
            return SimpleNamespace(result=lambda timeout=None: {})

        def prompt(self, _p):
            self.on_update(self.session_id, {"sessionUpdate": "agent_message_chunk",
                                             "content": {"type": "text", "text": "done"}})
            return SimpleNamespace(result=lambda timeout=None: {"stopReason": "end_turn"})

        def cancel(self):
            pass

        def close(self):
            pass

    import canopy_acp

    class Core:
        AcpAgent = Agent
        UpdateReducer = canopy_acp.UpdateReducer

    monkeypatch.setattr(cloud_runner, "_acp_core", lambda: Core)
    monkeypatch.setattr(cloud_runner, "_agent_env", lambda slug: {})
    monkeypatch.setattr(cloud_runner, "_acp_spawn_for", lambda tid: None)
    work = tmp_path / "work"
    cloud_runner._TURN_ENV.connection_mcp = connection_mcp
    cloud_runner._TURN_ENV.lean = lean
    try:
        ok, text, _ = cloud_runner.run_acp("count events", "t-conn", lambda e: None, cwd=work)
    finally:
        cloud_runner._TURN_ENV.connection_mcp = None
        cloud_runner._TURN_ENV.lean = False
    assert ok and text == "done"
    return made[0] if made else None


def test_an_acp_session_gets_the_turns_connection_servers_and_refusals(cloud_runner, monkeypatch, tmp_path):
    meta = _run(cloud_runner, monkeypatch, tmp_path,
                connection_mcp=(_config(tmp_path), ["mcp__google-gmail__send_message"]))
    options = meta["claudeCode"]["options"]
    assert options["mcpServers"] == SERVERS
    assert options["disallowedTools"] == [*cloud_runner.ONE_SHOT_REFUSED_TOOLS, "mcp__google-gmail__send_message"]
    # Not a lean session: nothing else of the lean set comes with it.
    assert "settingSources" not in options and "strictMcpConfig" not in options


def test_a_lean_session_keeps_canopy_web_beside_the_connection_servers(cloud_runner, monkeypatch, tmp_path):
    meta = _run(cloud_runner, monkeypatch, tmp_path, lean=True, connection_mcp=(_config(tmp_path), []))
    options = meta["claudeCode"]["options"]
    assert set(SERVERS) <= set(options["mcpServers"])
    assert options["settingSources"] == ["user"]
    assert options["disallowedTools"] == list(cloud_runner.ONE_SHOT_REFUSED_TOOLS)


def test_an_unreadable_config_starts_the_turn_without_them(cloud_runner, monkeypatch, tmp_path):
    meta = _run(cloud_runner, monkeypatch, tmp_path, connection_mcp=(str(tmp_path / "gone.json"), []))
    assert "mcpServers" not in meta["claudeCode"]["options"]


def test_no_connection_servers_adds_none(cloud_runner, monkeypatch, tmp_path):
    meta = _run(cloud_runner, monkeypatch, tmp_path, connection_mcp=None)
    assert "mcpServers" not in meta["claudeCode"]["options"]


@pytest.mark.parametrize("lean", [False, True])
def test_a_one_shot_session_is_not_offered_tools_that_wake_it_later(cloud_runner, monkeypatch, tmp_path, lean):
    """canopy's guard refuses these on every turn here, so an agent offered one only loses the calls it spent."""
    options = _run(cloud_runner, monkeypatch, tmp_path, connection_mcp=None, lean=lean)["claudeCode"]["options"]
    assert {"Monitor", "ScheduleWakeup", "CronCreate"} <= set(options["disallowedTools"])


def test_claude_p_is_not_offered_tools_that_wake_it_later(cloud_runner):
    cmd = cloud_runner._claude_cmd("hi")
    assert {"Monitor", "ScheduleWakeup", "CronCreate"} <= set(cmd[cmd.index("--disallowedTools") + 1].split(","))


@pytest.mark.parametrize("servers", [{}, [], "x"])
def test_a_config_with_no_servers_adds_nothing(cloud_runner, tmp_path, servers):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"mcpServers": servers}))
    assert cloud_runner._with_connection_mcp(None, (str(path), ["x"])) is None


def test_the_merge_never_changes_the_meta_it_was_given(cloud_runner, tmp_path):
    given = {"claudeCode": {"options": {"mcpServers": {"canopy-web": {"type": "stdio"}},
                                        "disallowedTools": ["Bash"]}}}
    out = cloud_runner._with_connection_mcp(given, (_config(tmp_path), ["mcp__google-gmail__send_message"]))
    assert given["claudeCode"]["options"]["mcpServers"] == {"canopy-web": {"type": "stdio"}}
    assert set(out["claudeCode"]["options"]["mcpServers"]) == {"canopy-web", *SERVERS}
    assert out["claudeCode"]["options"]["disallowedTools"] == ["Bash", "mcp__google-gmail__send_message"]
