"""First reports of one event arriving together, against a real unique constraint.

SQLite runs one writer at a time, so this interleaving cannot happen in the rest of the suite. Skipped there; CI's
`Backend pytest` job runs it.
"""
from __future__ import annotations

import threading

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, connections

from apps.events import services
from apps.events.models import Event
from apps.workspaces.models import Workspace

pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="concurrent inserts need PostgreSQL"),
    pytest.mark.django_db(transaction=True),
]

REPORTERS = 4


def test_first_reports_of_one_event_at_once_are_one_row_and_lose_nothing(monkeypatch):
    owner = get_user_model().objects.create(username="owner", email="owner@x.org")
    acme = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    barrier, real, seen = threading.Barrier(REPORTERS), services._bump, threading.local()

    def bump(workspace, data):
        """The real one, but every reporter has looked for the shared row before any of them inserts it."""
        found = real(workspace, data)
        if data["key"] == "same" and not getattr(seen, "looked", False):
            seen.looked = True
            barrier.wait(30)
        return found

    monkeypatch.setattr(services, "_bump", bump)
    results, failed, news = [], [], []

    def report(n):
        first_today = []
        try:
            results.append(services.record(
                [{"source": "t", "key": "same"}, {"source": "t", "key": f"own-{n}"}],
                workspace=acme, first_today=first_today))
            news.append(0 in first_today)
        except BaseException as e:  # noqa: BLE001 — carried back to the test's own thread
            failed.append(e)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=report, args=(n,)) for n in range(REPORTERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not any(t.is_alive() for t in threads), "a deadlock"
    assert not failed, failed
    assert Event.objects.get(key="same").count == REPORTERS
    assert Event.objects.filter(key__startswith="own-").count() == REPORTERS
    assert sum(r["coalesced"] for r in results) == REPORTERS - 1
    assert news.count(True) == 1
