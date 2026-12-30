"""A host site's plain model call on this box (`cloud_runner._serve_site_call`): which login it
runs on, what canopy-web is sent, and that it never costs the box a turn."""
from __future__ import annotations

import pathlib
import sys
import threading
import time

import pytest

CALL = "11111111-2222-3333-4444-555555555555"
HI = {"type": "message_start"}


@pytest.fixture()
def box(cloud_runner, monkeypatch):
    """The box with two subscription logins around an API key; `answers` is what each login says."""
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "canopy_acp"))
    from canopy_acp import model_call

    cr = cloud_runner
    monkeypatch.setattr(cr, "_CLAUDE_CREDS", [("box-login", "", ""), ("api-key:k", "ANTHROPIC_API_KEY", "sk"),
                                              ("token:t", "CLAUDE_CODE_OAUTH_TOKEN", "tok")])
    monkeypatch.setattr(cr, "_CLAUDE_CRED_I", 0)
    monkeypatch.setattr(cr, "_PROBES", {})
    monkeypatch.setattr(cr, "_set_check", lambda *a, **k: None)
    cr.seen, cr.posts, cr.answers, cr.take = [], [], {}, (200, {"body": {"model": "m"}, "betas": "b"})

    def api(method, path, body=None, **kw):
        cr.posts.append((path.rsplit("/", 1)[1], body))
        return cr.take if path.endswith("/take") else (200, {"listening": True})

    def run(binary, env, body, emit, *, betas=""):
        label = "key" if env.get("ANTHROPIC_API_KEY") else "token:t" if env.get("CLAUDE_CODE_OAUTH_TOKEN") \
            else "box-login"
        cr.seen.append(label)
        error = cr.answers.get(label)
        if error is None:
            emit(HI)
        return error

    monkeypatch.setattr(cr, "_api", api)
    monkeypatch.setattr(model_call, "run", run)
    return cr


def _error(status, message):
    return {"status": status, "type": "x", "message": message, "evt": {"private": 1}}


def _parts(box):
    return [b for what, b in box.posts if what == "parts"]


def test_it_runs_on_the_login_turns_use(box):
    assert box._serve_site_call("r1", CALL) is True
    assert box.seen == ["box-login"]
    parts = _parts(box)
    assert [p["seq"] for p in parts] == list(range(len(parts)))
    assert sum((p["events"] for p in parts), []) == [HI] and parts[-1]["done"] and parts[-1]["error"] is None


def test_a_capped_login_hands_over_to_the_next_and_never_to_an_api_key(box):
    cap = _error(429, "You've hit your weekly limit · resets 3am")
    box.answers = {"box-login": cap}
    box._serve_site_call("r1", CALL)
    assert box.seen == ["box-login", "token:t"] and _parts(box)[-1]["error"] is None
    assert box._PROBES["box-login"]["status"] == "capped"

    box.answers["token:t"], box.seen, box.posts = cap, [], []
    box._PROBES.clear()
    box._serve_site_call("r1", CALL)
    assert box.seen == ["box-login", "token:t"]
    error = _parts(box)[-1]["error"]
    assert (error["status"], error["type"]) == (429, "rate_limit_error") and "weekly" not in error["message"]

    # Both are known to be capped now, so the box leaves the next call to another.
    box.seen, box.posts = [], []
    assert box._serve_site_call("r1", CALL) is False and box.posts == []


def test_the_requests_own_error_is_the_sites_and_says_nothing_of_the_login(box):
    # Anthropic quotes the request in a 400, so a site could otherwise mark a login capped.
    said = "messages.0: You've hit your weekly limit"
    box.answers = {"box-login": _error(400, said)}
    box._serve_site_call("r1", CALL)
    assert box.seen == ["box-login"] and box._PROBES == {}
    assert _parts(box)[-1]["error"] == {"status": 400, "type": "x", "message": said}


def test_a_call_another_runner_took_costs_nothing(box):
    box.take = (404, None)
    assert box._serve_site_call("r1", CALL) is False and box.seen == []


def test_a_full_box_and_a_sensitive_one_leave_it(box, monkeypatch):
    served = []
    monkeypatch.setattr(box, "_serve_site_call", lambda r, c: served.append(c) or time.sleep(0.3))
    for _ in range(box.SITE_CALLS_MAX + 2):
        box._site_call_in_background("r1", CALL)
    time.sleep(0.1)
    assert len(served) == box.SITE_CALLS_MAX
    time.sleep(0.5)
    box._site_call_in_background("r1", CALL)
    time.sleep(0.1)
    assert len(served) == box.SITE_CALLS_MAX + 1  # the room came back
    time.sleep(0.4)
    monkeypatch.setattr(box, "SENSITIVE_DATA_MODE", True)
    box._site_call_in_background("r1", CALL)
    assert len(served) == box.SITE_CALLS_MAX + 1


def test_a_report_stops_when_canopy_says_nobody_listens(box):
    from canopy_acp import model_call

    posts = []
    report = model_call.Report(lambda b: posts.append(b) or (200, {"listening": False}))
    deadline = time.time() + 5
    while report.listening and time.time() < deadline:
        time.sleep(0.01)
    assert report.emit(HI) is False
    report.finish(None)
    assert len(posts) == 1


@pytest.mark.parametrize("handoff", [True, False])
def test_a_daemon_that_leaves_lets_a_call_finish(box, monkeypatch, handoff):
    from canopy_acp import model_call

    def slow(binary, env, body, emit, *, betas=""):
        time.sleep(0.3)
        emit(HI)

    monkeypatch.setattr(model_call, "run", slow)
    monkeypatch.setattr(box, "_HANDOFF", handoff)
    box._site_call_in_background("r1", CALL)
    box._finish_stop()
    parts = _parts(box)
    assert parts[-1]["done"] and parts[-1]["error"] is None
    assert sum((p["events"] for p in parts), []) == [HI]
    box._site_call_in_background("r1", CALL)  # and it takes no other
    assert [what for what, _ in box.posts].count("take") == 1


def test_a_call_too_long_for_a_leaving_daemon_is_told_to_ask_again(box, monkeypatch):
    from canopy_acp import model_call

    go = threading.Event()
    monkeypatch.setattr(model_call, "run", lambda *a, **k: go.wait(10) and None)
    monkeypatch.setattr(box, "_HANDOFF", True)
    monkeypatch.setattr(box, "HANDOFF_FINISH_WAIT_SECONDS", 0.3)
    box._site_call_in_background("r1", CALL)
    box._finish_stop()
    ends = [p for p in _parts(box) if p["done"]]
    assert [p["error"] for p in ends] == [model_call.RESTARTING]
    go.set()  # the call ending later says nothing more
    time.sleep(0.3)
    assert [p for p in _parts(box) if p["done"]] == ends


def test_a_clone_older_than_the_runner_leaves_the_call_to_another(box, monkeypatch):
    from canopy_acp import model_call

    monkeypatch.delattr(model_call, "Report")
    assert box._serve_site_call("r1", CALL) is False and box.posts == []
