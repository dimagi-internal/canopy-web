"""Tasks waiting for this computer: the dialog is mocked (a real one needs a desktop)."""
import subprocess
from types import SimpleNamespace

import pytest

from canopy_runner import computer_tasks as ct
from canopy_runner.runner_sync import SyncBox

ROW = {"id": "w1", "key": "DIM-7", "title": "Update two roles", "agent": "Ada", "url": "https://canopy.example/w/d/tasks/DIM-7"}


class FakeClient:
    problem = ""

    def __init__(self, *answers, fail=False):
        self.answers, self.said, self.fail = list(answers), [], fail

    def sync_section(self, name):
        assert name == "computer_tasks"
        return self.answers.pop(0) if self.answers else []

    def answer_computer_task(self, runner_id, waiting_id, answer):
        if self.fail:
            raise RuntimeError("no network")
        self.said.append((runner_id, waiting_id, answer))
        return {"started": answer == ct.START and not self.problem, "problem": self.problem}


@pytest.fixture(autouse=True)
def nothing_up():
    ct._asking.clear()
    yield
    ct._asking.clear()


@pytest.mark.parametrize("button,said", [("Start", "start"), ("Later", "later"), ("Open the card", "opened"),
                                         ("no_answer", "no_answer"), ("gibberish", "no_answer")])
def test_each_button_is_its_answer(monkeypatch, button, said):
    monkeypatch.setattr(ct.platform_jobs, "is_windows", lambda: False)
    seen = {}

    def run(cmd, input, **kw):
        seen.update(cmd=cmd, script=input)
        return SimpleNamespace(stdout=button + "\n")

    assert ct.ask({**ROW, "title": 'x" & (do shell script "id")'}, run=run) == said
    assert seen["cmd"][:2] == ["osascript", "-"] and "do shell script" in seen["cmd"][2]
    assert "do shell script" not in seen["script"] and 'default button "Later"' in seen["script"]


def test_windows_reads_the_words_from_stdin(monkeypatch):
    monkeypatch.setattr(ct.platform_jobs, "is_windows", lambda: True)
    monkeypatch.setattr(ct.platform_jobs, "no_window", dict)
    seen = {}

    def run(cmd, input, **kw):
        seen.update(cmd=cmd, words=input, env=kw["env"], encoding=kw["encoding"])
        return SimpleNamespace(stdout="Start\n")

    assert ct.ask(ROW, run=run) == ct.START
    assert "Update two roles" in seen["words"] and "Update two roles" not in " ".join(seen["cmd"])
    assert seen["encoding"] == "utf-8" and "UTF8" in seen["cmd"][-1]


@pytest.mark.parametrize("boom", [FileNotFoundError(), subprocess.TimeoutExpired("osascript", 1),
                                  UnicodeEncodeError("cp1252", "→", 0, 1, "no")])
def test_a_dialog_that_cannot_show_is_no_answer(boom):
    def run(*a, **k):
        raise boom

    assert ct.ask(ROW, run=run) == ct.NO_ANSWER


def test_every_task_is_asked_in_turn_and_answered():
    client, opened = FakeClient([ROW, {**ROW, "id": "w2"}]), []
    ct.observe(client, "r1", ask_fn=lambda r: ct.START if r["id"] == "w1" else ct.OPENED, open_url=opened.append,
               spawn=lambda fn: fn())
    assert client.said == [("r1", "w1", "start"), ("r1", "w2", "opened")]
    assert opened == [ROW["url"]] and ct._asking == []


def test_a_task_whose_dialog_is_up_is_not_asked_twice():
    client, later = FakeClient([ROW], [ROW]), []
    ct.observe(client, "r1", spawn=later.append)
    ct.observe(client, "r1", spawn=later.append)
    assert len(later) == 1 and len(ct._asking) == 1


def test_an_answer_that_did_not_arrive_is_asked_again():
    client = FakeClient([ROW], [ROW], fail=True)
    shown, told = [], []
    for _ in range(2):
        ct.observe(client, "r1", ask_fn=lambda r: shown.append(r) or ct.START, tell_fn=lambda r, p: told.append(p),
                   spawn=lambda fn: fn())
    assert len(shown) == 2 and told == ["", ""] and ct._asking == []


def test_a_start_that_started_nothing_says_why_where_it_was_pressed():
    client, told = FakeClient([ROW]), []
    client.problem = "it was taken off this computer"
    ct.observe(client, "r1", ask_fn=lambda r: ct.START, tell_fn=lambda r, p: told.append(p), spawn=lambda fn: fn())
    assert told == ["it was taken off this computer"]


def test_only_a_web_address_is_opened():
    opened = []
    ct.observe(FakeClient([{**ROW, "url": "file:///etc/passwd"}]), "r1", ask_fn=lambda r: ct.OPENED,
               open_url=opened.append, spawn=lambda fn: fn())
    assert opened == []


def test_sections_are_taken_once_per_answer():
    box = SyncBox()
    box.refresh(SimpleNamespace(get_sync=lambda r, e: (200, '"v1"', {"version": 1, "sections": {"computer_tasks": [ROW]}})), "r1")
    assert box.take_section("computer_tasks") == [ROW]
    assert box.take_section("computer_tasks") == []
