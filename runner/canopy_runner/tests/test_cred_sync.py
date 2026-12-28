"""A laptop takes an agent's Google token from canopy (`canopy agent bootstrap`) when it
cannot read a mailbox canopy serves it, or when canopy rings `credentials_changed`:
the laptop's copy is canopy's token, never only a sign-in made on it by hand."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest
from canopy_runner import cred_sync, mailbox_probe

CFG = SimpleNamespace(token="pat", base_url="https://canopy.example/")
CANDIDATES = [{"address": "eva@x.org", "agent_slug": "eva"},
              {"address": "ada@x.org", "agent_slug": "ada"}]


@pytest.fixture(autouse=True)
def _fresh():
    cred_sync.reset()
    mailbox_probe.reset()
    yield
    cred_sync.reset()
    mailbox_probe.reset()


class Calls:
    def __init__(self, rc=0, out=""):
        self.argvs, self.envs, self.rc, self.out = [], [], rc, out

    def __call__(self, argv, **kw):
        self.argvs.append(argv)
        self.envs.append(kw.get("env") or {})
        return subprocess.CompletedProcess(argv, self.rc, self.out, "")


def _sync(readable, *, now=10_000.0, run=None, candidates=CANDIDATES, done=None):
    run = run or Calls()
    return cred_sync.maybe_sync(CFG, candidates, readable, now_fn=lambda: now, run=run,
                                on_done=done or (lambda: None), background=False), run


def test_an_unreadable_mailbox_takes_the_agents_token_from_canopy(monkeypatch):
    monkeypatch.setattr("canopy_runner.device_key.canopy_cli", lambda *_: "/bin/canopy")
    done = []
    started, run = _sync(["ada@x.org"], done=lambda: done.append(1))
    assert started == ["eva"]
    assert run.argvs == [["/bin/canopy", "agent", "bootstrap", "--slug", "eva"]]
    # As the box's owner: /credentials/resolve authorizes the person on their own laptop.
    assert run.envs[0]["CANOPY_WEB_PAT"] == "pat"
    assert done == [1]   # the probe runs again, so the next heartbeat reports it readable


def test_nothing_runs_before_the_first_probe_or_when_every_mailbox_reads(monkeypatch):
    monkeypatch.setattr("canopy_runner.device_key.canopy_cli", lambda *_: "/bin/canopy")
    assert _sync(None)[0] == []
    assert _sync(["eva@x.org", "ADA@x.org"])[0] == []


def test_a_failed_sync_is_not_retried_until_the_retry_interval(monkeypatch):
    monkeypatch.setattr("canopy_runner.device_key.canopy_cli", lambda *_: "/bin/canopy")
    assert _sync([], run=Calls(rc=1, out="token: no gog token on canopy-web"))[0] == ["ada", "eva"]
    assert _sync([], now=10_000.0 + 60)[0] == []
    assert _sync([], now=10_000.0 + cred_sync.RETRY_SECONDS)[0] == ["ada", "eva"]


def test_a_ring_syncs_a_readable_agent_soon_after_its_last_attempt(monkeypatch):
    """A ring means canopy holds a NEW token: a mailbox that reads with the old one still
    takes it, after a short guard rather than the retry interval."""
    monkeypatch.setattr("canopy_runner.device_key.canopy_cli", lambda *_: "/bin/canopy")
    assert _sync([], now=10_000.0)[0] == ["ada", "eva"]
    cred_sync.ring("eva")
    assert _sync(["eva@x.org", "ada@x.org"], now=10_000.0 + 10)[0] == []
    assert _sync(["eva@x.org", "ada@x.org"],
                 now=10_000.0 + cred_sync.RING_MIN_SECONDS)[0] == ["eva"]
    assert _sync(["eva@x.org", "ada@x.org"], now=10_000.0 + 600)[0] == []   # ring consumed


def test_no_canopy_cli_says_so_and_never_raises(monkeypatch):
    monkeypatch.setattr("canopy_runner.device_key.canopy_cli", lambda *_: None)
    run = Calls()
    said = cred_sync.sync(CFG, ["eva"], run=run)
    assert "not installed" in said["eva"] and run.argvs == []


def test_a_timeout_is_an_answer_not_a_crash():
    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)
    said = cred_sync.sync(CFG, ["eva"], run=slow, cli="/bin/canopy")
    assert "timed out" in said["eva"]


def test_the_probe_keeps_its_candidates_and_can_be_rerun_soon():
    class Client:
        def runner_mailboxes(self):
            return CANDIDATES

    def gog(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, '{"keys": []}', "")

    assert mailbox_probe.maybe_probe(SimpleNamespace(mailboxes={}), Client(),
                                     now_fn=lambda: 5.0, runner=gog)
    assert mailbox_probe.candidates() == CANDIDATES
    assert mailbox_probe.readable() == []
    assert cred_sync.unreadable_agents(mailbox_probe.candidates(), mailbox_probe.readable()) == {"eva", "ada"}
    mailbox_probe.probe_soon()
    assert mailbox_probe.maybe_probe(SimpleNamespace(mailboxes={}), Client(),
                                     now_fn=lambda: 6.0, runner=gog)


def test_an_agent_this_box_does_not_serve_is_never_asked_for(monkeypatch):
    """Canopy refuses it every time, and a refusal delayed by sleep alarms the box's owner."""
    monkeypatch.setattr("canopy_runner.device_key.canopy_cli", lambda *_: "/bin/canopy")
    rows = [{**CANDIDATES[0], "serves": False}, {**CANDIDATES[1], "serves": True}]
    cred_sync.ring("eva")
    assert _sync([], candidates=rows)[0] == ["ada"]
    # An older server says nothing about it: asked as before.
    assert _sync([], candidates=CANDIDATES, now=20_000.0)[0] == ["ada", "eva"]
