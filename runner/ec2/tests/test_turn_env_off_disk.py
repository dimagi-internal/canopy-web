"""Secrets off disk: each turn's env on tmpfs, gone when the turn ends.

* Review Focus 4: the turn's env file is gone after a turn that finished, raised,
  timed out or was stopped — and leftovers are swept at start.
* Review Focus 5: on a canopy CLI older than 0.2.736 (no `CANOPY_AGENT_ENV_FILE`
  readers), the legacy `~/.<slug>/.env` path is kept, so turns still read their PAT.
* The per-agent values are cached for the 5-minute TTL `cred sync` had.
* gog: each agent's own home and HKDF-derived password; a confined turn gets only
  its agent's three variables.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import threading

import pytest

TID = "0b6c1d2e-3f40-4a5b-8c6d-7e8f90a1b2c3"


@pytest.fixture
def off_disk(cloud_runner, monkeypatch, tmp_path):
    """A runner whose canopy CLI is new enough, with a tmpfs root under tmp_path."""
    monkeypatch.setenv("RUNNER_SECRET_FILES", "0")   # an older single-runner box opts in
    root = tmp_path / "run" / str(os.getuid())
    root.parent.mkdir(parents=True)
    monkeypatch.setenv("CANOPY_TURN_ENV_ROOT", str(root))
    monkeypatch.setattr(cloud_runner, "_canopy_cli_version", lambda **k: (0, 2, 736))
    monkeypatch.setattr(cloud_runner.pathlib.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path / "agents"))
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    monkeypatch.setattr(cloud_runner, "_TURN_VALUES", {})
    return cloud_runner, root


# ---- the gate (Review Focus 5) ---------------------------------------------------

def test_an_old_canopy_cli_keeps_the_legacy_env_file_and_turns_read_their_pat(off_disk, monkeypatch, tmp_path):
    mod, root = off_disk
    monkeypatch.setattr(mod, "_canopy_cli_version", lambda **k: (0, 2, 735))
    (tmp_path / "home" / ".eva").mkdir(parents=True)
    (tmp_path / "home" / ".eva" / ".env").write_text("CANOPY_WEB_PAT=eva-pat\n")
    (tmp_path / "agents" / "eva").mkdir(parents=True)
    monkeypatch.setattr(mod, "_api", lambda *a, **k: (200, {}))
    monkeypatch.setattr(mod, "_turn_values", lambda slug, **k: pytest.fail("no in-memory resolve on an old CLI"))
    assert mod.secrets_off_disk() is False
    assert "older than 0.2.736" in mod._HEALTH["secrets"]["detail"]
    env = mod._agent_env("eva")
    assert env["CANOPY_WEB_PAT"] == "eva-pat" and "CANOPY_AGENT_ENV_FILE" not in env
    # prepare --runner keeps writing files, and the legacy file is NOT removed.
    assert mod._off_disk_env({"X": "1"}) == {"X": "1"}
    assert not root.exists() or list(root.iterdir()) == []
    assert (tmp_path / "home" / ".eva" / ".env").exists()


def test_an_unknown_cli_version_is_the_legacy_path(off_disk, monkeypatch):
    mod, _ = off_disk
    monkeypatch.setattr(mod, "_canopy_cli_version", lambda **k: None)
    assert mod.secrets_off_disk() is False


def test_the_escape_hatch_keeps_files(off_disk, monkeypatch):
    mod, _ = off_disk
    monkeypatch.setenv("RUNNER_SECRET_FILES", "1")
    assert mod.secrets_off_disk() is False


def test_a_box_without_runners_keeps_its_files_unless_it_opts_in(off_disk, monkeypatch, tmp_path):
    """Deploy safety: new runner code on the live box (one runner, set up the old way)
    must not move its agents' secrets on its own. Only a runner set up by
    --install-runners is off disk by default."""
    mod, _ = off_disk
    monkeypatch.delenv("RUNNER_SECRET_FILES", raising=False)
    monkeypatch.setattr(mod, "RUNNERS_FILE", tmp_path / "no-runners.json")
    monkeypatch.setattr(mod, "RUNNER_INSTANCE", "")
    assert mod.secrets_off_disk() is False
    assert "RUNNER_SECRET_FILES=0" in mod._HEALTH["secrets"]["detail"]
    monkeypatch.setenv("RUNNER_SECRET_FILES", "0")       # the operator's opt-in
    assert mod.secrets_off_disk() is True
    monkeypatch.delenv("RUNNER_SECRET_FILES")
    monkeypatch.setattr(mod, "RUNNER_INSTANCE", "dimagi")           # a runner set up by --install-runners: on by default
    assert mod.secrets_off_disk() is True
    monkeypatch.setattr(mod, "RUNNER_INSTANCE", "")
    (tmp_path / "runners.json").write_text("{}")
    monkeypatch.setattr(mod, "RUNNERS_FILE", tmp_path / "runners.json")
    assert mod.secrets_off_disk() is True


# ---- backing off an agent whose credentials fail (review: retry budget) ---------------

def test_a_credential_failure_backs_the_agent_off_growing_and_resets(cloud_runner):
    mod = cloud_runner
    assert mod.backed_off_slugs(now=0) == []
    steps = [mod.note_cred_failure("eva", now=1000.0) - 1000.0 for _ in range(5)]
    assert steps == [60, 120, 300, 600, 600]
    assert mod.backed_off_slugs(now=1000.0 + 599) == ["eva"]
    assert mod.backed_off_slugs(now=1000.0 + 601) == []
    mod.note_cred_failure("eva", now=2000.0)
    mod.note_cred_success("eva")
    assert mod.backed_off_slugs(now=2000.0) == []
    assert mod.note_cred_failure("eva", now=3000.0) == 3060.0   # starts over


def test_a_failed_resolve_backs_off_and_the_claim_skips_that_agent(turn_box, monkeypatch):
    mod, root, timeline = turn_box
    monkeypatch.setattr(mod, "_turn_values", lambda slug, **k: None)
    monkeypatch.setattr(mod, "execute_prompt", lambda *a, **k: pytest.fail("ran without its credentials"))
    mod._run_turn("rid", _turn())
    assert mod.backed_off_slugs() == ["eva"]
    # REST claim says so…
    calls = []
    monkeypatch.setattr(mod, "_api", lambda m, path, body=None, **k: calls.append(path) or (204, None))
    monkeypatch.setattr(mod, "_observe_beat", lambda b: None)
    monkeypatch.setattr(mod, "honour_stops", lambda b: None)
    monkeypatch.setattr(mod, "maybe_self_refresh", lambda p: None)
    for name in ("_sync_session_views", "_drain_mint", "_drain_inbox"):
        monkeypatch.setattr(mod, name, lambda *a, **k: None)
    monkeypatch.setattr(mod, "_maybe_reread_credentials", lambda: None)
    monkeypatch.setattr(mod, "_credential_tick", lambda *a, **k: None)

    def stop_after(_s):
        mod._stop = True

    monkeypatch.setattr(mod.time, "sleep", stop_after)
    mod.run_over_rest("rid")
    assert "/runners/rid/claim?paused=eva" in calls
    # …and so does the WS claim frame.
    sent = []
    monkeypatch.setattr(mod, "_ws_request", lambda ws, frame, want, **k: sent.append(frame) or {})
    monkeypatch.setattr(mod, "_token_refused", lambda: False)
    monkeypatch.setattr(mod, "_memory_headroom_ok", lambda: True)
    mod._claim_and_run_once(object(), "rid")
    assert sent == [{"action": "claim", "paused": ["eva"]}]


def test_the_cli_version_is_parsed_and_cached(cloud_runner, monkeypatch):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "canopy, version 0.2.740\n", "")

    monkeypatch.setattr(cloud_runner.subprocess, "run", run)
    cloud_runner._forget_cli_version()
    assert cloud_runner._canopy_cli_version(now=1000.0) == (0, 2, 740)
    assert cloud_runner._canopy_cli_version(now=1100.0) == (0, 2, 740)
    assert len(calls) == 1
    assert cloud_runner._canopy_cli_version(now=1000.0 + cloud_runner.CLI_VERSION_TTL_SECONDS + 1)
    assert len(calls) == 2


def test_new_enough_and_a_tmpfs_root_turns_it_on(off_disk):
    mod, root = off_disk
    assert mod.secrets_off_disk() is True
    assert mod._HEALTH["secrets"]["status"] == "ok"
    env = mod._off_disk_env({"X": "1"})
    assert env["CANOPY_TURN_ENV_ROOT"] == str(root)   # prepare --runner writes no env files


# ---- the per-agent cache ------------------------------------------------------------

def test_values_are_resolved_in_memory_and_cached_for_the_ttl(off_disk, monkeypatch):
    mod, _ = off_disk
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw["env"]))
        return subprocess.CompletedProcess(argv, 0, json.dumps(
            {"agent": "eva", "source": "canopy-web", "values": {"CANOPY_WEB_PAT": f"pat-{len(calls)}"}}), "")

    monkeypatch.setattr(mod.subprocess, "run", run)
    monkeypatch.setattr(mod, "_bearer", lambda min_life=0: "crt_box")
    assert mod._turn_values("eva", now=1000.0) == {"CANOPY_WEB_PAT": "pat-1"}
    assert mod._turn_values("eva", now=1000.0 + mod._AGENT_ENV_TTL_SECONDS - 1) == {"CANOPY_WEB_PAT": "pat-1"}
    assert len(calls) == 1
    argv, env = calls[0]
    assert argv[1:] == ["cred", "env", "--slug", "eva", "--runner", "--agent-root", mod.AGENT_ROOT,
                        "--print-json"]
    assert env["CANOPY_TOKEN"] == "crt_box"          # the box's own token, never a PAT
    assert mod._turn_values("eva", now=1000.0 + mod._AGENT_ENV_TTL_SECONDS + 1) == {"CANOPY_WEB_PAT": "pat-2"}


def test_delegated_tokens_from_the_cli_are_staged_without_a_proofless_resolve(off_disk, monkeypatch):
    """When `--print-json` carries the resolve's `delegated` map (it resolved with the
    runner's proof), the runner uses it and makes no resolve of its own."""
    mod, _ = off_disk
    doc = {"agent": "eva", "source": "canopy-web", "values": {"X": "1"},
           "delegated": {"GOOGLE_ACCESS_TOKEN_me": "tok", "empty": ""}}
    monkeypatch.setattr(mod.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, json.dumps(doc), ""))
    monkeypatch.setattr(mod, "_bearer", lambda min_life=0: "crt")
    monkeypatch.setattr(mod, "_api", lambda *a, **k: pytest.fail("a proofless resolve was made"))
    assert mod._turn_values("eva") == {"X": "1"}
    assert mod._AGENT_DELEGATED["eva"] == {"GOOGLE_ACCESS_TOKEN_me": "tok"}


def test_a_failed_refresh_keeps_the_last_good_values(off_disk, monkeypatch):
    mod, _ = off_disk
    mod._TURN_VALUES["eva"] = (0.0, {"CANOPY_WEB_PAT": "good"})
    monkeypatch.setattr(mod.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "vault unreachable"))
    monkeypatch.setattr(mod, "_bearer", lambda min_life=0: "")
    assert mod._turn_values("eva", now=10_000.0) == {"CANOPY_WEB_PAT": "good"}
    assert mod._HEALTH["env.eva"]["status"] == "warn"


def test_off_disk_agent_env_never_reads_or_syncs_the_legacy_file(off_disk, monkeypatch, tmp_path):
    mod, _ = off_disk
    (tmp_path / "home" / ".eva").mkdir(parents=True)
    (tmp_path / "home" / ".eva" / ".env").write_text("CANOPY_WEB_PAT=stale\n")
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: pytest.fail("cred sync writes the legacy file"))
    monkeypatch.setattr(mod, "_api", lambda *a, **k: (200, {}))
    monkeypatch.setattr(mod, "_turn_values", lambda slug, **k: {"CANOPY_WEB_PAT": "fresh"})
    assert mod._agent_env("eva")["CANOPY_WEB_PAT"] == "fresh"


# ---- the turn's file (Review Focus 4) ------------------------------------------------

@pytest.fixture
def turn_box(off_disk, monkeypatch, tmp_path):
    mod, root = off_disk
    monkeypatch.setattr(mod, "_turn_values", lambda slug, **k: {"CANOPY_WEB_PAT": "eva-pat", "X": "1"})
    monkeypatch.setattr(mod, "_turn_cwd", lambda turn, tid, env=None: tmp_path)
    monkeypatch.setattr(mod, "_start_lease_renewal", lambda rid, tid: threading.Event())
    monkeypatch.setattr(mod, "_ship_transcript_rows", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_release_agent_worktree", lambda p: None)
    monkeypatch.setattr(mod, "_github_turn_env", lambda rid, turn: {})
    timeline = []
    monkeypatch.setattr(mod, "_api", lambda m, path, body=None, **k: timeline.append((path, body)) or (200, {}))
    with mod._TURNS_LOCK:
        mod._IN_FLIGHT[TID] = None
    yield mod, root, timeline
    with mod._TURNS_LOCK:
        mod._IN_FLIGHT.pop(TID, None)
    mod._clear_stop(TID)


def _turn():
    return {"id": TID, "agent_slug": "eva", "prompt": "do it", "origin_ref": {}}


def _ok(mod, seen):
    def execute(prompt, turn_id, emit, cwd=None, agent_slug=None, resume_session_id=None):
        path = pathlib.Path(mod._agent_env("eva")["CANOPY_AGENT_ENV_FILE"])
        seen.append((path, path.read_text(), path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777))
        return True, "done", "sid"
    return execute


def _raises(mod, seen):
    def execute(*a, **k):
        seen.append(pathlib.Path(mod._agent_env("eva")["CANOPY_AGENT_ENV_FILE"]))
        raise RuntimeError("the executor blew up")
    return execute


def _stopped(mod, seen):
    def execute(prompt, turn_id, emit, **k):
        seen.append(pathlib.Path(mod._agent_env("eva")["CANOPY_AGENT_ENV_FILE"]))
        mod.request_stop(turn_id, "a person pressed stop")
        return False, "turn ended: cancelled", ""
    return execute


def _timed_out(mod, seen):
    def execute(*a, **k):
        seen.append(pathlib.Path(mod._agent_env("eva")["CANOPY_AGENT_ENV_FILE"]))
        return False, "runner error: turn timed out after 3600s", ""
    return execute


@pytest.mark.parametrize("ending", [_ok, _raises, _stopped, _timed_out])
def test_the_turn_env_file_is_gone_however_the_turn_ends(turn_box, monkeypatch, ending):
    mod, root, _ = turn_box
    seen = []
    monkeypatch.setattr(mod, "execute_prompt", ending(mod, seen))
    mod._run_turn("rid", _turn())
    assert seen, "the turn never ran"
    path = seen[0][0] if isinstance(seen[0], tuple) else seen[0]
    assert path.parent == root / TID
    assert not path.exists() and not (root / TID).exists()
    assert list(root.iterdir()) == []


def test_the_turn_env_file_is_private_and_holds_the_values(turn_box, monkeypatch):
    mod, root, _ = turn_box
    seen = []
    monkeypatch.setattr(mod, "execute_prompt", _ok(mod, seen))
    mod._run_turn("rid", _turn())
    path, text, mode, dir_mode = seen[0]
    assert mode == 0o600 and dir_mode == 0o700
    assert "CANOPY_WEB_PAT=eva-pat\n" in text and "X=1\n" in text


def test_a_confined_turn_gets_no_env_file(turn_box, monkeypatch):
    mod, root, _ = turn_box
    monkeypatch.setattr(mod, "write_turn_env", lambda *a: pytest.fail("a caller's turn gets no agent env"))
    turn = {**_turn(), "caller_context": {"profile": "confined", "capability": {"name": "ask", "bash": []}}}
    monkeypatch.setattr(mod, "execute_prompt", lambda *a, **k: (True, "ok", ""))
    monkeypatch.setattr(mod, "_native_settings", lambda *a, **k: None)
    mod._run_turn("rid", turn)


def test_leftovers_are_swept_at_start(off_disk):
    mod, root = off_disk
    root.mkdir(mode=0o700)
    (root / "dead-turn-1").mkdir()
    (root / "dead-turn-1" / "env").write_text("CANOPY_WEB_PAT=leaked\n")
    (root / "stray").write_text("x")
    assert mod.sweep_turn_envs() == 2
    assert list(root.iterdir()) == []


def test_a_root_that_is_not_ours_is_not_used(off_disk, monkeypatch, tmp_path):
    mod, root = off_disk
    target = tmp_path / "elsewhere"
    target.mkdir()
    root.symlink_to(target)
    assert mod._turn_env_root() is None


def _finish(timeline):
    return [b for p, b in timeline if p == f"/turns/{TID}/finish"]


def test_a_turn_whose_env_cannot_be_resolved_fails_clearly_and_is_not_run(turn_box, monkeypatch):
    """Every restart empties the cache; a resolve that fails then must not run the
    turn with no agent env (its legacy file may be gone). It fails with the reason
    and no session, which canopy-web re-queues as a non-attempt."""
    mod, root, timeline = turn_box
    monkeypatch.setattr(mod, "_turn_values", lambda slug, **k: None)
    mod._TURN_ENV_ERRORS["eva"] = "vault: could not reach canopy-web"
    monkeypatch.setattr(mod, "execute_prompt", lambda *a, **k: pytest.fail("ran without its credentials"))
    mod._run_turn("rid", _turn())
    [finish] = _finish(timeline)
    assert finish == {"status": "failed",
                      "result_note": "[runner] could not resolve eva's credentials: vault: could not reach canopy-web"}
    assert "session_key" not in finish
    assert list(root.iterdir()) == []


def test_the_real_resolve_failure_reaches_the_note(off_disk, monkeypatch, tmp_path):
    mod, _ = off_disk
    monkeypatch.setattr(mod.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "vault not found"))
    monkeypatch.setattr(mod, "_bearer", lambda min_life=0: "")
    assert mod._turn_values("eva", now=1.0) is None
    assert "vault not found" in mod._TURN_ENV_ERRORS["eva"]


def test_a_turn_whose_env_file_cannot_be_written_fails_clearly(turn_box, monkeypatch):
    mod, root, timeline = turn_box

    def no_write(slug, turn_id, **k):
        mod._TURN_ENV_ERRORS[slug] = "[Errno 28] No space left on device"
        return None

    monkeypatch.setattr(mod, "write_turn_env", no_write)
    monkeypatch.setattr(mod, "execute_prompt", lambda *a, **k: pytest.fail("ran without its env file"))
    mod._run_turn("rid", _turn())
    [finish] = _finish(timeline)
    assert finish["status"] == "failed"
    assert finish["result_note"].startswith("[runner] could not write eva's per-turn credentials file: ")
    assert "No space left" in finish["result_note"]


def test_legacy_files_stay_until_an_off_disk_turn_of_that_agent_succeeds(turn_box, monkeypatch, tmp_path):
    mod, root, _ = turn_box
    legacy = tmp_path / "home" / ".eva" / ".env"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("CANOPY_WEB_PAT=eva-pat\n")
    monkeypatch.setattr(mod, "execute_prompt", lambda *a, **k: (False, "runner error: boom", ""))
    mod._run_turn("rid", _turn())
    assert legacy.exists() and not mod.off_disk_proven("eva")   # a failed turn proves nothing
    monkeypatch.setattr(mod, "execute_prompt", lambda *a, **k: (True, "done", "sid"))
    mod._run_turn("rid", _turn())
    assert not legacy.exists() and mod.off_disk_proven("eva")


def test_legacy_secret_files_are_removed(off_disk, tmp_path):
    mod, _ = off_disk
    files = [tmp_path / "home" / ".eva" / ".env", tmp_path / "home" / ".eva" / ".gws-sa-key.json",
             tmp_path / "agents" / "eva" / ".env", tmp_path / "agents" / "eva" / ".gws-sa-key.json"]
    for f in files:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("secret")
    keep = tmp_path / "agents" / "eva" / "README.md"
    keep.write_text("not a secret")
    removed = mod.remove_legacy_secret_files(["eva", "../etc"])
    assert sorted(removed) == sorted(map(str, files))
    assert not any(f.exists() for f in files) and keep.exists()


def test_a_bootstrap_beside_a_running_turn_keeps_that_agents_file(off_disk, monkeypatch, tmp_path):
    """A bootstrap runs beside the turns under way. An agent that filled its settings file
    (`canopy agent env`) keeps it while it works; the next pass, with it idle, takes it away."""
    mod, _ = off_disk
    files = {s: tmp_path / "home" / f".{s}" / ".env" for s in ("eva", "hal")}
    for slug, f in files.items():
        f.parent.mkdir(parents=True)
        f.write_text("secret")
        mod._off_disk_marker(slug).parent.mkdir(parents=True, exist_ok=True)
        mod._off_disk_marker(slug).write_text("1")
        (tmp_path / "agents" / slug).mkdir(parents=True)
    monkeypatch.setattr(mod, "TURN_STATE_ROOT", tmp_path / "turns")
    for name, answer in {"_await_signed_in": True, "_signed_in": True, "_run_bootstrap": None,
                         "_github_readiness": None, "_install_repo_worktree_shim": None,
                         "_guard_shared_clone": None}.items():
        monkeypatch.setattr(mod, name, lambda *a, _answer=answer, **k: _answer)
    monkeypatch.setattr(mod, "BOOTSTRAPPED_MARKER", tmp_path / "bootstrapped")
    monkeypatch.setattr(mod, "_IN_FLIGHT", {TID: None})
    mod._update_turn_state(TID, turn={"id": TID, "agent_slug": "hal"})
    mod.bootstrap_agent_fleet()
    assert files["hal"].exists() and not files["eva"].exists()
    mod._IN_FLIGHT.clear()
    mod.bootstrap_agent_fleet()
    assert not files["hal"].exists()


# ---- gog: one home and password per agent --------------------------------------------

def test_gog_password_matches_canopys_vectors(cloud_runner):
    assert cloud_runner.gog_password(bytes(range(32)), "eva") == \
        "ab2166c77a1c7ae28294765e11a5cac5758470a68352a5e872402d33388047fc"
    assert cloud_runner.gog_password(bytes(32), "ace") == \
        "7ee5d739a4ccab4ff159f9157a857e887702c7abb5617194923ba61cb84ebf59"


@pytest.fixture
def runner_secret(cloud_runner, monkeypatch, tmp_path):
    secret = tmp_path / "dimagi.gog-secret"
    secret.write_bytes(bytes(range(32)))
    monkeypatch.setenv("CANOPY_GOG_SECRET_FILE", str(secret))
    monkeypatch.setattr(cloud_runner.pathlib.Path, "home", lambda: tmp_path / "home")
    return secret


def test_each_agent_gets_its_own_gog_home_and_password(cloud_runner, runner_secret, tmp_path):
    eva, ace = cloud_runner.gog_env("eva"), cloud_runner.gog_env("ace")
    assert eva == {"GOG_HOME": str(tmp_path / "home" / ".gog" / "eva"), "GOG_KEYRING_BACKEND": "file",
                   "GOG_KEYRING_PASSWORD": "ab2166c77a1c7ae28294765e11a5cac5758470a68352a5e872402d33388047fc"}
    assert ace["GOG_KEYRING_PASSWORD"] != eva["GOG_KEYRING_PASSWORD"] and ace["GOG_HOME"].endswith("/ace")


def test_a_confined_mail_turn_gets_only_its_agents_three_variables(cloud_runner, runner_secret, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_child_safe_env",
                        lambda: {"PATH": "/bin", "GOG_KEYRING_PASSWORD": "box-wide", "GOG_HOME": "/box",
                                 "CANOPY_GOG_SECRET_FILE": str(runner_secret)})
    cap = {"name": "ask", "bash": ["canopy email reply"]}
    env = cloud_runner._confined_env("eva", cap, {})
    assert env["GOG_KEYRING_PASSWORD"] == cloud_runner.gog_env("eva")["GOG_KEYRING_PASSWORD"]
    assert env["GOG_HOME"].endswith("/.gog/eva") and env["GOG_KEYRING_BACKEND"] == "file"
    assert "CANOPY_GOG_SECRET_FILE" not in env and "box-wide" not in env.values()
    assert cloud_runner.gog_env("ace")["GOG_KEYRING_PASSWORD"] not in env.values()


def test_an_unreadable_runner_secret_gives_a_confined_turn_nothing(cloud_runner, runner_secret, monkeypatch):
    runner_secret.chmod(0o000)
    monkeypatch.setattr(cloud_runner, "_child_safe_env",
                        lambda: {"PATH": "/bin", "GOG_KEYRING_PASSWORD": "box-wide"})
    try:
        if os.access(runner_secret, os.R_OK):
            pytest.skip("running as root: the file stays readable")
        env = cloud_runner._confined_env("eva", {"bash": ["canopy email send"]}, {})
        assert not any(k.startswith("GOG_") for k in env)
    finally:
        runner_secret.chmod(0o400)


def test_without_a_runner_secret_a_confined_turn_keeps_todays_variables(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_child_safe_env",
                        lambda: {"PATH": "/bin", "GOG_KEYRING_PASSWORD": "box-wide", "GOG_KEYRING_BACKEND": "file"})
    env = cloud_runner._confined_env("eva", {"bash": ["canopy email send"]}, {})
    assert env["GOG_KEYRING_PASSWORD"] == "box-wide"


def test_the_inbox_poller_reads_each_mailbox_with_its_agents_password(cloud_runner, runner_secret, monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw.get("env") or {}))
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(cloud_runner.subprocess, "run", fake_run)
    for slug in ("eva", "ace"):
        cloud_runner._gog_runner(slug)(["gog", "gmail", "search", "--account", f"{slug}@x"], capture_output=True)
    (eva_argv, eva_env), (ace_argv, ace_env) = calls
    assert eva_env["GOG_KEYRING_PASSWORD"] == cloud_runner.gog_env("eva")["GOG_KEYRING_PASSWORD"]
    assert ace_env["GOG_KEYRING_PASSWORD"] == cloud_runner.gog_env("ace")["GOG_KEYRING_PASSWORD"]
    assert eva_env["GOG_HOME"].endswith("/eva") and ace_env["GOG_HOME"].endswith("/ace")


def test_drain_inbox_probes_each_mailbox_in_its_agents_gog_home(cloud_runner, runner_secret, monkeypatch):
    probes = []

    class _Inbox:
        @staticmethod
        def search_threads(account, client, max_threads=15, runner=None):
            probes.append((account, runner))
            return []

        @staticmethod
        def check_inbox(client, slug, **kw):
            return {}

    class _Due:
        @staticmethod
        def take_pending(): return set()
        @staticmethod
        def due(boxes, stamps, **kw): return [s for s in boxes if s not in stamps]
        @staticmethod
        def discovered_by(slug, rung): return "poll"

    monkeypatch.setattr(cloud_runner, "_inbox_core", lambda: (_Inbox, _Due))
    monkeypatch.setattr(cloud_runner, "_agent_mailboxes", lambda: {
        "eva": {"account": "eva@x", "client": "canopy"}, "ace": {"account": "ace@x", "client": "canopy"}})
    monkeypatch.setattr(cloud_runner, "_log", lambda m, **_k: None)
    cloud_runner._INBOX_STAMPS.clear()
    cloud_runner._GOG_CLIENT_LIVE.clear()
    seen_env = []
    monkeypatch.setattr(cloud_runner.subprocess, "run",
                        lambda argv, **kw: seen_env.append(kw["env"]) or subprocess.CompletedProcess(argv, 0, "", ""))
    cloud_runner._drain_inbox("rid")
    assert {a for a, _ in probes} == {"eva@x", "ace@x"}
    for account, runner in probes:
        runner(["gog"], capture_output=True)
    assert {e["GOG_HOME"].rsplit("/", 1)[-1] for e in seen_env} == {"eva", "ace"}
    cloud_runner._INBOX_STAMPS.clear()
    cloud_runner._GOG_CLIENT_LIVE.clear()


# ---- a turn held on a site's page never holds the agent's own login there -------------

def test_a_page_turn_leaves_the_agents_own_site_login_out_of_its_env(turn_box, monkeypatch):
    """canopy-web says (`page_site`) this chat is held on a connect-labs page, where the
    agent reaches the site only as the person who sent: LABS_MCP_TOKEN is in neither the
    turn's environment nor its env file, and CANOPY_PAGE_SITE tells its helpers why."""
    mod, root, _ = turn_box
    monkeypatch.setattr(mod, "_turn_values",
                        lambda slug, **k: {"CANOPY_WEB_PAT": "eva-pat", "LABS_MCP_TOKEN": "own-labs"})
    seen = []

    def execute(prompt, turn_id, emit, **k):
        env = mod._agent_env("eva")
        seen.append((env, pathlib.Path(env["CANOPY_AGENT_ENV_FILE"]).read_text()))
        return True, "done", "sid"

    monkeypatch.setattr(mod, "execute_prompt", execute)
    mod._run_turn("rid", {**_turn(), "page_site": {"site": "connect-labs",
                                                   "withheld": ["LABS_MCP_TOKEN"]}})
    env, text = seen[0]
    assert "LABS_MCP_TOKEN" not in env and "own-labs" not in text
    assert env["CANOPY_PAGE_SITE"] == "connect-labs"
    assert env["CANOPY_WEB_PAT"] == "eva-pat" and "CANOPY_WEB_PAT=eva-pat\n" in text
    # The next turn on this thread is an ordinary one: it holds the login again.
    seen.clear()
    mod._run_turn("rid", _turn())
    env, text = seen[0]
    assert env["LABS_MCP_TOKEN"] == "own-labs" and "CANOPY_PAGE_SITE" not in env


def test_the_page_site_block_is_validated(cloud_runner):
    mod = cloud_runner
    assert mod.page_site({}) == ("", frozenset())
    assert mod.page_site({"page_site": {"site": "a b", "withheld": ["X"]}}) == ("", frozenset())
    assert mod.page_site({"page_site": {"site": "connect-labs", "withheld": ["OK_1", "no;rm"]}}) == \
        ("connect-labs", frozenset({"OK_1"}))


# ---- the env file reads back the same from a shell and from every parser ---------------

ENV_VALUES = {
    "PLAIN": "ace@example.com",
    "URL": "https://x.example/a?b=1&c=2",
    "SPACES": "FakeV1 fm2_abc=,fm2_d",
    "SYMBOLS": 'p!a ss&$HOME#y`z`|"q"',
    "QUOTED": '"a b"',
    "APOSTROPHE": "it's here",
    "ENDS_IN_APOSTROPHE": "the boys'",
    "BACKSLASH": "a\\b c",
    "EQUALS_FIRST": "=ls",
    "EMPTY": "",
    "JSON": json.dumps({"k": "a b", "pem": "-----X\nY\n"}),
    "JSON_APOSTROPHE": json.dumps({"note": "it's $5"}),
}


def _same(name, got):
    if name == "JSON_APOSTROPHE":
        return json.loads(got) == json.loads(ENV_VALUES[name])
    return got == ENV_VALUES[name]


@pytest.fixture
def env_file(off_disk, monkeypatch):
    mod, _ = off_disk
    monkeypatch.setattr(mod, "_turn_values", lambda slug, **k: dict(ENV_VALUES))
    return mod, pathlib.Path(mod.write_turn_env("eva", TID)["CANOPY_AGENT_ENV_FILE"])


def test_sourcing_the_turn_env_file_prints_nothing_and_gives_the_values(env_file):
    _, path = env_file
    for name in ENV_VALUES:
        r = subprocess.run(["bash", "-c", f'. "$0"; printf %s "${name}"', str(path)], capture_output=True, text=True)
        assert r.stderr == "" and _same(name, r.stdout), name


def test_a_parser_that_takes_one_quote_pair_off_reads_the_same_values(env_file):
    mod, path = env_file
    got = dict(line.split("=", 1) for line in path.read_text().splitlines() if not line.startswith("#"))
    for name in ENV_VALUES:
        assert _same(name, mod._unquoted(got[name])), name


def test_the_turns_environment_keeps_a_values_own_apostrophe(env_file):
    mod, _ = env_file
    env = mod._agent_env("eva")
    assert env["ENDS_IN_APOSTROPHE"] == "the boys'" and env["SYMBOLS"] == ENV_VALUES["SYMBOLS"]


# ---- a value with line breaks (a PEM key) reaches the turn -------------------------------

PEM = "-----BEGIN KEY-----\nabc=\nSTRAY=not-a-variable\n-----END KEY-----\n"


@pytest.fixture
def pem_turn(off_disk, monkeypatch):
    """The canopy CLI's answer for an agent holding a PEM and a name no variable can have."""
    mod, _ = off_disk
    logs = []
    monkeypatch.setattr(mod, "_log", lambda m, **_k: logs.append(m))
    monkeypatch.setattr(mod, "_TURN_VALUE_GAPS", {})
    monkeypatch.setattr(mod, "_api", lambda *a, **k: (200, {}))
    monkeypatch.setattr(mod, "_cred_env_doc", lambda slug, turn_id, **k: {
        "agent": slug, "source": "canopy-web", "values": {"SIGNING_KEY": PEM, "CANOPY_WEB_PAT": "w", "NONE": ""},
        "not_handed": [{"name": "signing.pem", "why": "its name cannot be an environment variable"}]})
    return mod, logs


def test_a_multi_line_value_reaches_the_turns_process_and_its_file(pem_turn):
    """End to end but for Claude: resolve, file, environment, and a child started with them."""
    mod, logs = pem_turn
    path = pathlib.Path(mod.write_turn_env("eva", TID)["CANOPY_AGENT_ENV_FILE"])
    env = mod._agent_env("eva")
    child = subprocess.run(["bash", "-c", 'printf %s "$SIGNING_KEY"'], env=env, capture_output=True, text=True)
    assert child.stdout == PEM and env["NONE"] == ""
    assert "STRAY" not in env
    lines = path.read_text().splitlines()
    assert [mod._read_multiline(ln) for ln in lines if ln.startswith(mod.MULTILINE_MARK)] == [("SIGNING_KEY", PEM)]
    assert [ln for ln in lines if not ln.startswith("#")] == ["CANOPY_WEB_PAT=w", "NONE="]
    assert os.stat(path).st_mode & 0o777 == 0o600
    mod.remove_turn_env(TID)
    assert not path.exists()
    assert "BEGIN KEY" not in "\n".join(logs)


def test_a_withheld_multi_line_value_stays_withheld(pem_turn):
    mod, _ = pem_turn
    path = pathlib.Path(mod.write_turn_env("eva", TID, withheld=frozenset({"SIGNING_KEY"}))["CANOPY_AGENT_ENV_FILE"])
    assert "SIGNING_KEY" not in path.read_text()


def test_a_value_the_turn_cannot_have_is_named_to_it_and_in_health(pem_turn):
    mod, logs = pem_turn
    env = mod._agent_env("eva")
    assert "signing.pem: its name cannot" in env["CANOPY_VAULT_GAPS"]
    check = mod._HEALTH["env.eva"]
    assert check["status"] == "warn" and "signing.pem" in check["detail"]
    assert any("signing.pem" in ln for ln in logs)


def test_a_box_that_keeps_files_reads_a_multi_line_value_from_them(off_disk, monkeypatch, tmp_path):
    mod, _ = off_disk
    monkeypatch.setenv("RUNNER_SECRET_FILES", "1")
    monkeypatch.setattr(mod, "_api", lambda *a, **k: (200, {}))
    (tmp_path / "home" / ".eva").mkdir(parents=True)
    (tmp_path / "home" / ".eva" / ".env").write_text(mod._env_line("SIGNING_KEY", PEM) + "\nPLAIN=x\n")
    env = mod._agent_env("eva")
    assert env["SIGNING_KEY"] == PEM and env["PLAIN"] == "x"


def test_a_value_no_plain_quote_pair_holds_is_left_for_parsers(cloud_runner):
    assert cloud_runner._env_line("T", "fake_Ab1-_.:/@%+=,x") == "T=fake_Ab1-_.:/@%+=,x"
    assert cloud_runner._env_line("T", "it's $5") == "T=it's $5"
    assert cloud_runner._env_line("T", "a b\\") == "T=a b\\"


# ---- values one command reads when it runs --------------------------------------------

ACCOUNT_KEY = '{"client_email": "p@example.com", "private_key": "made up"}'


def _runs(mod, monkeypatch, values, *, cli):
    """One turn of an agent holding `values`, as it saw them: (its environment, its on-use file or "")."""
    seen = []

    def execute(*_a, **_k):
        env = mod._agent_env("eva")
        path = env.get("CANOPY_ON_USE_FILE")
        seen.append((env, path, pathlib.Path(path).read_text() if path else "",
                     pathlib.Path(env["CANOPY_AGENT_ENV_FILE"]).read_text()))
        return True, "done", "sid"

    monkeypatch.setattr(mod, "_canopy_cli_version", lambda **k: cli)
    monkeypatch.setattr(mod, "_turn_values", lambda slug, **k: dict(values))
    monkeypatch.setattr(mod, "execute_prompt", execute)
    mod._run_turn("rid", _turn())
    return seen[0]


def test_the_key_to_other_agents_accounts_is_in_no_turns_environment(turn_box, monkeypatch):
    """On 31 Dec 2026 a command that listed its environment printed the key that resets agents' Google
    accounts, in a turn that had no use for it."""
    mod, root, _ = turn_box
    values = {"CANOPY_WEB_PAT": "eva-pat", "GOOGLE_PROVISIONER_KEY": ACCOUNT_KEY}
    env, path, on_use, env_file = _runs(mod, monkeypatch, values, cli=mod.ON_USE_MIN_CLI)
    assert "GOOGLE_PROVISIONER_KEY" not in env and "made up" not in " ".join(env.values())
    assert "GOOGLE_PROVISIONER_KEY" not in env_file and "CANOPY_WEB_PAT=eva-pat" in env_file
    assert f"GOOGLE_PROVISIONER_KEY='{ACCOUNT_KEY}'" in on_use and "eva-pat" not in on_use
    assert not pathlib.Path(path).exists() and list(root.iterdir()) == []


def test_an_older_canopy_cli_still_finds_the_key_where_it_looks(turn_box, monkeypatch):
    mod, _, _ = turn_box
    values = {"CANOPY_WEB_PAT": "eva-pat", "GOOGLE_PROVISIONER_KEY": ACCOUNT_KEY}
    env, path, _, _ = _runs(mod, monkeypatch, values, cli=(0, 2, 1246))
    assert env["GOOGLE_PROVISIONER_KEY"] == ACCOUNT_KEY and path is None


def test_an_agent_without_such_a_value_gets_no_such_file(turn_box, monkeypatch):
    mod, _, _ = turn_box
    env, path, _, _ = _runs(mod, monkeypatch, {"CANOPY_WEB_PAT": "eva-pat"}, cli=mod.ON_USE_MIN_CLI)
    assert path is None and env["CANOPY_WEB_PAT"] == "eva-pat"


def test_a_cli_updated_while_a_turn_starts_does_not_lose_the_key(off_disk, monkeypatch):
    """The files were written for the older CLI, so the environment stays what they say."""
    mod, _ = off_disk
    monkeypatch.setattr(mod, "_api", lambda *a, **k: (200, {}))
    monkeypatch.setattr(mod, "_turn_values", lambda slug, **k: {"GOOGLE_PROVISIONER_KEY": ACCOUNT_KEY})
    monkeypatch.setattr(mod, "_canopy_cli_version", lambda **k: (0, 2, 1246))
    files = mod.write_turn_env("eva", TID)
    monkeypatch.setattr(mod._TURN_ENV, "extra", files, raising=False)
    monkeypatch.setattr(mod, "_canopy_cli_version", lambda **k: mod.ON_USE_MIN_CLI)
    assert mod._agent_env("eva")["GOOGLE_PROVISIONER_KEY"] == ACCOUNT_KEY
