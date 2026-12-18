"""A new session stuck on the folder-trust prompt can be answered from canopy.

The case behind this: a chat canopy started in a repository this machine had never
trusted (reef, on acedimagi) sat on Claude Code's "Accessing workspace … trust this
folder and its repository" prompt. canopy said "waiting on you" with no button, so
only a person at the laptop could start it.
"""
import json
import subprocess

import pytest

from canopy_runner import claude_trust, emdash, hooks, startup_watch, transcript
from canopy_runner import sessions as sessions_mod
from canopy_runner.menu import DOWN, find_menu
from tests.test_menu_unnumbered import AUTOCOMPACT, TRUST
from tests.test_startup_watch import _Cfg, _Client

CREATED = 1_000.0
TASK = "c-reply-ok-78f2"
ROOT = "/Users/someone/emdash/repositories/reef"


def _stalled(trust_root):
    startup_watch.note_created("reef", TASK, now=lambda: CREATED)
    s = [{"emdash_task": TASK, "project": "reef"}]
    startup_watch.attach_stall_markers(
        s, has_transcript=lambda p, t: False, trust_root=trust_root,
        now=lambda: CREATED + 600)
    return s[0].get("question")


class Emdash:
    """emdash showing `screen` for the task; records what was pressed."""
    def __init__(self, screen):
        self.screen, self.sent = screen, None

    def read_terminal(self, *a, **k):
        return self.screen

    def send_keys(self, task, keys, **k):
        self.sent = keys


def test_an_untrusted_repository_puts_one_yes_button_on_the_marker():
    q = _stalled(lambda p, t: ROOT)
    assert q["options"] == [{"number": startup_watch.TRUST_YES_NUMBER,
                             "label": "Yes, I trust this folder and its repository",
                             "description": ""}]
    assert ROOT in q["question"]
    assert "whole repository" in q["body"]     # the consequence is on the card
    assert startup_watch.offers_trust(TASK)


@pytest.mark.parametrize("answer", [None, ""])
def test_a_trusted_or_unknown_repository_keeps_the_wordy_marker(answer):
    q = _stalled(lambda p, t: answer)
    assert q["options"] == []
    assert not startup_watch.offers_trust(TASK)


def test_a_failing_trust_lookup_keeps_the_wordy_marker():
    def boom(p, t):
        raise OSError("git")
    assert _stalled(boom)["options"] == []


def test_the_trust_lookup_runs_once_and_the_marker_never_changes():
    calls = []
    def root(p, t):
        calls.append(t)
        return ROOT
    first = _stalled(root)
    again = [{"emdash_task": TASK, "project": "reef"}]
    startup_watch.attach_stall_markers(again, has_transcript=lambda p, t: False,
                                       trust_root=root, now=lambda: CREATED + 5_000)
    assert again[0]["question"] == first
    assert calls == [TASK]


def test_yes_is_pressed_on_the_trust_prompt_by_its_label():
    _stalled(lambda p, t: ROOT)
    e = Emdash(TRUST)
    assert hooks.answer_menu_with(e, TASK, startup_watch.TRUST_YES_NUMBER) == (hooks.ANSWERED, None)
    assert e.sent == [DOWN, "\r"]               # the cursor starts on "No, exit"


def test_yes_follows_the_label_when_the_rows_are_reordered():
    _stalled(lambda p, t: ROOT)
    swapped = TRUST.replace(" ❯ No, exit\n   Yes, I trust this folder and its repository",
                            " ❯ Yes, I trust this folder and its repository\n   No, exit")
    e = Emdash(swapped)
    assert hooks.answer_menu_with(e, TASK, startup_watch.TRUST_YES_NUMBER)[0] == hooks.ANSWERED
    assert e.sent == ["\r"]                     # already on Yes: Enter, not DOWN to No


def test_a_structured_answer_to_the_button_is_the_same_yes():
    _stalled(lambda p, t: ROOT)
    e = Emdash(TRUST)
    outcome, _ = hooks.answer_menu_with(e, TASK, None,
                                        selections=[[startup_watch.TRUST_YES_NUMBER]])
    assert outcome == hooks.ANSWERED and e.sent == [DOWN, "\r"]


@pytest.mark.parametrize("screen", [
    AUTOCOMPACT,
    # The variant whose answer changes a session's permissions, not a folder's trust.
    TRUST.replace("Claude Code'll be able to read",
                  "This folder pre-approves 25 tool permissions. Claude Code'll be able to read"),
])
def test_any_other_dialog_is_refused_and_nothing_is_pressed(screen):
    _stalled(lambda p, t: ROOT)
    e = Emdash(screen)
    outcome, shown = hooks.answer_menu_with(e, TASK, startup_watch.TRUST_YES_NUMBER)
    assert outcome == hooks.NOT_ON_MENU and shown is not None
    assert e.sent is None


def test_a_number_that_is_not_the_button_is_refused():
    _stalled(lambda p, t: ROOT)
    e = Emdash(TRUST)
    assert hooks.answer_menu_with(e, TASK, 1)[0] == hooks.NOT_ON_MENU   # 1 is "No, exit"
    assert e.sent is None


def test_cancel_is_still_escape():
    _stalled(lambda p, t: ROOT)
    e = Emdash(TRUST)
    assert hooks.answer_menu_with(e, TASK, None) == (hooks.ANSWERED, None)
    assert e.sent == ["\x1b"]


def test_a_yes_that_landed_clears_the_marker():
    _stalled(lambda p, t: ROOT)
    hooks.note_answer_outcome(TASK, hooks.ANSWERED)
    assert not startup_watch.offers_trust(TASK)
    assert startup_watch._created == {}


def test_trust_yes_option_needs_the_trust_heading():
    assert startup_watch.trust_yes_option(find_menu(TRUST)).label.startswith("Yes, I trust")
    assert startup_watch.trust_yes_option(find_menu(AUTOCOMPACT)) is None
    assert startup_watch.trust_yes_option(None) is None


# --- the report: emdash names the worktree, git the repository, ~/.claude.json its trust


def _repo_with_worktree(tmp_path):
    main = tmp_path / "repositories" / "reef"
    main.mkdir(parents=True)
    git = lambda *a, cwd=main: subprocess.run(["git", *a], cwd=cwd, check=True,
                                              capture_output=True)
    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x")
    wt = tmp_path / "worktrees" / "reef" / TASK
    git("worktree", "add", "-q", str(wt))
    return str(main.resolve()), str(wt)


@pytest.mark.parametrize("trusted, expect_button", [(False, True), (True, False)])
def test_the_report_offers_the_button_only_for_an_untrusted_repository(
        monkeypatch, tmp_path, trusted, expect_button):
    main, wt = _repo_with_worktree(tmp_path)
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"projects": {
        wt: {"hasTrustDialogAccepted": True},          # what emdash writes
        main: {"hasTrustDialogAccepted": trusted}}}))
    monkeypatch.setattr(claude_trust, "config_path", lambda: config)
    monkeypatch.setattr(emdash, "task_worktree", lambda _db, p, t: wt)

    sessions_mod._tail_readers.clear()
    sessions_mod._last_session_report = 0.0
    monkeypatch.setattr(emdash, "list_open_sessions",
                        lambda _db, _l=100: [{"emdash_task": TASK, "project": "reef"}])
    monkeypatch.setattr(emdash, "list_recently_archived_tasks", lambda _db, _l=100: [])
    monkeypatch.setattr(transcript, "attach_recent_tail", lambda _s, **_k: None)
    monkeypatch.setattr(transcript, "resolve_transcript", lambda *_a, **_k: None)
    monkeypatch.setattr(startup_watch.time, "time", lambda: CREATED + 600)
    startup_watch.note_created("reef", TASK, now=lambda: CREATED)

    c = _Client()
    sessions_mod.maybe_report_sessions(_Cfg(), c, now_fn=lambda: 100.0)
    q = c.sessions_seen[-1][0]["question"]
    assert bool(q["options"]) is expect_button
    if expect_button:
        assert main in q["question"]
