"""Two asks for one secret at the same moment leave one open card, and an ask and an answer never wait for each other,
against real locks.

SQLite runs one writer at a time, so this interleaving cannot happen in the rest of the suite. Skipped there; CI's
`Backend pytest` job runs it.
"""
from __future__ import annotations

import threading
import time

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction

from apps.agents.credentials import secret_requests, zk
from apps.agents.models import Agent, AgentSecretRequest
from apps.canopy_sessions.models import Session
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="concurrent asks need PostgreSQL"),
    pytest.mark.django_db(transaction=True),
]

ASKERS = 4


def _agent():
    owner = get_user_model().objects.create(username="owner", email="owner@x.org")
    acme = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    WorkspaceMembership.objects.create(workspace=acme, user=owner, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="bailey", name="Bailey", workspace=acme, owner=owner, runtime_secrets=["TOKEN"])
    return owner, acme, agent


@pytest.mark.parametrize("in_chat", [True, False])
@pytest.mark.parametrize("same_words", [True, False])
def test_asks_at_the_same_moment_leave_one_open_card(monkeypatch, in_chat, same_words):
    owner, acme, agent = _agent()
    session = Session.objects.create(workspace=acme, agent=agent) if in_chat else None
    monkeypatch.setattr(secret_requests, "_session_of_caller", lambda agent: session)
    barrier, real = threading.Barrier(ASKERS), AgentSecretRequest.objects.create

    def create(**fields):
        """The real one, but an ask that found none open waits a moment for the others to look too."""
        try:
            barrier.wait(1)
        except threading.BrokenBarrierError:
            pass
        return real(**fields)

    monkeypatch.setattr(AgentSecretRequest.objects, "create", create)
    failed = []

    def ask(n):
        try:
            secret_requests.create(agent, name="TOKEN", reason="", used_for="push fixes",
                                   also_opens="nothing else" if same_words else f"repo {n}", user=owner)
        except BaseException as e:  # noqa: BLE001 — carried back to the test's own thread
            failed.append(e)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=ask, args=(n,)) for n in range(ASKERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not any(t.is_alive() for t in threads), "a deadlock"
    assert not failed, failed
    assert len(secret_requests.open_requests(agent)) == 1


def _someone_waits_for_a_lock() -> bool:
    with connection.cursor() as cur:
        cur.execute("SELECT count(*) FROM pg_locks WHERE NOT granted")
        return cur.fetchone()[0] > 0


def test_an_answer_waits_for_an_ask_without_holding_what_the_ask_needs(monkeypatch):
    """An ask takes the agent and then its open requests. An answer that held the request while it waited for the
    agent would leave each waiting for the other."""
    owner, _acme, agent = _agent()
    monkeypatch.setattr(secret_requests, "_session_of_caller", lambda agent: None)
    monkeypatch.setattr(zk, "set_values", lambda agent, **_: zk._locked(agent))
    said = {"name": "TOKEN", "reason": "", "used_for": "push fixes", "also_opens": "nothing else", "user": owner}
    req = secret_requests.create(agent, **said)
    failed = []

    def answer():
        try:
            secret_requests.fulfil(req, kv=0, value_zk="zks1:sealed", user=owner)
        except BaseException as e:  # noqa: BLE001 — carried back to the test's own thread
            failed.append(e)
        finally:
            connections.close_all()

    thread = threading.Thread(target=answer)
    with transaction.atomic():
        Agent.objects.select_for_update(no_key=True).get(pk=agent.pk)  # as an ask does first
        thread.start()
        until = time.monotonic() + 10
        while not _someone_waits_for_a_lock() and time.monotonic() < until:
            time.sleep(0.02)
        assert _someone_waits_for_a_lock(), failed
        AgentSecretRequest.objects.select_for_update(nowait=True).get(pk=req.pk)  # what the ask takes next
    thread.join(60)
    assert not thread.is_alive() and not failed, failed
    req.refresh_from_db()
    assert req.status == req.FULFILLED
