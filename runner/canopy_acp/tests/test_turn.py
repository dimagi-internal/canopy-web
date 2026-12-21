"""The shared turn loop (canopy_acp.turn.drive_turn), against a scripted agent.

Both runners drive their turns through this, so each rule here is held once for
the cloud runner and the laptop's `claude-cli` runtime alike. The cloud runner's
suite still runs its own turns through it end to end (runner/ec2/tests).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from canopy_acp import TurnError, UpdateReducer, drive_turn


def chunk(text):
    return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}


def tool(call_id, status, **kw):
    kind = "tool_call" if status == "pending" else "tool_call_update"
    return {"sessionUpdate": kind, "toolCallId": call_id, "status": status, **kw}


class Agent:
    """Plays `updates` from inside `prompt`; records the calls the driver makes."""

    def __init__(self, cwd, env, on_update, *, updates=(), replay=(), stop="end_turn",
                 load_fails=False, result_raises=None, mode_refused=False, log=None):
        self.on_update, self.updates, self.replay = on_update, list(updates), list(replay)
        self.stop, self.load_fails, self.result_raises = stop, load_fails, result_raises
        self.mode_refused = mode_refused
        self.log = log if log is not None else []
        self.session_id = ""

    def start(self):
        self.log.append("start")

    def new_session(self, timeout=None):
        self.session_id = "new-sid"
        self.log.append("new_session")
        return self.session_id

    def load_session(self, sid, timeout=None):
        self.log.append(f"load:{sid}")
        for u in self.replay:
            self.on_update(sid, u)
        if self.load_fails:
            raise RuntimeError("no such session")
        self.session_id = sid

    def set_mode(self, mode_id):
        self.log.append(f"mode:{mode_id}")
        agent = self

        class Pending:
            def result(self, timeout=None):
                if agent.mode_refused:
                    raise RuntimeError("Invalid mode")
                return {}

        return Pending()

    def prompt(self, _text):
        self.log.append("prompt")
        for u in self.updates:
            self.on_update(self.session_id, u)
        agent = self

        class Pending:
            def result(self, timeout=None):
                if agent.result_raises:
                    raise agent.result_raises
                return {"stopReason": agent.stop}

        return Pending()

    def cancel(self):
        self.log.append("cancel")

    def exit_report(self):
        return "adapter exit code 1"

    def close(self):
        self.log.append("close")


def run(**agent_kw):
    events, log = [], []
    hooks = {k: agent_kw.pop(k) for k in ("resume", "on_session", "cancelled", "on_end", "mode")
             if k in agent_kw}

    def make_agent(cwd, env, on_update):
        return Agent(cwd, env, on_update, log=log, **agent_kw)

    res = drive_turn("go", make_agent=make_agent, reducer=UpdateReducer(), emit=events.extend,
                     cwd="/tmp", release_wait=0, **hooks)
    return res, events, log


def test_a_reply_is_emitted_whole_around_a_tool_call():
    res, events, _ = run(updates=[
        chunk("Check"), chunk("ing."),
        tool("c1", "pending", title="Terminal", rawInput={}),
        tool("c1", "in_progress", rawInput={"command": "ls"}),
        tool("c1", "completed", rawOutput="a.txt"),
        chunk("Do"), chunk("ne.")])
    assert res.ok and res.session_id == "new-sid"
    assert [(e["kind"], e["payload"].get("text")) for e in events] == [
        ("assistant", "Checking."), ("tool_start", None), ("tool_end", None), ("assistant", "Done.")]
    # The start waited for the arguments: never an empty Bash row.
    assert events[1]["payload"]["input"] == {"command": "ls"}


def test_a_resume_does_not_re_emit_the_replayed_history():
    res, events, log = run(resume="old-sid", replay=[chunk("earlier reply")],
                           updates=[chunk("new reply")])
    assert res.session_id == "old-sid" and "new_session" not in log
    assert [e["payload"]["text"] for e in events] == ["new reply"]
    assert res.text == "new reply"


def test_a_resume_that_cannot_load_starts_fresh_and_says_so():
    named = []
    res, _, log = run(resume="gone-sid", load_fails=True, on_session=named.append)
    assert res.ok and res.session_id == "new-sid" and named == ["new-sid"]
    assert log.index("load:gone-sid") < log.index("new_session") < log.index("prompt")


def test_the_mode_is_set_on_the_session_before_the_prompt():
    _, _, log = run(mode="bypassPermissions")
    assert log.index("new_session") < log.index("mode:bypassPermissions") < log.index("prompt")
    _, _, log = run(mode="bypassPermissions", resume="old-sid")
    assert log.index("load:old-sid") < log.index("mode:bypassPermissions") < log.index("prompt")


def test_a_refused_mode_still_runs_the_turn():
    res, _, log = run(mode="bypassPermissions", mode_refused=True)
    assert res.ok and "prompt" in log


def test_no_mode_leaves_the_session_as_the_adapter_starts_it():
    _, _, log = run()
    assert not any(e.startswith("mode:") for e in log)


def test_the_session_is_named_before_the_prompt_and_unregistered_before_close():
    order = []
    run(on_session=lambda sid: order.append("session"), on_end=lambda a: order.append("end"))
    assert order == ["session", "end"]


def test_a_cancel_is_sent_once_and_reported():
    res, _, log = run(cancelled=lambda: True, stop="cancelled")
    assert res.cancelled and not res.ok
    assert log.count("cancel") == 1


def test_a_turn_failed_on_its_stop_reason_names_it_after_the_reply():
    # Investigation 12: a failed turn's note was only the agent's last words.
    res, _, _ = run(updates=[chunk("I'll run it in the background.")], stop="refusal")
    assert not res.ok
    assert res.text == ("I'll run it in the background.\n\n"
                        "turn ended: refusal (adapter version unknown)")


class Versioned(Agent):
    def start(self):
        super().start()
        return {"agentInfo": {"name": "claude-agent-acp", "version": "0.93.0"}}

    def stderr_tail(self):
        return "Session new-sid, stopReason=cancelled"


def test_a_cancel_canopy_never_sent_is_named_the_adapters_with_its_version():
    # "turn ended: cancelled" with no stop requested must say who cancelled, and
    # which adapter build the box ran.
    logged = []
    res = drive_turn("go", make_agent=lambda cwd, env, on_update: Versioned(
                         cwd, env, on_update, updates=[chunk("Running it in the background.")],
                         stop="cancelled"),
                     reducer=UpdateReducer(), emit=lambda e: None, cwd="/tmp",
                     release_wait=0, log=logged.append)
    assert not res.ok and res.cancelled
    assert res.text.endswith("turn ended: cancelled (the adapter's own: canopy sent no cancel; "
                             "claude-agent-acp 0.93.0)")
    # The adapter's stderr goes to the runner's log, never the note.
    assert "stopReason=cancelled" not in res.text
    assert any("stopReason=cancelled" in line for line in logged)


def test_a_cancel_canopy_sent_says_so_even_with_no_reply():
    res, _, _ = run(cancelled=lambda: True, stop="cancelled")
    assert res.text == "turn ended: cancelled (canopy sent the cancel; adapter version unknown)"


def test_a_clean_turn_text_is_the_reply_alone():
    res, _, _ = run(updates=[chunk("Done.")])
    assert res.ok and res.text == "Done."


def test_a_rejected_rate_limit_fails_a_clean_end_turn():
    reducer = UpdateReducer()
    reducer.rate_limit = {"status": "rejected", "rateLimitType": "five_hour"}
    res = drive_turn("go", make_agent=lambda cwd, env, on_update: Agent(cwd, env, on_update),
                     reducer=reducer, emit=lambda e: None, cwd="/tmp", release_wait=0)
    assert not res.ok and res.rate_limit["rateLimitType"] == "five_hour"


def test_a_dropped_connection_names_how_the_adapter_went():
    with pytest.raises(TurnError) as err:
        run(result_raises=RuntimeError("ACP connection closed"))
    assert err.value.detail == "ACP connection closed (adapter exit code 1)"
    assert err.value.session_id == "new-sid"


class AliveAgent(Agent):
    """The adapter stays up and answers the request with an error: its Claude child died."""

    def exit_report(self):
        return ""

    def stderr_tail(self, lines=5):
        return "Claude Code process exited with code 3221225477"


def test_an_error_from_a_live_adapter_says_the_prompt_was_sent_and_logs_its_stderr():
    # "Internal error: The Claude Agent process exited unexpectedly." with no
    # exit report (the adapter was alive): the note must say whether the prompt
    # had reached the session, and what the Claude process said as it died.
    lines = []
    err_agent = {}

    def make_agent(cwd, env, on_update):
        err_agent["a"] = AliveAgent(cwd, env, on_update, result_raises=RuntimeError(
            "Internal error: The Claude Agent process exited unexpectedly."))
        return err_agent["a"]

    with pytest.raises(TurnError) as err:
        drive_turn("go", make_agent=make_agent, reducer=UpdateReducer(),
                   emit=lambda e: None, cwd="/tmp", release_wait=0, log=lines.append)
    assert err.value.detail == ("Internal error: The Claude Agent process exited unexpectedly. "
                                "(adapter still running; failed after the prompt was sent)")
    assert any("3221225477" in line for line in lines)
    assert "3221225477" not in err.value.detail  # stderr is never vetted for a note


def test_an_error_opening_the_session_says_the_prompt_was_never_sent():
    class NoSession(AliveAgent):
        def new_session(self, timeout=None):
            raise RuntimeError("Internal error: The Claude Agent process exited unexpectedly.")

    log = []
    with pytest.raises(TurnError) as err:
        drive_turn("go", make_agent=lambda cwd, env, on_update: NoSession(cwd, env, on_update, log=log),
                   reducer=UpdateReducer(), emit=lambda e: None, cwd="/tmp", release_wait=0)
    assert err.value.detail.endswith("(adapter still running; failed opening the session, "
                                     "before the prompt was sent)")
    assert "prompt" not in log


def test_a_silent_turn_is_cut_off_by_idle_time():
    now = {"t": 0.0}

    class Slow(Agent):
        def prompt(self, _text):
            class Pending:
                def result(self, timeout=None):
                    now["t"] += timeout
                    raise TimeoutError
            return Pending()

    log = []
    with pytest.raises(TurnError, match="silent"):
        drive_turn("go", make_agent=lambda cwd, env, on_update: Slow(cwd, env, on_update, log=log),
                   reducer=UpdateReducer(), emit=lambda e: None, cwd="/tmp", release_wait=0,
                   clock=lambda: now["t"], flush_seconds=10, idle_timeout=60)
    assert "cancel" in log and log[-1] == "close"


def test_the_turn_waits_for_the_sessions_last_process():
    left = {"n": 2}

    def processes(sid):
        left["n"] -= 1
        return [123] if left["n"] >= 0 else []

    drive_turn("go", make_agent=lambda cwd, env, on_update: Agent(cwd, env, on_update),
               reducer=UpdateReducer(), emit=lambda e: None, cwd="/tmp",
               release_wait=5, processes=processes)
    assert left["n"] < 0  # asked until none named the session


def test_on_windows_the_session_is_found_by_command_line_not_pgrep(monkeypatch):
    from canopy_acp import turn

    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return SimpleNamespace(stdout="4242\r\n")

    monkeypatch.setattr(turn.sys, "platform", "win32")
    monkeypatch.setattr(turn.subprocess, "run", run)
    assert turn.session_processes("sid-w") == [4242]
    assert seen[0][0] == "powershell" and "pgrep" not in seen[0]
    # The query's own command line names the session; it must not find itself.
    assert "$_.ProcessId -ne $PID" in seen[0][-1] and "*sid-w*" in seen[0][-1]


def test_on_text_hears_each_reply_whole_as_it_is_written():
    heard = []
    events, log = [], []

    def make_agent(cwd, env, on_update):
        return Agent(cwd, env, on_update, log=log, updates=[
            chunk("Check"), chunk("ing."),
            tool("c1", "pending", title="Terminal", rawInput={}),
            tool("c1", "completed", rawInput={"command": "ls"}, rawOutput="a.txt"),
            chunk("Do"), chunk("ne.")])

    res = drive_turn("go", make_agent=make_agent, reducer=UpdateReducer(), emit=events.extend,
                     cwd="/tmp", release_wait=0, on_text=lambda i, t: heard.append((i, t)))
    assert res.ok
    # Whole so far, never a fragment; the reply after the tool call is the next one.
    assert heard == [(0, "Check"), (0, "Checking."), (1, "Do"), (1, "Done.")]
    # The ledger still gets each reply once, whole.
    assert [e["payload"]["text"] for e in events if e["kind"] == "assistant"] == ["Checking.", "Done."]


def test_on_text_never_hears_a_replayed_history():
    heard = []

    def make_agent(cwd, env, on_update):
        return Agent(cwd, env, on_update, replay=[chunk("earlier reply")], updates=[chunk("new")])

    drive_turn("go", make_agent=make_agent, reducer=UpdateReducer(), emit=lambda _e: None,
               cwd="/tmp", release_wait=0, resume="old-sid", on_text=lambda i, t: heard.append(t))
    assert heard == ["new"]


def test_a_failing_on_text_never_costs_the_turn():
    def boom(_i, _t):
        raise RuntimeError("network down")

    def make_agent(cwd, env, on_update):
        return Agent(cwd, env, on_update, updates=[chunk("Hi")])

    res = drive_turn("go", make_agent=make_agent, reducer=UpdateReducer(), emit=lambda _e: None,
                     cwd="/tmp", release_wait=0, on_text=boom)
    assert res.ok and res.text == "Hi"


class StoppedFromOutside(Versioned):
    """A person's Stop as the cloud runner delivers it: `stop_turn` calls the live agent's
    `cancel` from the WS thread, never through the turn's own `cancelled()` poll."""

    def prompt(self, text):
        self.cancel_sent = True
        return super().prompt(text)


def test_a_stop_delivered_straight_to_the_agent_is_named_canopys():
    res = drive_turn("go", make_agent=lambda cwd, env, on_update: StoppedFromOutside(
                         cwd, env, on_update, updates=[chunk("Reading.")], stop="cancelled"),
                     reducer=UpdateReducer(), emit=lambda e: None, cwd="/tmp",
                     release_wait=0, log=lambda line: None)
    assert res.cancelled
    assert res.text.endswith("turn ended: cancelled (canopy sent the cancel; claude-agent-acp 0.93.0)")
