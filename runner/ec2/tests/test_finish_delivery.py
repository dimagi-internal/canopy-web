"""A turn's finish is delivered, not merely sent.

A finish canopy-web never heard leaves the turn EXECUTING until the lease sweep
marks finished work LOST (and starts a debugger on it). Two holes made that
happen: `_api` let a raw read error (a reset, a remote disconnect, a read
timeout, a short body) escape instead of answering like "unreachable", and the
finish was sent once. These pin both shut.
"""
from __future__ import annotations

import http.client
import io
import socket

import pytest


@pytest.fixture
def cr(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_bearer", lambda: "")
    monkeypatch.setattr(cloud_runner, "BASE_URL", "http://canopy.invalid")
    return cloud_runner


# ── _api answers a dead connection like an unreachable one ───────────────────

@pytest.mark.parametrize("exc", [
    ConnectionResetError(104, "Connection reset by peer"),
    http.client.RemoteDisconnected("Remote end closed connection without response"),
    socket.timeout("The read operation timed out"),
    TimeoutError("timed out"),
])
def test_a_raw_connection_error_is_status_zero(cr, monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(cr.urllib.request, "urlopen", boom)
    assert cr._api("POST", "/turns/t/finish", {"status": "done"}) == (0, None)


def test_a_short_body_after_the_headers_is_status_zero(cr, monkeypatch):
    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            raise http.client.IncompleteRead(b"{", 10)
    monkeypatch.setattr(cr.urllib.request, "urlopen", lambda *a, **k: Resp())
    assert cr._api("POST", "/turns/t/finish", {"status": "done"}) == (0, None)


# ── a finish that did not land is kept and re-sent ───────────────────────────

class _Server:
    """A fake `_api` answering the finish route from a script of statuses."""

    def __init__(self, *statuses):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, method, path, body=None, **kw):
        self.calls.append((method, path, body))
        return (self.statuses.pop(0) if self.statuses else 200), None


def test_a_finish_that_landed_is_not_kept(cr, monkeypatch):
    monkeypatch.setattr(cr, "_api", _Server(200))
    assert cr._post_finish("t1", {"status": "done"})[0] == 200
    assert cr._pending_finish_ids() == []


@pytest.mark.parametrize("status", [0, 401, 429, 500, 502, 503])
def test_a_finish_that_may_still_land_is_kept_and_delivered_later(cr, monkeypatch, status):
    server = _Server(status, 200)
    monkeypatch.setattr(cr, "_api", server)
    body = {"status": "done", "result_note": "all good", "session_key": "s1"}
    assert cr._post_finish("t1", body)[0] == status
    assert cr._pending_finish_ids() == ["t1"]

    cr._retry_pending_finishes(now=cr.time.time() + cr.FINISH_RETRY_BASE_SECONDS + 1)
    assert cr._pending_finish_ids() == []
    assert server.calls[-1] == ("POST", "/turns/t1/finish", body)   # the same finish, again


@pytest.mark.parametrize("status", [404, 409, 422])
def test_an_answer_that_cannot_change_is_not_retried(cr, monkeypatch, status):
    monkeypatch.setattr(cr, "_api", _Server(status))
    cr._post_finish("t1", {"status": "done"})
    assert cr._pending_finish_ids() == []


def test_retries_back_off_and_wait_their_turn(cr, monkeypatch):
    server = _Server(503, 503, 503)
    monkeypatch.setattr(cr, "_api", server)
    t0 = cr.time.time()
    cr._post_finish("t1", {"status": "done"})
    cr._retry_pending_finishes(now=t0 + 1)              # not due yet
    assert len(server.calls) == 1

    cr._retry_pending_finishes(now=t0 + cr.FINISH_RETRY_BASE_SECONDS + 1)
    assert len(server.calls) == 2
    rec = cr._read_pending_finishes()["t1"]
    assert rec["attempts"] == 2 and rec["last"] == 503
    first_wait = rec["next_at"] - (t0 + cr.FINISH_RETRY_BASE_SECONDS + 1)

    cr._retry_pending_finishes(now=rec["next_at"])
    rec2 = cr._read_pending_finishes()["t1"]
    assert rec2["attempts"] == 3
    assert rec2["next_at"] - rec["next_at"] > first_wait   # backed off further


def test_a_terminal_answer_on_retry_drops_it(cr, monkeypatch):
    monkeypatch.setattr(cr, "_api", _Server(0, 404))
    cr._post_finish("t1", {"status": "done"})
    cr._retry_pending_finishes(now=cr.time.time() + 3600)
    assert cr._pending_finish_ids() == []


def test_it_gives_up_eventually(cr, monkeypatch):
    monkeypatch.setattr(cr, "_api", _Server(0, 0))
    cr._post_finish("t1", {"status": "done"})
    cr._retry_pending_finishes(now=cr.time.time() + cr.FINISH_GIVE_UP_SECONDS + 1)
    assert cr._pending_finish_ids() == []


def test_the_kept_finish_survives_a_restart(cr, monkeypatch, load_cloud_runner):
    monkeypatch.setattr(cr, "_api", _Server(0))
    cr._post_finish("t1", {"status": "failed", "result_note": "x"})
    fresh = load_cloud_runner()
    fresh.PENDING_FINISH_FILE = cr.PENDING_FINISH_FILE
    server = _Server(200)
    monkeypatch.setattr(fresh, "_api", server)
    fresh._retry_pending_finishes(now=fresh.time.time() + 3600)
    assert server.calls == [("POST", "/turns/t1/finish", {"status": "failed", "result_note": "x"})]
    assert fresh._pending_finish_ids() == []


def test_a_waiting_finish_keeps_its_turns_lease(cr, monkeypatch):
    # Until canopy-web hears the finish, the turn must ride the heartbeat or the
    # sweep marks it LOST — the very thing the retry exists to prevent.
    monkeypatch.setattr(cr, "_api", _Server(0))
    monkeypatch.setattr(cr, "_mark_in_flight", lambda n: None)
    cr._post_finish("t1", {"status": "done"})
    assert cr._heartbeat_body(["t2"])["active_turn_ids"] == ["t2", "t1"]


def test_the_retry_runs_off_the_polling_thread(cr, monkeypatch):
    monkeypatch.setattr(cr, "_api", _Server(0, 200))
    assert cr.maybe_retry_pending_finishes() is False   # nothing waiting
    cr._post_finish("t1", {"status": "done"})
    monkeypatch.setattr(cr, "FINISH_RETRY_BASE_SECONDS", 0.0)
    rec = cr._read_pending_finishes()
    rec["t1"]["next_at"] = 0
    cr._write_pending_finishes(rec)
    assert cr.maybe_retry_pending_finishes() is True
    cr._FINISH_RETRIER["thread"].join(5)
    assert cr._pending_finish_ids() == []


def test_every_finish_goes_through_the_kept_path():
    # A finish POSTed straight through `_api` would be sent once again.
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "cloud_runner.py").read_text()
    sites = [line for line in src.splitlines() if "/finish\"" in line and "_api(" in line]
    assert len(sites) == 2, sites   # _post_finish's first send and its retry


# ── a finish names the claim it ends ─────────────────────────────────────────

FIRST, SECOND = "2030-01-01T10:00:00.000001Z", "2030-01-01T11:00:00.000002Z"


def test_a_finish_and_its_replay_name_the_claim_they_end(cr, monkeypatch):
    server = _Server(0, 200)
    monkeypatch.setattr(cr, "_api", server)
    cr._holds_claim({"id": "t1", "claimed_at": FIRST})
    cr._post_finish("t1", {"status": "done"})
    cr._holds_claim({"id": "t1", "claimed_at": SECOND})
    cr._retry_pending_finishes(now=9e12)
    assert [body["claimed_at"] for _m, _p, body in server.calls] == [FIRST, FIRST]


def test_a_turn_with_no_known_claim_is_finished_as_it_is(cr, monkeypatch):
    server = _Server(200, 200)
    monkeypatch.setattr(cr, "_api", server)
    cr._holds_claim({"id": "t1", "claimed_at": FIRST})
    cr._post_finish("t2", {"status": "done"})
    cr._holds_claim({"id": "t1"})
    cr._post_finish("t1", {"status": "done"})
    assert all("claimed_at" not in body for _m, _p, body in server.calls)


def test_a_later_claims_kept_finish_outlives_the_earlier_ones_answer(cr, monkeypatch):
    def api(method, path, body=None, **kw):
        if body["claimed_at"] == FIRST and kw.get("quiet"):
            # While the first claim's finish is being answered, the second's is kept.
            cr._holds_claim({"id": "t1", "claimed_at": SECOND})
            cr._post_finish("t1", {"status": "done"})
            return 409, None
        return 0, None

    monkeypatch.setattr(cr, "_api", api)
    cr._holds_claim({"id": "t1", "claimed_at": FIRST})
    cr._post_finish("t1", {"status": "failed"})
    cr._retry_pending_finishes(now=9e12)
    assert cr._read_pending_finishes()["t1"]["body"] == {"status": "done", "claimed_at": SECOND}


# ── what `_api` says of a turn, and of an error ──────────────────────────────

class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b"{}"


@pytest.mark.parametrize("path, named", [
    ("/turns/t-1/start", "t-1"), ("/turns/t-1/events", "t-1"),
    ("/turns/t-1/transcript", "t-1"), ("/turns/t-1/live-text", "t-1"),
    ("/turns/t-1/finish", None), ("/runners/r/claim", None), ("/runners/r/sessions", None),
])
def test_only_calls_that_add_to_a_turn_name_it_as_parent(cr, monkeypatch, path, named):
    sent = []
    monkeypatch.setattr(cr.urllib.request, "urlopen", lambda req, **k: sent.append(req) or _Resp())
    cr._api("POST", path, {})
    assert sent[0].get_header("X-canopy-parent-turn") == named


def test_an_errors_reason_goes_only_to_the_caller_that_asks(cr, monkeypatch, capsys):
    def refuse(req, **k):
        raise cr.urllib.error.HTTPError(req.full_url, 409, "no", {}, io.BytesIO(b'{"error": "zk_wrap_missing"}'))

    monkeypatch.setattr(cr.urllib.request, "urlopen", refuse)
    assert cr._api("GET", "/x", quiet=True) == (409, None)
    assert cr._api("GET", "/x", quiet=True, errors=True) == (409, {"error": "zk_wrap_missing"})
    assert capsys.readouterr().out == ""


def test_a_vault_this_box_has_no_key_for_fails_its_check(cr, monkeypatch, capsys):
    reply = {"code": 409, "body": b'{"error": "zk_wrap_missing", "kv": 3, "detail": "private words"}'}

    def answer(req, **k):
        if reply["code"] != 200:
            raise cr.urllib.error.HTTPError(req.full_url, reply["code"], "no", {}, io.BytesIO(reply["body"]))
        return _Resp()

    monkeypatch.setattr(cr.urllib.request, "urlopen", answer)
    monkeypatch.setattr(cr, "_aws_proof_headers", lambda url: {"X-Proof": "p"})
    monkeypatch.setattr(cr, "_VAULT_PROBE_AT", {})
    cr._probe_agent_vault("hal")
    assert cr._HEALTH["zk.hal"]["status"] == "fail"
    reply["code"] = 403
    cr._VAULT_PROBE_AT.clear()
    cr._probe_agent_vault("hal")
    assert "private words" not in capsys.readouterr().out
    reply["code"] = 200
    cr._VAULT_PROBE_AT.clear()
    cr._probe_agent_vault("hal")
    assert "zk.hal" not in cr._HEALTH
