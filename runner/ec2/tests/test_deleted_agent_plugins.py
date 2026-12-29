"""A deleted agent's plugin leaves the machine: its hooks, skills and tools were loading in every
other agent's session. Only when canopy-web says it was deleted; anything less removes nothing."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import types
import urllib.parse

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "packages" / "canopy_agent_plugins"


def _pass(box) -> list[str]:
    """One pass, as the loop starts it. -> the agents whose plugin went."""
    box.core._STATE.update(at=0.0, thread=None)
    assert box.mod.maybe_remove_deleted_agents_plugins()
    box.core._STATE["thread"].join(10)
    return [line.split(":")[0].removeprefix("agent ") for line in box.log if "is off this machine" in line]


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
    monkeypatch.syspath_prepend(str(PACKAGE))
    import canopy_agent_plugins as core
    log = []
    monkeypatch.setattr(mod, "_log", lambda m, **_k: log.append(m))
    b = types.SimpleNamespace(mod=mod, core=core, log=log, root=root, answer=(200, ["gone"]), asked=[], ran=[], rc=0, at_work=[])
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
    monkeypatch.setattr(subprocess, "run", run)
    return b


def test_a_deleted_agents_plugin_is_uninstalled_and_its_clone_kept(box):
    assert _pass(box) == ["gone"]
    [cmd] = box.ran
    assert cmd == [box.mod.CLAUDE_BIN, "plugin", "uninstall", "--keep-data", "gone@gone"]
    assert (box.root / "gone" / ".git").is_dir()
    # Made again under the same slug, its next turn installs it at once, not in an hour.
    assert "gone" not in box.mod._OWN_PLUGIN_TRIED


def test_only_agents_are_asked_about(box):
    _pass(box)
    [(method, path)] = box.asked
    url = urllib.parse.urlsplit(path)
    assert (method, url.path) == ("GET", "/runners/r-1/deleted-agents")
    assert urllib.parse.parse_qs(url.query) == {"slug": ["gone", "here"]}


@pytest.mark.parametrize("answer", [
    (0, None), (401, None), (404, None), (500, ["gone"]), (200, None), (200, []), (200, {"gone": True}),
    (200, ["canopy", "nova", "stranger", 7, None])])
def test_any_other_answer_removes_nothing(box, answer):
    box.answer = answer
    assert _pass(box) == []
    assert box.ran == []


def test_an_agent_at_work_keeps_its_plugin_until_a_later_pass(box):
    box.at_work.append("gone")
    assert _pass(box) == [] and box.ran == []
    box.at_work.clear()
    assert _pass(box) == ["gone"]


@pytest.mark.parametrize("entry", ["gone", {"name": "gone", "marketplace": "org/gone"}])
def test_a_plugin_another_agent_here_requires_stays(box, entry):
    (box.root / "here" / "config" / "agent.json").write_text(json.dumps({"required_plugins": [entry]}))
    assert _pass(box) == [] and box.ran == []


def test_a_failed_uninstall_is_not_called_done(box):
    box.rc = 1
    assert _pass(box) == []


def test_unreadable_plugin_records_remove_nothing(box, tmp_path):
    (tmp_path / "home" / ".claude" / "plugins" / "known_marketplaces.json").write_text("{")
    assert _pass(box) == []
    assert box.asked == [] and box.ran == []


def test_it_runs_on_the_periodic_pass(box, monkeypatch):
    mod, state = box.mod, box.core._STATE
    state.update(at=0.0, thread=None)

    def due(now):
        monkeypatch.setattr(box.core.time, "time", lambda: now)
        started = mod.maybe_remove_deleted_agents_plugins()
        if started:
            state["thread"].join(10)
        return started

    monkeypatch.setattr(mod, "bootstrap_running", lambda: True)   # it installs plugins itself
    assert not due(10_000.0)
    monkeypatch.setattr(mod, "bootstrap_running", lambda: False)
    assert due(10_000.0) and not due(10_000.0 + mod.HEALTH_SLOW_SECONDS - 1)
    assert due(10_000.0 + mod.HEALTH_SLOW_SECONDS)
    assert len(box.asked) == 2


@pytest.mark.parametrize("loop", ["run_over_rest", "run_over_ws"])
def test_both_loops_call_it(cloud_runner, loop):
    import inspect

    assert "maybe_remove_deleted_agents_plugins()" in inspect.getsource(getattr(cloud_runner, loop))


def test_a_box_without_the_package_goes_on(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_RUNNER_ID", "r-1")
    monkeypatch.setitem(sys.modules, "canopy_agent_plugins", None)   # `import` -> ImportError
    assert cloud_runner.maybe_remove_deleted_agents_plugins() is False


def test_the_package_reaches_the_boxes(cloud_runner, monkeypatch):
    """The box imports it from its clone, which moves only for a path on the lists (each held equal to
    the deploy's by test_update_runner_sh.py and test_seed_roundtrip.py), and with nothing installed."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    cloud_runner._expose_repo_packages(ROOT)
    assert str(PACKAGE) in sys.path
    assert '"packages/canopy_agent_plugins"' in (ROOT / "runner/ec2/update_runner.sh").read_text()
    assert " packages/canopy_agent_plugins " in (ROOT / ".github/workflows/deploy-labs.yml").read_text()
    code = f"import sys; sys.path.insert(0, {str(PACKAGE)!r}); import canopy_agent_plugins"
    subprocess.run([sys.executable, "-I", "-S", "-c", code], check=True, timeout=60)
