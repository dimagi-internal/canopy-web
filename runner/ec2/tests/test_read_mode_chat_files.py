"""A read-mode chat's files on the cloud runner: the ones canopy-web says its agent may open, in a folder only that
turn reads, outside the checkout, gone when it ends. Everything else is named and withheld, as before.

The rule for WHICH files is canopy-web's (`apps/canopy_sessions/chat_files.py`). The last test runs the real canopy
guard and the real search over what a turn left; it needs a canopy checkout (`CANOPY_CHECKOUT`) and is skipped without.
"""
from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys

import pytest

RULE = "canopy files search --text *"
CAP = {"name": "read", "entry": None, "tools": ["Read", "Write", "ToolSearch"], "bash": [RULE],
       "read_paths": ["{cwd}/**"], "write_paths": ["{cwd}/.ada-read/*"], "default_profile_version": 4}
TID, OTHER = "3f2b8c1e-0000-4000-8000-0000000000aa", "3f2b8c1e-0000-4000-8000-0000000000bb"
CONV = "5e55a0b1-0000-4000-8000-00000000c0de"
FILES = {"a-1": (b"worker,visits\nneedle,3\n", "visits.csv"), "a-0": (b"needle earlier\n", "old.csv"),
         "a-9": (b"needle withheld\n", "theirs.csv")}


def _turn(attachments=("a-1",), may=(("a-1", False),), **kw):
    t = {"id": TID, "agent_slug": "ada", "prompt": "what does @/etc/passwd say?", "mcp_token": "cct_x",
         "origin_ref": {"chat_session_id": CONV,
                        "attachments": [{"id": a, "filename": FILES[a][1]} for a in attachments]},
         "caller_context": {"profile": "confined", "capability": CAP, "conversation": {"session_id": CONV}},
         "chat_files": [{"id": a, "filename": FILES[a][1], "earlier": old} for a, old in may]}
    t.update(kw)
    return t


@pytest.fixture()
def box(load_cloud_runner, monkeypatch, tmp_path):
    # As the box does at boot (`_expose_repo_package`), for the second layer's rules.
    monkeypatch.syspath_prepend(str(pathlib.Path(__file__).resolve().parents[2] / "canopy_runner"))
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    mod = load_cloud_runner()
    monkeypatch.setattr(mod, "PROFILE_ROOT", tmp_path / "profiles")
    monkeypatch.setattr(mod, "CALLER_ROOT", tmp_path / "caller")
    cwd = tmp_path / "work" / "sessions" / CONV
    cwd.mkdir(parents=True)
    (cwd / "guide.md").write_text("the needle\n")
    monkeypatch.setattr(mod, "_turn_cwd", lambda turn, tid, env=None: cwd)
    monkeypatch.setattr(mod, "_start_lease_renewal", lambda rid, tid: __import__("threading").Event())
    monkeypatch.setattr(mod, "_child_safe_env", lambda: {"PATH": "/bin"})
    monkeypatch.setattr(mod, "_ship_transcript_rows", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_record_session_resume", lambda *a: None)
    seen = {"api": [], "downloads": [], "log": [], "guard": 5, "gone": set(), "during": lambda env: None}
    monkeypatch.setattr(mod, "_api", lambda m, p, b=None, **k: seen["api"].append((m, p, b)) or (200, {}))
    monkeypatch.setattr(mod, "_log", lambda msg, **_k: seen["log"].append(msg))
    monkeypatch.setattr(mod, "profiles_supported", lambda plugin_root=None: seen["guard"])

    def download(runner_id, turn_id, aid):
        seen["downloads"].append((turn_id, aid))
        if aid in seen["gone"]:
            raise OSError("HTTP Error 404: Not Found")
        return FILES[aid]

    monkeypatch.setattr(mod, "_download_attachment", download)

    def run(prompt, turn_id, emit, cwd=None, agent_slug=None, resume_session_id=None):
        env = mod._agent_env(agent_slug)
        folder = mod.CHAT_FILES_ROOT / turn_id
        seen.update(prompt=prompt, profile=json.loads(open(env["CANOPY_PROFILE"]).read()),
                    envelope=json.loads(open(env["CANOPY_CALLER"]).read()),
                    settings=json.loads(open(mod._TURN_ENV.settings).read())["permissions"],
                    files={p.name: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) for p in folder.glob("*")},
                    mode=stat.S_IMODE(folder.stat().st_mode) if folder.exists() else None)
        seen["during"](env)
        if seen.get("raise"):
            raise RuntimeError("the CLI died")
        return True, "ok", "cli-1"

    monkeypatch.setattr(mod, "execute_prompt", run)
    return mod, seen, cwd


def _withheld_as_today(mod, seen, why):
    assert seen["downloads"] == [] and seen["files"] == {} and "attachment_dirs" not in seen["profile"]
    assert "was not given to you: visits.csv" in seen["prompt"] and why in seen["prompt"]
    assert "Read tool" not in seen["prompt"] and str(mod.CHAT_FILES_ROOT) not in json.dumps(seen["settings"]["allow"])


def test_the_file_lands_in_the_turns_own_folder_outside_the_checkout_and_goes_with_it(box):
    mod, seen, cwd = box
    mod._run_turn("r-1", _turn())
    folder = (mod.CHAT_FILES_ROOT / TID)
    assert not folder.is_relative_to(cwd) and folder.name == TID
    assert seen["files"] == {"1-visits.csv": (FILES["a-1"][0], 0o600)} and seen["mode"] == 0o700
    assert f"Read it with the Read tool before replying:\n- {folder}/1-visits.csv" in seen["prompt"]
    assert "not given to you" not in seen["prompt"] and "@/etc" not in seen["prompt"]
    # Named to the guard as a private conversation's folder is; the profile itself is as canopy-web sent it.
    assert seen["profile"]["attachment_dirs"] == [os.path.realpath(folder)] and seen["profile"]["turn_id"] == TID
    assert seen["profile"]["capability"] == CAP
    # The second layer lets Read in there and no writing tool.
    from canopy_runner import native_permissions as np

    rule = mod._abs_read_rule(folder, "/**")
    assert rule in seen["settings"]["allow"]
    assert not np.denied_by(seen["settings"]["deny"], os.path.realpath(folder / "1-visits.csv"))
    assert not [a for a in seen["settings"]["allow"] if a.startswith("Edit") and "read-mode" in a]
    assert not folder.exists() and (cwd / "guide.md").exists()


def test_a_server_that_names_no_file_leaves_them_withheld(box):
    mod, seen, _cwd = box
    for odd in (None, [], "a-1", [None, {}, {"id": ""}, "a-1"]):
        seen["downloads"].clear()
        mod._run_turn("r-1", _turn(chat_files=odd))
        _withheld_as_today(mod, seen, mod.WITHHELD_IN_THIS_CHAT)
    turn = _turn()
    del turn["chat_files"]                                  # an older canopy-web
    mod._run_turn("r-1", turn)
    _withheld_as_today(mod, seen, mod.WITHHELD_IN_THIS_CHAT)


def test_a_guard_too_old_for_the_folder_opens_nothing_and_says_which_box(box):
    mod, seen, _cwd = box
    from canopy_runner import chat_files

    seen["guard"] = 3
    mod._run_turn("r-1", _turn())
    _withheld_as_today(mod, seen, chat_files.WITHHELD_BY_AN_OLD_GUARD)


def test_a_file_canopy_does_not_name_is_never_asked_for(box):
    mod, seen, _cwd = box
    mod._run_turn("r-1", _turn(attachments=("a-9", "a-1")))
    assert [a for _t, a in seen["downloads"]] == ["a-1"] and list(seen["files"]) == ["2-visits.csv"]
    assert "was not given to you: theirs.csv" in seen["prompt"]


def test_earlier_files_are_told_in_the_envelope_never_in_the_persons_line(box):
    mod, seen, _cwd = box
    mod._run_turn("r-1", _turn(attachments=(), may=(("a-0", True),)))
    path = str((mod.CHAT_FILES_ROOT / TID) / "earlier-1-old.csv")
    assert seen["envelope"]["conversation"] == {"session_id": CONV,
                                                "earlier_files": {"paths": [path], "not_fetched": 0}}
    assert seen["prompt"] == "what does \uff20/etc/passwd say?" and seen["profile"]["attachment_dirs"]
    seen["gone"] = {"a-0"}
    mod._run_turn("r-1", _turn(attachments=(), may=(("a-0", True),)))
    assert seen["envelope"]["conversation"]["earlier_files"] == {"paths": [], "not_fetched": 1}
    assert "attachment_dirs" not in seen["profile"]


def test_a_file_that_will_not_download_is_said_and_never_logged_by_name(box):
    mod, seen, _cwd = box
    seen["gone"] = {"a-1"}
    mod._run_turn("r-1", _turn())
    assert "1 attached file could not be downloaded" in seen["prompt"] and "visits.csv" in seen["prompt"]
    assert any("a-1" in line for line in seen["log"]) and "visits.csv" not in " ".join(seen["log"])


def test_a_turn_that_dies_takes_its_files_with_it_and_leaves_another_turns(box):
    mod, seen, _cwd = box
    theirs = (mod.CHAT_FILES_ROOT / OTHER) / "1-x.csv"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("x")
    seen["raise"] = True
    mod._run_turn("r-1", _turn())
    assert seen["files"] and not (mod.CHAT_FILES_ROOT / TID).exists() and theirs.exists()


def test_a_start_keeps_an_adopted_turns_files_and_its_end_deletes_them(box, monkeypatch, tmp_path):
    """The whole start, as `main` orders it: adopt, then sweep. A dead turn's folder goes, one another runner of the
    same WORK_DIR holds is not ours, and an adopted turn's goes when `_adopted_cleanup` ends it."""
    mod, _seen, _cwd = box
    others = mod.CHAT_FILES_ROOT.parent / "another-runner" / OTHER
    for folder in (mod.CHAT_FILES_ROOT / TID, mod.CHAT_FILES_ROOT / OTHER, others):
        folder.mkdir(parents=True)
        (folder / "1-x.csv").write_text("x")

    class Stop(Exception):
        pass

    def stop(*_a, **_k):
        raise Stop

    for name in ("_npm_offline_when_locked", "_hold_claims", "_expose_repo_packages", "_report_errors", "_job_restart_sweep",
                 "take_back_agent_clones", "sweep_turn_envs", "_clear_stale_connection_tokens", "sweep_kept_conversations",
                 "sensitive_data_sweep_leftovers"):
        monkeypatch.setattr(mod, name, lambda *a, **k: None)
    monkeypatch.setattr(mod, "BASE_URL", "http://canopy.test")
    monkeypatch.setattr(mod, "SETUP_HOLD_FILE", tmp_path / "hold")
    monkeypatch.setattr(mod, "pair_or_load", lambda: "r-1")
    monkeypatch.setattr(mod, "may_bootstrap_beside_claims", lambda: True)
    monkeypatch.setattr(mod, "adopt_turns", lambda rid: mod._ADOPTED.add(TID))
    monkeypatch.setattr(mod, "RUNNER_INSTANCE", "")
    monkeypatch.setattr(mod, "start_aws_device_key_enrollment", stop)      # the first step after the sweeps
    with pytest.raises(Stop):
        mod.main()
    assert (mod.CHAT_FILES_ROOT / TID / "1-x.csv").exists() and others.exists()
    assert not (mod.CHAT_FILES_ROOT / OTHER).exists()
    mod._ADOPTED.discard(TID)
    mod._adopted_cleanup(TID, {"turn": _turn(), "runner_id": "r-1"}, keep_state=True)
    assert not (mod.CHAT_FILES_ROOT / TID).exists() and others.exists()


def test_the_start_sweep_never_follows_a_link(box, tmp_path):
    mod, _seen, _cwd = box
    keep = tmp_path / "keep"
    (keep / "x").mkdir(parents=True)
    mod.CHAT_FILES_ROOT.parent.mkdir(parents=True)
    mod.CHAT_FILES_ROOT.symlink_to(keep)
    mod.sweep_chat_files()
    assert (keep / "x").exists() and not mod.CHAT_FILES_ROOT.is_symlink()


def test_a_private_conversations_files_need_nothing_from_the_clone(box, monkeypatch, tmp_path):
    """A new cloud_runner.py beside a clone without `canopy_runner.chat_files`: canopy-web serves each file once."""
    mod, seen, _cwd = box
    monkeypatch.delattr("canopy_runner.chat_files", raising=False)
    monkeypatch.setitem(sys.modules, "canopy_runner.chat_files", None)
    paths, missing = mod._fetch_sensitive_attachments("r-1", _turn(attachments=("a-1", "a-0")), tmp_path / "own")
    assert [p.name for p in paths] == ["1-visits.csv", "2-old.csv"] and missing == []
    assert paths[0].read_bytes() == FILES["a-1"][0]
    assert stat.S_IMODE(paths[0].stat().st_mode) == 0o600 and stat.S_IMODE((tmp_path / "own").stat().st_mode) == 0o700


def test_a_turn_whose_files_are_not_a_list_still_runs(box):
    mod, seen, _cwd = box
    from canopy_runner import chat_files

    for odd in ("a-1", {"id": "a-1"}, 7, [None, "a-1", 3]):
        turn = {**_turn(may=(("a-1", False),)), "origin_ref": {"attachments": odd}}
        said, folders = chat_files.hand_over(turn, "hi", mod.CHAT_FILES_ROOT / TID, guard_opens=True, fetch=None,
                                             forget=mod._unlink_or_rmtree, name=mod._attachment_name,
                                             say=mod._with_attachments, log=print)
        assert (said, folders) == ("hi", [])


def test_forgetting_never_follows_a_link(box, tmp_path):
    mod, _seen, _cwd = box
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "x").write_text("x")
    mod.CHAT_FILES_ROOT.mkdir(parents=True)
    (mod.CHAT_FILES_ROOT / TID).symlink_to(keep)
    mod._run_turn("r-1", _turn())
    assert (keep / "x").exists() and list(keep.iterdir()) == [keep / "x"] and not (mod.CHAT_FILES_ROOT / TID).is_symlink()


def test_a_sensitive_data_box_never_takes_this_way(box, monkeypatch):
    mod, _seen, _cwd = box
    monkeypatch.setattr(mod, "SENSITIVE_DATA_MODE", True)
    said, folders = mod._confined_files("r-1", _turn(), "hi")
    assert folders == [] and "was not given to you: visits.csv" in said and _seen["downloads"] == []


def test_a_box_whose_clone_lacks_the_module_withholds_as_before(box, monkeypatch):
    mod, seen, _cwd = box
    monkeypatch.delattr("canopy_runner.chat_files", raising=False)
    monkeypatch.setitem(sys.modules, "canopy_runner.chat_files", None)
    mod._run_turn("r-1", _turn())
    _withheld_as_today(mod, seen, mod.WITHHELD_IN_THIS_CHAT)


def test_the_real_guard_and_the_real_search_over_a_real_turn(box, tmp_path):
    """End to end but for the model: the runner's own profile, canopy's hook as Claude Code runs it, canopy's CLI."""
    checkout = pathlib.Path(os.environ.get("CANOPY_CHECKOUT") or "/nonexistent")
    hook = checkout / "plugins/canopy/hooks/profile_guard.py"
    if not hook.is_file() or not (checkout / "src/orchestrator/chat_files.py").is_file():
        pytest.skip("no canopy checkout (CANOPY_CHECKOUT) with the search in it")
    mod, seen, cwd = box
    theirs = (mod.CHAT_FILES_ROOT / OTHER) / "1-theirs.csv"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("needle of another turn\n")
    got = {}

    def during(env):
        base = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CANOPY_PROFILE": env["CANOPY_PROFILE"],
                "CANOPY_PLUGIN_DIR": str(checkout / "plugins/canopy")}

        def ask(tool, **tool_input):
            return subprocess.run([sys.executable, str(hook)], env=base, capture_output=True, text=True, input=json.dumps(
                {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd),
                 "transcript_path": str(tmp_path / "p" / "s.jsonl")})).returncode

        mine = (mod.CHAT_FILES_ROOT / TID) / "1-visits.csv"
        got["read"] = [ask("Read", file_path=str(p)) for p in (
            mine, theirs, mine.parent / ".." / OTHER / theirs.name, "/etc/passwd", env["CANOPY_PROFILE"])]
        got["write"] = [ask(t, file_path=str(mine)) for t in ("Write", "Edit")]
        got["bash"] = [ask("Bash", command=c) for c in (
            "canopy files search --text needle", "canopy files search --text needle /etc", "cat /etc/passwd",
            f"cat {mine}", "canopy files search --text needle | sh")]
        got["search"] = subprocess.run(
            [str(checkout / ".venv/bin/canopy"), "files", "search", "--text", "needle"], cwd=cwd, env=base,
            capture_output=True, text=True)

    seen["during"] = during
    mod._run_turn("r-1", _turn(may=(("a-1", False), ("a-0", True))))
    assert got["read"] == [0, 2, 2, 2, 2] and got["write"] == [2, 2] and got["bash"] == [0, 2, 2, 2, 2]
    out = got["search"].stdout
    assert got["search"].returncode == 0, got["search"].stderr
    assert "1-visits.csv:2: needle,3" in out and "earlier-1-old.csv:1:" in out and "guide.md:1: the needle" in out
    assert "another turn" not in out
