"""The box reports the agents it tried to set up and could not, so canopy-web
stops handing it their turns (routing.cannot_serve), rather than a turn running in a
bare scratch dir with no plugin and no credentials."""
from __future__ import annotations

import json
import os

import pytest


def _clone(root, slug):
    (root / slug / ".git").mkdir(parents=True)


def test_nothing_tried_is_unknown_not_all_fine(cloud_runner, tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    assert cloud_runner.agents_unprepared() is None
    assert "agents_unprepared" not in cloud_runner._heartbeat_body([])


def test_bootstrap_failures_are_reported_until_a_clone_appears(cloud_runner, tmp_path,
                                                               monkeypatch):
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    (tmp_path / ".unprepared").write_text("fizzy\nhal\n")
    _clone(tmp_path, "hal")  # a later lazy prepare got it
    assert cloud_runner.agents_unprepared() == ["fizzy"]
    assert cloud_runner._heartbeat_body([])["agents_unprepared"] == ["fizzy"]
    (tmp_path / ".unprepared").write_text("")
    assert cloud_runner.agents_unprepared() == []


def test_a_failed_lazy_prepare_is_reported(cloud_runner, tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    cloud_runner._ensure_agent_clone("fizzy")  # the test bootstrapper clones nothing
    assert cloud_runner.agents_unprepared() == ["fizzy"]
    monkeypatch.setattr(cloud_runner, "_LAZY_BOOTSTRAPPER", lambda s, env=None: _clone(tmp_path, s))
    cloud_runner._LAZY_BOOTSTRAP_TRIED.clear()
    cloud_runner._ensure_agent_clone("eva")
    assert cloud_runner.agents_unprepared() == []


def test_a_new_agent_is_cloned_with_its_turns_github_identity(cloud_runner, tmp_path, monkeypatch):
    """canopy-web never hands the agent's GitHub token to a read outside a turn, so the
    box-wide prepare cannot clone a private agent repo: the first turn clones it with
    ITS token, then prepare runs."""
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    seen = []
    monkeypatch.setattr(cloud_runner, "_LAZY_CLONER", lambda s, env: seen.append((s, dict(env or {}))))
    env = {"GH_TOKEN": "t", cloud_runner.AGENT_REPO_ENV: "dimagi-internal/fizzy"}
    cloud_runner._ensure_agent_clone("fizzy", env)
    assert seen == [("fizzy", env)]


BUDGY = {"agent_slug": "budgy", "origin_ref": {},
         "definition": {"source": "repo", "revision": None, "root_sha256": "", "repo": "dimagi-internal/budgy"}}


def test_a_turn_whose_agent_cannot_be_cloned_says_so_and_does_not_run(cloud_runner, tmp_path, monkeypatch):
    """With its GitHub key expired, budgy's turn on a new machine ran in an empty folder with none of
    budgy in it, was refused its own user for that folder, and reported done."""
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path / "agents"))
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setattr(cloud_runner, "_turn_values", lambda *a, **k: None)
    monkeypatch.setattr(cloud_runner, "_LAZY_CLONER", lambda s, env: cloud_runner._set_check(
        f"clone.{s}", "fail", "remote: Invalid username or token."))
    for turn in (BUDGY, {**BUDGY, "origin_ref": {"chat_session_id": "sess-1"}}):
        with pytest.raises(cloud_runner.AgentNotHere, match="budgy could not start.*Invalid username or token"):
            cloud_runner._turn_cwd(turn, "turn-id-1")
    assert not (tmp_path / "work").exists()


def test_a_replaced_key_works_on_the_next_turn(cloud_runner, tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    prepared = []
    monkeypatch.setattr(cloud_runner, "_LAZY_BOOTSTRAPPER", lambda s, env=None: prepared.append(s))
    env = {"GH_TOKEN": "t"}
    cloud_runner._ensure_agent_clone("budgy", env, repo="dimagi-internal/budgy")   # refused: no clone
    cloud_runner._ensure_agent_clone("budgy", env, repo="dimagi-internal/budgy")
    assert prepared == ["budgy"]                                    # the slow part waits its turn
    monkeypatch.setattr(cloud_runner, "_LAZY_CLONER", lambda s, env: _clone(tmp_path, s))
    cloud_runner._ensure_agent_clone("budgy", env, repo="dimagi-internal/budgy")
    assert prepared == ["budgy", "budgy"]
    cloud_runner._require_agent_clone("budgy", "dimagi-internal/budgy")


def test_a_callers_first_turn_on_a_new_machine_clones_the_agent(cloud_runner, tmp_path, monkeypatch):
    """A confined turn brings no GitHub identity: the runner's own refresh one clones the agent."""
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    monkeypatch.setattr(cloud_runner, "_turn_values", lambda *a, **k: {})
    monkeypatch.setitem(cloud_runner._AGENT_DELEGATED, "budgy", {"github-token": "lent"})
    seen = []
    monkeypatch.setattr(cloud_runner, "_LAZY_CLONER", lambda s, env: seen.append(env))
    turn_env = {"CANOPY_PROFILE": "caller"}
    cloud_runner._ensure_agent_clone("budgy", turn_env, repo="dimagi-internal/budgy")
    assert (seen[0]["GH_TOKEN"], seen[0][cloud_runner.AGENT_REPO_ENV]) == ("lent", "dimagi-internal/budgy")
    assert turn_env == {"CANOPY_PROFILE": "caller"}                 # never in the turn's own environment


def test_the_cloner_needs_the_turns_token_and_a_plain_repo(cloud_runner, tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    ran = []
    monkeypatch.setattr(cloud_runner.subprocess, "run", lambda *a, **k: ran.append(a) or None)
    cloud_runner._clone_agent_repo("fizzy", {cloud_runner.AGENT_REPO_ENV: "dimagi-internal/fizzy"})
    cloud_runner._clone_agent_repo("fizzy", {"GH_TOKEN": "t", cloud_runner.AGENT_REPO_ENV: "../evil"})
    assert ran == []


def test_an_agentless_turn_never_inherits_the_boxs_canopy_token(cloud_runner, monkeypatch):
    """A repo chat routed to this box may be anyone's; it reaches canopy as its asker
    (caller token), never as whoever paired the box."""
    monkeypatch.setenv("CANOPY_TOKEN", "box-owners-pat")
    assert "CANOPY_TOKEN" not in cloud_runner._agent_env(None)
    assert "CANOPY_TOKEN" not in cloud_runner._agent_env("")


def test_after_a_box_wide_bootstrap_the_first_turn_prepares_again_with_its_token(
        cloud_runner, tmp_path, monkeypatch):
    """The box-wide pass has no GitHub token, so private plugin repos would go stale:
    the first turn after it prepares the agent again, handing the CLI its GitHub env."""
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    _clone(tmp_path, "hal")
    seen = []
    monkeypatch.setattr(cloud_runner, "_LAZY_BOOTSTRAPPER", lambda s, env=None: seen.append((s, env)))
    env = {"GH_TOKEN": "t"}
    cloud_runner._BOOTSTRAPPED_AT = 100.0
    cloud_runner._ensure_agent_clone("hal", env)
    cloud_runner._ensure_agent_clone("hal", env)      # once per bootstrap
    cloud_runner._ensure_agent_clone("hal", None)     # never without a token
    assert seen == [("hal", env)]


def test_prepare_hands_the_cli_the_turns_github_identity(cloud_runner, monkeypatch):
    got = {}
    monkeypatch.setattr(cloud_runner, "_bearer", lambda **k: "rt")
    monkeypatch.setattr(cloud_runner, "_run_teed", lambda cmd, env, timeout, **kw: got.update(env) or (0, []))
    monkeypatch.setenv("GH_TOKEN", "leftover")
    cloud_runner.prepare_agent("hal", {"GH_TOKEN": "t", "OTHER": "x"})
    # Only the CLI's own git calls get it, under a name of its own; never GH_TOKEN.
    assert got[cloud_runner.TURN_GITHUB_TOKEN_ENV] == "t"
    assert "GH_TOKEN" not in got and got.get("OTHER") != "x"


def test_every_clone_outcome_is_a_health_check_not_only_a_log_line(cloud_runner, tmp_path, monkeypatch):
    """A turn whose clone failed ends `done` with nothing to show; the box log is
    readable only on the box, so the reason goes on the runner page."""
    import types
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    repo = {cloud_runner.AGENT_REPO_ENV: "dimagi-internal/fizzy"}
    cloud_runner._clone_agent_repo("fizzy", repo)
    assert cloud_runner._HEALTH["clone.fizzy"]["status"] == "warn"
    assert "no GitHub token" in cloud_runner._HEALTH["clone.fizzy"]["detail"]
    out = ("Cloning into 'x'...\nremote: Repository not found.\n"
           "fatal: repository 'https://github.com/dimagi-internal/fizzy.git/' not found\n")
    monkeypatch.setattr(cloud_runner.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=128, stderr=out, stdout=""))
    cloud_runner._clone_agent_repo("fizzy", {"GH_TOKEN": "t", **repo})
    check = cloud_runner._HEALTH["clone.fizzy"]
    assert check["status"] == "fail" and check["detail"].endswith("not found")
    monkeypatch.setattr(cloud_runner.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=0, stderr="", stdout=""))
    cloud_runner._clone_agent_repo("fizzy", {"GH_TOKEN": "t", **repo})
    assert cloud_runner._HEALTH["clone.fizzy"]["status"] == "ok"


def test_an_installed_agent_whose_clone_is_gone_is_cloned_again_at_start(cloud_runner, tmp_path, monkeypatch):
    """Else every other agent's turn loads its plugin empty until its own next turn."""
    root, plugins = tmp_path / "agents", tmp_path / ".claude" / "plugins"
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(root))
    monkeypatch.setattr(cloud_runner.pathlib.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cloud_runner, "_turn_values", lambda *a, **k: {})
    monkeypatch.setitem(cloud_runner._AGENT_DELEGATED, "fizzy", {"github-token": "lent"})
    monkeypatch.setattr(cloud_runner, "_RUNNER_ID", "r-1")
    plugins.mkdir(parents=True)
    known = plugins / "known_marketplaces.json"
    known.write_text(json.dumps({s: {"installLocation": str(root / s)} for s in ("fizzy", "hal", "odd")}))
    os.utime(known, (1, 1))
    _clone(root, "hal")
    rows = [{"agent_slug": s, "status": "ok", "repo": r} for s, r in (
        ("fizzy", "dimagi-internal/fizzy"), ("hal", "dimagi-internal/hal"),
        ("echo", "dimagi-internal/echo"), ("odd", "../evil"))]
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (200, rows))
    seen = []

    def clone(slug, env):
        seen.append((slug, env["GH_TOKEN"], env[cloud_runner.AGENT_REPO_ENV]))
        _clone(root, slug)

    monkeypatch.setattr(cloud_runner, "_LAZY_CLONER", clone)
    cloud_runner._github_readiness()
    assert seen == [("fizzy", "lent", "dimagi-internal/fizzy")]   # not hal's (here), echo's (not installed)
    moved = known.stat().st_mtime_ns
    assert moved > 10**9                                          # so turns get a new copy of the plugins
    cloud_runner._github_readiness()
    assert len(seen) == 1 and known.stat().st_mtime_ns == moved


@pytest.mark.parametrize("stored", [False, True])
def test_an_agent_whose_own_plugin_is_missing_is_prepared_before_its_turn(cloud_runner, tmp_path, monkeypatch, stored):
    """Its clone was there and its plugin was not: its turns ran with none of its skills."""
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path))
    monkeypatch.setattr(cloud_runner, "_is_stored_clone", lambda clone: stored)
    _clone(tmp_path, "muse")
    (tmp_path / "muse" / ".claude-plugin").mkdir()
    (tmp_path / "muse" / ".claude-plugin" / "plugin.json").write_text('{"name": "muse"}')
    have, prepared = ["canopy@canopy", "muse-two@muse-two"], []
    monkeypatch.setattr(cloud_runner, "_installed_plugins", lambda: have)
    monkeypatch.setattr(cloud_runner, "_LAZY_BOOTSTRAPPER", lambda s, env=None: prepared.append(s))
    cloud_runner._ensure_agent_clone("muse", stored=stored)
    cloud_runner._ensure_agent_clone("muse", stored=stored)         # still missing: not at every turn
    assert prepared == ["muse"]
    cloud_runner._OWN_PLUGIN_TRIED.clear()
    have.append("muse@muse")
    cloud_runner._ensure_agent_clone("muse", stored=stored)
    assert prepared == ["muse"]


def test_an_agents_first_clone_has_its_whole_history(cloud_runner, tmp_path, monkeypatch):
    """Agents compare with older versions of their repo, which a clone cut off at one commit cannot show."""
    ran = []

    class Done:
        returncode, stdout, stderr = 0, "", ""

    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path / "agents"))
    monkeypatch.setattr(cloud_runner.subprocess, "run", lambda argv, **k: ran.append(argv) or Done())
    cloud_runner._clone_agent_repo("fizzy", {cloud_runner.AGENT_REPO_ENV: "example/fizzy", "GH_TOKEN": "lent"})
    [argv] = [a for a in ran if "clone" in a]
    assert not [a for a in argv if a.startswith(("--depth", "--shallow", "--filter", "--single-branch"))]
