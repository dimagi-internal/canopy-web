"""Reports a managed child sends its parent at the same moment, against real row locks (`lineage_api.report_back`).

SQLite has no row locks, so these interleavings cannot happen in the rest of the suite. Each report reads which of the
child's updates it overtakes; sent together, they all read before any was recorded, and the parent got every one.

Skipped on SQLite; CI's `Backend pytest` job runs it.
"""
from __future__ import annotations

import threading

import pytest
from django.db import connection, connections

from apps.canopy_sessions import lineage_api
from apps.canopy_sessions.models import Session
from apps.harness.models import Turn

from .fixtures.session_ownership import _managed_child, w  # noqa: F401 — the fixture

pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need PostgreSQL"),
    pytest.mark.django_db(transaction=True),
]
TOGETHER = 4


def test_updates_sent_at_once_leave_the_parent_one(w, settings):  # noqa: F811
    settings.CHAT_STUB_EXECUTOR = False
    child = _managed_child(w)
    barrier, got = threading.Barrier(TOGETHER), []

    def report(i):
        try:
            mine = Session.objects.get(pk=child.pk)
            barrier.wait(30)
            got.append(lineage_api.report_back(mine, asker=w["jj"], summary=f"part {i}", kind="progress").pk)
        except BaseException as e:  # noqa: BLE001 — carried back to the test's own thread
            got.append(repr(e))
        finally:
            connections.close_all()

    threads = [threading.Thread(target=report, args=(i,)) for i in range(TOGETHER)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    sent = Turn.objects.filter(pk__in=got)
    assert sent.count() == TOGETHER, got
    waiting = sent.get(status=Turn.QUEUED)
    assert f"replaces {TOGETHER - 1} earlier interim update(s)" in waiting.prompt
