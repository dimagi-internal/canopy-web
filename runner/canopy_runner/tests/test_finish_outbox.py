"""A turn's finish reaches canopy-web: named for its claim, kept through an outage and a restart."""
from __future__ import annotations

import json

import pytest
from canopy_runner import client as client_mod
from canopy_runner import finish_outbox, main
from canopy_runner.client import Client, ClientError
from canopy_runner.finish_outbox import FinishOutbox

FIRST, SECOND = "2030-01-01T10:00:00Z", "2030-01-01T11:00:00Z"
LATER = 9e12


class Server:
    """Answers each call with the next of `answers` (the last repeats): a ClientError is raised."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, method, path, body=None, **_k):
        self.calls.append((path, body))
        got = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(got, Exception):
            raise got
        return 200, got


def down():
    return ClientError("reset", transient=True)


def refused(status):
    return ClientError("no", status=status)


@pytest.fixture
def box(tmp_path, monkeypatch):
    def make(*answers):
        c = Client("https://x", "t")
        c.finish_box = FinishOutbox(tmp_path / "pending-finishes.json")
        server = Server(*answers)
        monkeypatch.setattr(c, "_call", server)
        return c, server
    return make


def _retry(c, now=LATER):
    c.finish_box.retry(lambda t, body: c._call("POST", f"/turns/{t}/finish", body), now=now)


def test_a_finish_names_the_claim_it_ends_as_claimed_then(box):
    c, server = box({"id": "t1", "claimed_at": FIRST}, down(), {"id": "t1", "claimed_at": SECOND}, {})
    c.claim("r")
    c.finish("t1", note="done")
    c.claim("r")
    _retry(c)
    c.fail_turn("t1", "no")
    c.finish("t2")
    sent = [body for path, body in server.calls if path.endswith("/finish")]
    assert [b.get("claimed_at") for b in sent] == [FIRST, FIRST, SECOND, None]


def test_a_finish_that_could_not_land_is_sent_by_the_next_process(box):
    c, _ = box(down())
    c.finish("t1", note="done", emdash_task_id="task")       # does not raise: it is kept
    assert c.unfinished_ids() == ["t1"] and main._leased_turn_ids(c) == ["t1"]
    again, server = box({})
    _retry(again, now=0)
    assert server.calls == [], "not before its time"
    _retry(again)
    assert server.calls == [("/turns/t1/finish", {"status": "done", "result_note": "done", "session_key": "task"})]
    assert again.unfinished_ids() == [] and not again.finish_box.path.exists()


@pytest.mark.parametrize("status, kept", [(401, True), (429, True), (404, False), (409, False), (422, False)])
def test_only_a_refusal_that_can_pass_is_kept(box, status, kept):
    c, _ = box(refused(status))
    if kept:
        c.finish("t1")
    else:
        with pytest.raises(ClientError):
            c.finish("t1")
    assert c.unfinished_ids() == (["t1"] if kept else [])


def test_a_finish_that_cannot_be_written_down_raises(box, monkeypatch):
    c, _ = box(down())
    monkeypatch.setattr(finish_outbox.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(ClientError):
        c.finish("t1")


def test_a_kept_finish_that_canopy_refuses_is_dropped(box):
    c, _ = box(down(), refused(409))
    c.finish("t1")
    _retry(c)
    assert c.unfinished_ids() == []


def test_waits_grow_and_end(box):
    c, server = box(down())
    c.finish("t1")
    first = json.loads(c.finish_box.path.read_text())["t1"]["first_at"]
    now, waits = first, []
    while c.unfinished_ids():
        rec = json.loads(c.finish_box.path.read_text())["t1"]
        waits.append(rec["next_at"] - now)
        now = rec["next_at"]
        _retry(c, now=now)
    assert waits[0] == pytest.approx(15, abs=1) and max(waits) == 300
    assert finish_outbox.GIVE_UP_SECONDS <= now - first <= finish_outbox.GIVE_UP_SECONDS + 300


def test_one_pass_stops_at_the_first_that_fails(box):
    c, server = box(down())
    for t in ("t1", "t2", "t3"):
        c.finish(t)
    server.calls.clear()
    _retry(c)
    assert len(server.calls) == 1


def test_the_oldest_go_when_too_many_wait(box, monkeypatch):
    monkeypatch.setattr(finish_outbox, "KEPT", 2)
    clock = iter(range(100, 200))
    monkeypatch.setattr(finish_outbox.time, "time", lambda: next(clock))
    c, _ = box(down())
    for t in ("t1", "t2", "t3"):
        c.finish(t)
    assert c.unfinished_ids() == ["t2", "t3"]


def test_a_later_finish_kept_during_a_send_survives_its_answer(box):
    c, _ = box(down())
    c.finish("t1", note="first")

    def answer(turn_id, body):
        c.finish("t1", note="second")

    c.finish_box.retry(answer, now=LATER)
    assert json.loads(c.finish_box.path.read_text())["t1"]["body"]["result_note"] == "second"


def test_a_damaged_file_is_an_empty_one(box):
    c, _ = box({})
    c.finish_box.path.write_text('{"t1": 3, ')
    assert c.unfinished_ids() == []
    c.finish_box.path.write_text('{"t1": 3}')
    assert c.unfinished_ids() == []


def test_a_box_remembers_only_its_latest_claims(box, monkeypatch):
    monkeypatch.setattr(client_mod, "CLAIMS_KEPT", 2)
    c, server = box({"id": "a", "claimed_at": "1"}, {"id": "b", "claimed_at": "2"}, {"id": "c", "claimed_at": "3"})
    for _ in range(3):
        c.claim("r")
    assert list(c._claims) == ["b", "c"]
