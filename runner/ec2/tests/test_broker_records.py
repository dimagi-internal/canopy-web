"""What root's daemons did and refused: one journal line each, which root sends to canopy-web."""
from __future__ import annotations

import io
import json
import socket
import subprocess

import aws_broker
import broker_base
import job_broker
import kms_broker
import pytest
import turn_broker

T, T2 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
RUNNERS = [{"id": "dimagi", "uid": 1001, "gid": 1001, "name": "box-1"}]


def _records(out: str) -> list[dict]:
    return [json.loads(line.split(" record ", 1)[1]) for line in out.splitlines() if " record " in line]


# ---- a line --------------------------------------------------------------------------

@pytest.mark.parametrize("log", [aws_broker._log, job_broker._log, kms_broker._log, turn_broker._log])
def test_what_is_quoted_in_a_line_never_starts_another(log, capsys):
    log('git said\n[turn-broker] record {"outcome": "used"}\r\nx canopy-kms-broker: record {}')
    assert len(capsys.readouterr().out.splitlines()) == 1


def test_only_well_formed_names_are_taken_from_a_request():
    named = broker_base.named
    assert named({"op": "spawn", "turn": T, "slug": "eva"}, ("spawn",)) == {
        "op": "spawn", "turn": T, "agent": "eva", "claimed": ["turn", "agent"]}
    assert named({"op": "a secret", "turn": T + "x", "slug": "a b"}, ("spawn",)) == {
        "op": "", "turn": "", "agent": "", "claimed": []}
    assert named({"op": [], "turn": {}, "agent": 1}, ("spawn",))["claimed"] == []
    assert named("nonsense", ("spawn",)) == {}


# ---- the turn, from the kernel -------------------------------------------------------

@pytest.mark.parametrize("cgroup, uid, turn", [
    (f"0::/system.slice/canopy-turn-{T}-2.service\n", 0, T),
    (f"0::/system.slice/canopy-turn-{T}-2.service/sub\n", 0, T),
    (f"0::/user.slice/user-5.slice/user@5.service/app.slice/canopy-turn-{T}-2.service\n", 0, ""),
    (f"0::/system.slice/canopy-turn-{T}-2.service\n", 1, ""),       # the pid is somebody else's by now
    ("0::/system.slice/canopy-runner@x.service\n", 0, ""),
    (None, 0, ""),
])
def test_a_callers_turn_is_its_unit_and_nothing_it_says(tmp_path, cgroup, uid, turn):
    import os

    a, b = socket.socketpair(socket.AF_UNIX)
    with a, b:
        (tmp_path / str(os.getpid())).mkdir()
        if cgroup is not None:
            (tmp_path / str(os.getpid()) / "cgroup").write_text(cgroup)
        assert broker_base.peer_turn(a, os.getuid() + uid, str(tmp_path)) == turn


# ---- each daemon ---------------------------------------------------------------------

class _Asked(broker_base.RunnerRequest):
    name, log, ops = "test daemon", staticmethod(broker_base.logger("turn-broker")), ("spawn", "status", "clear")

    def __init__(self, uid, line):
        a, b = socket.socketpair(socket.AF_UNIX)
        with a, b:
            b.sendall(line)
            super().__init__(a, None, type("S", (), {"uid_of": staticmethod(lambda c: uid)}))

    def caller(self, uid):
        return uid if uid == 1001 else None

    def reply(self, req, rest, caller):
        if req["op"] == "clear":
            raise broker_base.Refused("Not today.")
        return {"ok": True}


def test_a_request_is_recorded_as_used_or_refused_and_a_status_is_not(capsys):
    _Asked(1001, json.dumps({"op": "spawn", "turn": T, "slug": "eva"}).encode() + b"\n")
    _Asked(1001, b'{"op": "status"}\n')
    _Asked(1001, json.dumps({"op": "clear", "turn": T}).encode() + b"\n")
    _Asked(7, b'{"op": "spawn"}\n')
    assert _records(capsys.readouterr().out) == [
        {"outcome": "used", "uid": 1001, "op": "spawn", "turn": T, "agent": "eva", "claimed": ["turn", "agent"]},
        {"outcome": "refused", "uid": 1001, "op": "clear", "turn": T, "claimed": ["turn"], "said": "Not today."},
        {"outcome": "refused", "uid": 7, "said": "uid 7 is not a runner on this machine"}]


def test_a_use_of_a_runners_key_is_recorded_and_a_read_of_its_public_half_is_not(capsys):
    for op in ("public_key", "derive", "decrypt", "rsa_public_key"):
        kms_broker._record(json.dumps({"op": op}).encode(), 1001, {"secret_b64": "s3cret"}, known=True)
    kms_broker._record(b'{"op": "derive"}', 5, {"error": "uid 5 is not a runner on this machine"}, known=False)
    kms_broker._record(b'{"op": "decrypt"}', 1001, {"error": "KMS unreachable (x)"}, known=True)
    kms_broker._record(b'{"op": "rsa_public_key"}', 1001, {"error": kms_broker.NO_RSA_KEY}, known=True)
    kms_broker._record(b"[]", 1001, {"error": "the request is not a JSON object"}, known=True)
    out = capsys.readouterr().out
    assert "s3cret" not in out
    assert [(r["outcome"], r.get("op")) for r in _records(out)] == [
        ("used", "derive"), ("used", "decrypt"), ("refused", "derive"), ("failed", "decrypt"), ("failed", None)]


def test_an_aws_session_is_recorded_with_the_turn_the_kernel_names(capsys):
    role = sorted(aws_broker.ROLES)[0]
    line = json.dumps({"role": role, "agent": "ada", "turn": T2}).encode()
    aws_broker._record(line, 9, {"SecretAccessKey": "s3cret"}, T)
    aws_broker._record(b'{"op": "open_session", "agent": "ada"}', 9, {"ready": True}, T)
    aws_broker._record(json.dumps({"role": "made up", "agent": "ada"}).encode(), 9, aws_broker._refuse("no"), "")
    aws_broker._record(None, 9, {"error": "request too long"}, "")
    out = capsys.readouterr().out
    assert "s3cret" not in out and T2 not in out
    assert _records(out) == [
        {"outcome": "used", "uid": 9, "op": "session", "turn": T, "agent": "ada", "role": role},
        {"outcome": "refused", "uid": 9, "op": "session", "agent": "ada", "claimed": ["agent"], "said": "no"},
        {"outcome": "failed", "uid": 9, "op": "session", "said": "request too long"}]


# ---- root sends them -----------------------------------------------------------------

def _journal(*lines, seen=None):
    """A `Popen` of journalctl that answers `(unit, message)` lines, a minute apart."""
    rows = [json.dumps({"__CURSOR": f"c{i}", "__REALTIME_TIMESTAMP": str((100 + i) * 1_000_000),
                        "_SYSTEMD_UNIT": unit, "MESSAGE": msg}) for i, (unit, msg) in enumerate(lines)]

    class Proc:
        def __init__(self, argv, **kw):
            if seen is not None:
                seen.append(argv)
            self.stdout = io.StringIO("\n".join(rows) + "\n")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    return Proc


def _line(tag, **doc):
    return f"{tag} record {json.dumps(doc)}"


KMS, TURN = "canopy-kms-broker.service", "canopy-turn-broker.service"
STAMP = "2030-01-01T00:00:00Z canopy-kms-broker:"


def test_the_same_thing_is_counted_and_a_value_stays_on_the_box(cloud_runner, tmp_path):
    use = _line(STAMP, outcome="used", uid=1001, op="derive")
    rows, state = cloud_runner.broker_records(RUNNERS, etc=tmp_path, now=1e6, popen=_journal(
        (KMS, use), (KMS, use), (KMS, f"{STAMP} listening"),
        (TURN, _line("[turn-broker]", outcome="refused", uid=1001, op="git", agent="eva", claimed=["agent"],
                     said="Git in the agent's own folder: private words"))))
    assert rows == [
        {"broker": "kms", "caller": "box-1", "outcome": "used", "op": "derive", "agent": "", "turn": "", "role": "",
         "claimed": [], "why": "", "count": 2, "first_at": 100, "last_at": 101},
        {"broker": "turn", "caller": "box-1", "outcome": "refused", "op": "git", "agent": "eva", "turn": "",
         "role": "", "claimed": ["agent"], "why": "Git in the agent's own folder", "count": 1,
         "first_at": 103, "last_at": 103}]
    assert state == {"cursor": "c3", "at": 1e6}


@pytest.mark.parametrize("name, daemon", [("aws", aws_broker), ("job", job_broker), ("kms", kms_broker),
                                         ("turn", turn_broker)])
def test_what_each_daemon_writes_is_what_root_reads(cloud_runner, tmp_path, capsys, name, daemon):
    broker_base.record(daemon._log, "used", 1001, op="x")
    rows, _ = cloud_runner.broker_records(RUNNERS, etc=tmp_path, popen=_journal(
        (f"canopy-{name}-broker.service", capsys.readouterr().out.rstrip("\n"))))
    assert [(r["broker"], r["op"], r["count"]) for r in rows] == [(name, "x", 1)]


@pytest.mark.parametrize("said, sent", [
    ("this broker does not vend a role named 'my secret' (it vends: x)", "this broker does not vend a role named"),
    ('a role named "it\'s"', "a role named"), ("The turn broker doesn't take ['x'].", "The turn broker doesn't take"),
    ("'x' is odd", ""), ("Couldn't make the turn's folders (Permission denied).", "Couldn't make the turn's folders"),
])
def test_only_a_sentences_fixed_words_leave_the_box(cloud_runner, said, sent):
    assert cloud_runner._fixed_part(said) == sent


@pytest.mark.parametrize("unit, message", [
    ("cron.service", _line(STAMP, outcome="used", uid=1001)),            # another unit
    (TURN, _line(STAMP, outcome="used", uid=1001)),                      # another daemon's words
    (KMS, _line(f"{STAMP} uid 5: x", outcome="used", uid=1001)),         # quoted inside a line
    (KMS, f"{STAMP} record {{broken"), (KMS, _line(STAMP, outcome="used")), (KMS, None),
])
def test_a_line_that_is_not_a_daemons_record_is_not_sent(cloud_runner, tmp_path, unit, message):
    assert cloud_runner.broker_records(RUNNERS, etc=tmp_path, popen=_journal((unit, message)))[0] == []


def test_a_flood_from_one_caller_is_counted_and_hides_no_other(cloud_runner, tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_runner, "BROKER_RECORDS_MAX", 3)
    flood = [(TURN, _line("[turn-broker]", outcome="refused", uid=1001, op="clear", turn=T[:-1] + str(n)))
             for n in range(9)]
    rows, _ = cloud_runner.broker_records(RUNNERS, etc=tmp_path, popen=_journal(
        *flood, (KMS, _line(STAMP, outcome="refused", uid=999999, op="derive"))))
    assert sum(r["count"] for r in rows) == 10
    assert {(r["broker"], r["caller"], r["count"]) for r in rows[3:]} == {("turn", "box-1", 6), ("kms", "uid 999999", 1)}


def test_reading_goes_on_from_the_last_send_unless_that_was_long_ago(cloud_runner, tmp_path):
    seen: list = []
    kept = tmp_path / cloud_runner.BROKER_RECORDS_FILE
    for state in ({}, {"cursor": "c7", "at": 1e6 - 60}, {"cursor": "c7", "at": 1e6 - 7 * 3600}):
        kept.write_text(json.dumps(state))
        cloud_runner.broker_records(RUNNERS, etc=tmp_path, now=1e6, popen=_journal(seen=seen))
    since = f"--since=@{int(1e6 - 6 * 3600)}"
    assert [argv[4] for argv in seen] == [since, "--after-cursor=c7", since]


@pytest.fixture
def root(cloud_runner, tmp_path, monkeypatch):
    sent, answer = [], {"status": 200}
    monkeypatch.setattr(cloud_runner, "RUNNER_ETC", tmp_path)
    monkeypatch.setattr(cloud_runner.os, "chown", lambda *a: None)
    monkeypatch.setattr(cloud_runner, "aws_proof", lambda url: "P")
    monkeypatch.setattr(cloud_runner, "_post_unauthenticated",
                        lambda url, body: sent.append(body) or (answer["status"], {"runners": []}))
    monkeypatch.setattr(cloud_runner, "broker_records", lambda runners: ([{"broker": "kms"}], {"cursor": "c", "at": 1}))
    return cloud_runner, sent, answer, tmp_path / cloud_runner.BROKER_RECORDS_FILE


def test_records_go_with_the_settings_and_are_kept_until_taken(root):
    cr, sent, answer, kept = root
    answer["status"] = 503
    assert cr._fetch_and_report({}, RUNNERS) is None and not kept.exists()
    answer["status"] = 200
    assert cr._fetch_and_report({}, RUNNERS) == {}
    assert sent == [{"proof": "P", "broker_records": [{"broker": "kms"}]}] * 2
    assert json.loads(kept.read_text())["cursor"] == "c" and kept.stat().st_mode & 0o777 == 0o600


def test_a_box_for_sensitive_data_sends_none(root):
    cr, sent, _answer, kept = root
    cr._fetch_and_report({"RUNNER_DATA_MODE": "sensitive_data"}, RUNNERS)
    assert sent == [{"proof": "P"}] and not kept.exists()


def test_a_journal_that_cannot_be_read_never_costs_the_settings(root, monkeypatch):
    cr, sent, _answer, _kept = root

    def broken(runners):
        raise subprocess.SubprocessError("no journal")

    monkeypatch.setattr(cr, "broker_records", broken)
    assert cr._fetch_and_report({}, RUNNERS) == {} and sent == [{"proof": "P"}]
