"""A canopy-launched laptop session that the usage cap answered first goes back to the queue.

A laptop turn reads DONE once its session exists, so after pausing the box the runner
asks canopy-web to queue that turn again (tests/test_capped_session_requeue.py), but only
when the cap was the session's whole answer, so no work runs twice.
"""
import json

from canopy_runner import caller, hooks
from canopy_runner.hook_listener import HookListener
from canopy_transcript.usage_limit import capped_before_any_reply

CAP = "You've hit your weekly limit · resets 4pm (America/Denver)"
TURN = "c3188a6c-70d7-416d-a559-9c9875a9aa7d"


def _write(tmp_path, *records):
    t = tmp_path / "t.jsonl"
    t.write_text("".join(json.dumps(r) + "\n" for r in records))
    return t


def _user():
    return {"type": "user", "message": {"role": "user", "content": "/eva:goals"}}


def _cap(uuid="u-1"):
    return {"type": "assistant", "uuid": uuid, "isApiErrorMessage": True, "error": "rate_limit",
            "message": {"model": "<synthetic>", "content": [{"type": "text", "text": CAP}]}}


def _reply():
    return {"type": "assistant", "uuid": "r-1",
            "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}


def test_a_cap_as_the_only_answer_counts(tmp_path):
    assert capped_before_any_reply(_write(tmp_path, _user(), _cap()))


def test_any_real_work_before_the_cap_does_not(tmp_path):
    assert not capped_before_any_reply(_write(tmp_path, _user(), _reply(), _cap()))


def test_no_cap_at_all_does_not(tmp_path):
    assert not capped_before_any_reply(_write(tmp_path, _user()))
    assert not capped_before_any_reply(tmp_path / "missing.jsonl")


class _Client:
    def __init__(self):
        self.calls = []

    def requeue_capped_turn(self, turn_id, *, attempt, note=""):
        self.calls.append((turn_id, attempt, note))


def _report(tmp_path, monkeypatch, transcript, *, turn=TURN):
    monkeypatch.setattr(caller, "turn_for_task", lambda task: turn if task == "goals-aa7d" else "")
    client = _Client()
    hooks.report_capped_session(client, {"transcript_path": str(transcript)},
                                [("eva", "goals-aa7d")], CAP, "u-1", background=False)
    return client.calls


def test_the_turn_that_opened_the_session_is_sent_back(tmp_path, monkeypatch):
    calls = _report(tmp_path, monkeypatch, _write(tmp_path, _user(), _cap()))
    assert [(t, a) for t, a, _n in calls] == [(TURN, "u-1")]
    assert "weekly limit" in calls[0][2]


def test_not_when_the_agent_had_already_worked(tmp_path, monkeypatch):
    assert _report(tmp_path, monkeypatch, _write(tmp_path, _user(), _reply(), _cap())) == []


def test_not_for_a_session_canopy_did_not_launch(tmp_path, monkeypatch):
    assert _report(tmp_path, monkeypatch, _write(tmp_path, _user(), _cap()), turn="") == []


def test_the_listener_reports_after_pausing_with_the_sessions_task(tmp_path):
    order = []
    t = _write(tmp_path, _user(), _cap())
    hl = HookListener(port=0, nonce="n", resolve_session=lambda cwd: "", forward=lambda: False,
                      resolve_task=lambda cwd: [("eva", "goals-aa7d")] if cwd == "/wt" else [],
                      on_usage_limit=lambda text: order.append(("pause", text)),
                      on_capped_session=lambda p, keys, text, rec: order.append(("requeue", keys, rec)))
    hl.handle_payload({"hook_event_name": "StopFailure", "error": "rate_limit", "cwd": "/wt",
                       "transcript_path": str(t)})
    assert order == [("pause", CAP), ("requeue", [("eva", "goals-aa7d")], "u-1")]


def test_a_failed_pause_reports_nothing(tmp_path):
    seen = []

    def pause(_text):
        raise RuntimeError("canopy-web unreachable")

    hl = HookListener(port=0, nonce="n", resolve_session=lambda cwd: "", forward=lambda: False,
                      resolve_task=lambda cwd: [("eva", "goals-aa7d")], on_usage_limit=pause,
                      on_capped_session=lambda *a: seen.append(a))
    hl.handle_payload({"hook_event_name": "Stop", "cwd": "/wt",
                       "transcript_path": str(_write(tmp_path, _user(), _cap()))})
    assert seen == []
