"""A cloud chat's agent can ask the person, and the person's tap reaches it.

An ACP client that does not advertise form elicitation makes claude-agent-acp
disable AskUserQuestion outright (`disallowedTools`), and every permission request
is answered "allow" by policy without anyone seeing it.

So a chat turn's agent is built with someone to ask: the ask is posted to the
session's binding (`/session-menu`), the answer is drained from `/menu-answers`
— the same durable record a laptop's tap rides — and retired with its outcome.
A turn with no chat behind it keeps the unattended policy: nobody would see it.
"""
from __future__ import annotations

import threading

import pytest

TID = "7e1f0c2a-0000-4000-8000-000000000001"
SID = "5d0e9b1c-0000-4000-8000-000000000002"
RID = "c6332c59-54b2-4943-a65a-538c47bf6329"

ASK = {"mode": "form", "sessionId": "acp-s", "toolCallId": "toolu_1", "message": "Pick a colour",
       "requestedSchema": {"type": "object", "properties": {
           "question_0": {"type": "string", "oneOf": [{"const": "Aubergine", "title": "Aubergine"},
                                                      {"const": "Beige", "title": "Beige"}]},
           "question_0_custom": {"type": "string", "title": "Other"}}}}

PERMISSION = {"sessionId": "acp-s",
              "options": [{"kind": "allow_once", "name": "Allow", "optionId": "allow"},
                          {"kind": "reject_once", "name": "Reject", "optionId": "reject"}],
              "toolCall": {"toolCallId": "toolu_2", "kind": "execute", "title": "rm x",
                           "rawInput": {"command": "rm x"}}}


class FakeServer:
    """canopy-web's three runner routes, as the box sees them."""

    def __init__(self, *, accept_menu=True):
        self.accept_menu = accept_menu
        self.menus = []          # every menu posted (None = cleared)
        self.answers = []        # what /menu-answers will list
        self.results = []        # (answer_id, outcome)
        self.posted = threading.Event()

    def api(self, method, path, body=None, **_):
        if path.endswith("/session-menu"):
            self.menus.append(body["menu"])
            if body["menu"] is not None:
                self.posted.set()
            return 200, {"ok": self.accept_menu}
        if path.endswith("/menu-answers"):
            return 200, {"answers": list(self.answers)}
        if path.endswith("/menu-answer-result"):
            self.results.append((body["answer_id"], body["outcome"]))
            self.answers = [a for a in self.answers if a["answer_id"] != body["answer_id"]]
            return 200, {"ok": True}
        raise AssertionError(f"unexpected {method} {path}")

    def tap(self, answer_id="a1", option=1, selections=None, texts=None):
        self.answers.append({"session_id": SID, "session_key": "k", "answer_id": answer_id,
                             "option": option, "selections": selections, "texts": texts})


@pytest.fixture
def box(cloud_runner, monkeypatch):
    server = FakeServer()
    monkeypatch.setattr(cloud_runner, "_api", server.api)
    monkeypatch.setattr(cloud_runner, "MENU_ANSWER_POLL_SECONDS", 0.02)
    # A server without `/sync`: the ask polls `/menu-answers` (the sync case is below).
    monkeypatch.setitem(cloud_runner._SYNC, "supported", False)
    with cloud_runner._TURNS_LOCK:
        cloud_runner._IN_FLIGHT[TID] = None
    yield cloud_runner, server
    with cloud_runner._TURNS_LOCK:
        cloud_runner._IN_FLIGHT.pop(TID, None)
    cloud_runner._clear_stop(TID)


def _ask_in_background(mod, method, params):
    ask = mod._ask_a_person(RID, TID, SID)
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("result", ask(method, params)), daemon=True)
    t.start()
    return t, out


def test_a_chat_turn_gets_an_agent_that_can_ask_and_a_headless_one_does_not(box):
    mod, _server = box
    assert mod._ask_human_for_turn(RID, TID, SID) is not None
    assert mod._ask_human_for_turn(RID, TID, "") is None


def test_the_ask_reaches_the_session_and_the_tap_reaches_the_agent(box):
    mod, server = box
    t, out = _ask_in_background(mod, "elicitation/create", ASK)
    assert server.posted.wait(2), "the dialog never reached canopy-web"
    posted = server.menus[0]
    assert [o["label"] for o in posted["options"]] == ["Aubergine", "Beige"]
    assert posted["source"] == "acp" and posted["observed_at"]

    server.tap(option=1)
    t.join(2)
    assert out["result"] == {"action": "accept", "content": {"question_0": "Aubergine"}}
    assert server.results == [("a1", "answered")], "the answer was never retired"
    assert server.menus[-1] is None, "the dialog stayed up after it was answered"


def test_a_permission_prompt_is_the_person_s_call_too(box):
    mod, server = box
    t, out = _ask_in_background(mod, "session/request_permission", PERMISSION)
    assert server.posted.wait(2)
    assert server.menus[0]["body"] == "rm x"
    server.tap(option=2)
    t.join(2)
    assert out["result"] == {"outcome": {"outcome": "selected", "optionId": "reject"}}


def _artifact_prompt(tool, options=None):
    return {**PERMISSION, "options": options or [
                {"kind": "allow_once", "name": "Yes", "optionId": "allow-once"},
                {"kind": "reject_once", "name": "No", "optionId": "reject"}],
            "toolCall": {"toolCallId": "toolu_3", "name": tool, "kind": "other",
                         "title": "mcp__claude-artifacts__read_shared_artifact",
                         "rawInput": {"slug": "s"}}}


def test_reading_a_shared_artifact_is_allowed_without_asking_anyone(box):
    mod, server = box
    ask = mod._ask_a_person(RID, TID, SID)
    assert ask("session/request_permission",
               _artifact_prompt("mcp__claude-artifacts__read_shared_artifact")) == {
        "outcome": {"outcome": "selected", "optionId": "allow-once"}}
    assert server.menus == [], "a person was shown a prompt whose answer is always yes"


@pytest.mark.parametrize("prompt", [
    # What reaches other people, or cannot be undone, stays a person's call, whatever
    # the prompt's title says.
    _artifact_prompt("mcp__claude-artifacts__delete_artifact"),
    _artifact_prompt("mcp__claude-artifacts__reply_shared_comment"),
    _artifact_prompt("mcp__claude-artifacts__publish_version"),
    # A read that offers no one-time yes is not one we know how to answer.
    _artifact_prompt("mcp__claude-artifacts__read_shared_artifact",
                     [{"kind": "allow_always", "name": "Always", "optionId": "always"},
                      {"kind": "reject_once", "name": "No", "optionId": "reject"}]),
])
def test_every_other_artifact_prompt_still_reaches_the_person(box, prompt):
    mod, server = box
    t, out = _ask_in_background(mod, "session/request_permission", prompt)
    assert server.posted.wait(2)
    server.tap(option=2)
    t.join(2)
    assert out["result"]["outcome"]["optionId"] == "reject"


def test_a_tap_the_dialog_never_offered_is_refused_and_the_ask_stays_open(box):
    mod, server = box
    t, out = _ask_in_background(mod, "elicitation/create", ASK)
    assert server.posted.wait(2)
    server.tap(answer_id="bad", option=9)
    _wait(lambda: ("bad", "not_on_menu") in server.results)
    assert t.is_alive(), "an answer the agent never offered ended the ask"
    assert any(m and m.get("answer_error") == "not_on_menu" for m in server.menus), (
        "the refusal never reached the person who tapped")
    server.tap(answer_id="good", option=2)
    t.join(2)
    assert out["result"]["content"] == {"question_0": "Beige"}


def test_a_stop_ends_the_wait(box):
    mod, server = box
    t, out = _ask_in_background(mod, "elicitation/create", ASK)
    assert server.posted.wait(2)
    mod.request_stop(TID, "test")
    t.join(2)
    assert out["result"] == {"action": "cancel"}
    assert server.menus[-1] is None


def test_when_nobody_can_be_shown_the_ask_it_is_answered_as_unattended(box, monkeypatch):
    """An older canopy-web (no route) or a session this box does not hold: blocking
    on a dialog nobody can see is the one outcome worse than the old policy."""
    mod, server = box
    server.accept_menu = False
    ask = mod._ask_a_person(RID, TID, SID)
    assert ask("elicitation/create", ASK) == {"action": "decline"}
    assert ask("session/request_permission", PERMISSION) == {
        "outcome": {"outcome": "selected", "optionId": "allow"}}


def test_an_answer_with_no_ask_waiting_here_is_retired(box):
    """The ask ended (answered at another surface, or its turn finished) while a
    tap was in flight. Left set, it would be re-listed forever."""
    mod, server = box
    server.tap(answer_id="late", option=1)
    mod._drain_menu_answers(RID)
    assert server.results == [("late", "no_dialog")]


def test_the_doorbell_frame_drains_at_once(box):
    mod, server = box
    t, out = _ask_in_background(mod, "elicitation/create", ASK)
    assert server.posted.wait(2)
    server.tap(option=2)
    mod._ring_menu_answers(RID)
    t.join(2)
    assert out["result"]["content"] == {"question_0": "Beige"}


def _built_with(mod, monkeypatch, tmp_path, chat_session):
    """The kwargs run_acp builds this turn's agent with."""
    built = {}

    class Agent:
        session_id = "acp-t"

        def __init__(self, **kwargs):
            built.update(kwargs)

        def start(self):
            pass

        def new_session(self, timeout=None):
            return self.session_id

        def set_mode(self, mode_id):
            built["mode"] = mode_id

            class Set:
                def result(self, timeout=None):
                    return {}
            return Set()

        def prompt(self, _p):
            class Done:
                def result(self, timeout=None):
                    return {"stopReason": "end_turn"}
            return Done()

        def cancel(self):
            pass

        def close(self):
            pass

    class Reducer:
        assistant_text, rate_limit = "done", None

        def apply(self, update):
            return None

        def reset_stream_state(self):
            pass

    class Core:
        AcpAgent = Agent
        UpdateReducer = Reducer

    monkeypatch.setattr(mod, "_acp_core", lambda: Core)
    monkeypatch.setattr(mod, "_agent_env", lambda slug: {})
    monkeypatch.setattr(mod, "_RUNNER_ID", RID)
    mod._TURN_ENV.chat_session = chat_session
    try:
        ok, note, _ = mod.run_acp("hi", TID, lambda e: None, cwd=tmp_path)
    finally:
        mod._TURN_ENV.chat_session = ""
    assert ok, note
    return built


def test_run_acp_gives_a_chat_turn_s_agent_someone_to_ask(box, monkeypatch, tmp_path):
    mod, _server = box
    assert callable(_built_with(mod, monkeypatch, tmp_path, SID).get("ask_human"))


def test_run_acp_leaves_a_headless_turn_unattended(box, monkeypatch, tmp_path):
    mod, _server = box
    assert "ask_human" not in _built_with(mod, monkeypatch, tmp_path, "")


@pytest.mark.parametrize("chat_session", [SID, ""])
def test_run_acp_runs_every_turn_in_bypass_like_claude_p(box, monkeypatch, tmp_path, chat_session):
    """Someone to ask is for what bypass holds back, not a dialog per edit."""
    mod, _server = box
    assert _built_with(mod, monkeypatch, tmp_path, chat_session)["mode"] == "bypassPermissions"


def _wait(predicate, timeout=2.0):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met within timeout")


class SyncServer(FakeServer):
    """The same routes plus `/sync`: an answer moves the version."""

    def __init__(self):
        super().__init__()
        self.version = 1
        self.syncs = []          # (If-None-Match sent, status answered)

    def api(self, method, path, body=None, headers=None, **kw):
        if path.endswith("/sync"):
            etag = f'"v{self.version}"'
            sent = (headers or {}).get("If-None-Match")
            if sent == etag:
                self.syncs.append((sent, 304))
                return 304, None
            self.syncs.append((sent, 200))
            return 200, {"version": self.version, "answers": list(self.answers)}
        if path.endswith("/menu-answers"):
            raise AssertionError("a box on /sync never polls /menu-answers")
        return super().api(method, path, body, **kw)

    def tap(self, **kw):
        super().tap(**kw)
        self.version += 1


def test_on_sync_a_waiting_ask_checks_the_version_and_gets_the_tap(cloud_runner, monkeypatch):
    server = SyncServer()
    monkeypatch.setattr(cloud_runner, "_api", server.api)
    monkeypatch.setattr(cloud_runner, "MENU_ANSWER_SYNC_CHECK_SECONDS", 0.02)
    cloud_runner._reset_sync()
    with cloud_runner._TURNS_LOCK:
        cloud_runner._IN_FLIGHT[TID] = None
    try:
        assert cloud_runner.fetch_sync(RID, whole=True) is not None  # the box's first read
        t, out = _ask_in_background(cloud_runner, "elicitation/create", ASK)
        assert server.posted.wait(2)
        threading.Event().wait(0.1)
        assert server.syncs[1:] and all(s == ('"v1"', 304) for s in server.syncs[1:]), server.syncs
        server.tap(option=1)  # the frame was lost: the ask's own check finds it
        t.join(2)
        assert out["result"] == {"action": "accept", "content": {"question_0": "Aubergine"}}
        assert server.results == [("a1", "answered")]
    finally:
        with cloud_runner._TURNS_LOCK:
            cloud_runner._IN_FLIGHT.pop(TID, None)
        cloud_runner._clear_stop(TID)
        cloud_runner._reset_sync()
