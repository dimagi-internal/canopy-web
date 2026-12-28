"""A deleted agent's plugin leaves the machine: its hooks, skills and tools were loading in every
other agent's session. Only when canopy-web says it was deleted; anything less removes nothing."""
from __future__ import annotations

import json
import types
import urllib.parse

import pytest


@pytest.fixture
def box(cloud_runner, tmp_path, monkeypatch):
    """A machine with `gone` and `here` (agents), `canopy` and `nova` (plugins that are no agent)."""
    mod, home, root = cloud_runner, tmp_path / "home", tmp_path / "agents"
    plugins = home / ".claude" / "plugins"
    plugins.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(mod, "AGENT_ROOT", str(root))
    monkeypatch.setattr(mod, "_RUNNER_ID", "r-1")
    monkeypatch.setattr(mod, "_OWN_PLUGIN_TRIED", {"gone": 1.0})
    monkeypatch.setattr(mod, "_agents_at_work", lambda: set(b.at_work))
    b = types.SimpleNamespace(mod=mod, root=root, answer=(200, ["gone"]), asked=[], ran=[], rc=0, at_work=[])
    where = {"gone": root / "gone", "here": root / "here", "canopy": plugins / "marketplaces" / "canopy",
             "nova": plugins / "agent-deps" / "nova"}
    for name, loc in where.items():
        (loc / ".git").mkdir(parents=True)
        (loc / "config").mkdir()
    (plugins / "installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {f"{n}@{n}": [{"scope": "user"}] for n in where}}))
    (plugins / "known_marketplaces.json").write_text(json.dumps(
        {n: {"installLocation": str(loc)} for n, loc in where.items()}))

    def api(method, path, body=None, **kw):
        b.asked.append((method, path))
        return b.answer

    def run(cmd, **kw):
        b.ran.append(cmd)
        return types.SimpleNamespace(returncode=b.rc, stdout="", stderr="no")

    monkeypatch.setattr(mod, "_api", api)
    monkeypatch.setattr(mod.subprocess, "run", run)
    return b


def test_a_deleted_agents_plugin_is_uninstalled_and_its_clone_kept(box):
    assert box.mod.remove_deleted_agents_plugins() == ["gone"]
    [cmd] = box.ran
    assert cmd == [box.mod.CLAUDE_BIN, "plugin", "uninstall", "--keep-data", "gone@gone"]
    assert (box.root / "gone" / ".git").is_dir()
    # Made again under the same slug, its next turn installs it at once, not in an hour.
    assert "gone" not in box.mod._OWN_PLUGIN_TRIED


def test_only_agents_are_asked_about(box):
    box.mod.remove_deleted_agents_plugins()
    [(method, path)] = box.asked
    url = urllib.parse.urlsplit(path)
    assert (method, url.path) == ("GET", "/runners/r-1/deleted-agents")
    assert urllib.parse.parse_qs(url.query) == {"slug": ["gone", "here"]}


@pytest.mark.parametrize("answer", [
    (0, None), (401, None), (404, None), (500, ["gone"]), (200, None), (200, []), (200, {"gone": True}),
    (200, ["canopy", "nova", "stranger", 7, None])])
def test_any_other_answer_removes_nothing(box, answer):
    box.answer = answer
    assert box.mod.remove_deleted_agents_plugins() == []
    assert box.ran == []


def test_an_agent_at_work_keeps_its_plugin_until_a_later_pass(box):
    box.at_work.append("gone")
    assert box.mod.remove_deleted_agents_plugins() == [] and box.ran == []
    box.at_work.clear()
    assert box.mod.remove_deleted_agents_plugins() == ["gone"]


@pytest.mark.parametrize("entry", ["gone", {"name": "gone", "marketplace": "org/gone"}])
def test_a_plugin_another_agent_here_requires_stays(box, entry):
    (box.root / "here" / "config" / "agent.json").write_text(json.dumps({"required_plugins": [entry]}))
    assert box.mod.remove_deleted_agents_plugins() == [] and box.ran == []


def test_a_failed_uninstall_is_not_called_done(box):
    box.rc = 1
    assert box.mod.remove_deleted_agents_plugins() == []


def test_unreadable_plugin_records_remove_nothing(box, tmp_path):
    (tmp_path / "home" / ".claude" / "plugins" / "known_marketplaces.json").write_text("{")
    assert box.mod.remove_deleted_agents_plugins() == []
    assert box.asked == [] and box.ran == []


def test_it_runs_on_the_periodic_pass(box, monkeypatch):
    mod, ran = box.mod, []
    monkeypatch.setattr(mod, "_DELETED_AGENTS", {"at": 0.0, "thread": None})
    monkeypatch.setattr(mod, "remove_deleted_agents_plugins", lambda: ran.append(1))

    def due(now):
        started = mod.maybe_remove_deleted_agents_plugins(now=now)
        if started:
            mod._DELETED_AGENTS["thread"].join(5)
        return started

    monkeypatch.setattr(mod, "bootstrap_running", lambda: True)   # it installs plugins itself
    assert not due(10_000.0)
    monkeypatch.setattr(mod, "bootstrap_running", lambda: False)
    assert due(10_000.0) and not due(10_000.0 + mod.HEALTH_SLOW_SECONDS - 1)
    assert due(10_000.0 + mod.HEALTH_SLOW_SECONDS)
    assert ran == [1, 1]


@pytest.mark.parametrize("loop", ["run_over_rest", "run_over_ws"])
def test_both_loops_call_it(cloud_runner, loop):
    import inspect

    assert "maybe_remove_deleted_agents_plugins()" in inspect.getsource(getattr(cloud_runner, loop))
