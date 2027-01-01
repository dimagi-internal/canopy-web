"""A wait set again at the moment the clock tells its end, against real row locks (`pr_watches`).

Setting one locks the conversation, then the wait. The clock locked them the other way round, and PostgreSQL ended one of
the two with a deadlock every time. SQLite has no row locks: skipped there, run by CI's `Backend pytest` job.
"""
from __future__ import annotations

import datetime as dt
import threading
import time

import pytest
from django.db import connection, connections
from django.utils import timezone

from apps.canopy_sessions import pr_watches
from apps.canopy_sessions.models import PullRequestWatch, Session

from .test_pull_request_watches import World

pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need PostgreSQL"),
    pytest.mark.django_db(transaction=True),
]


def _held_up() -> bool:
    """Does another connection to this database wait for a lock?"""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_stat_clear_snapshot()")      # else one transaction reads the same answer each time
        cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'")
        return cursor.fetchone()[0] > 0


def test_a_wait_set_again_as_its_end_is_told_does_not_deadlock():
    w, now = World(), timezone.now()
    chat = Session.objects.create(agent=w.hal, workspace=w.ws, title="Ship it", created_by=w.owner)
    of = dict(session=chat, accountable=w.owner, repo="acme/site", number=7, expires_at=now + dt.timedelta(hours=6))
    old = PullRequestWatch.objects.create(**of, outcome=pr_watches.MERGED, over_at=now)
    has_the_chat, got = threading.Event(), {}

    anew = PullRequestWatch(**of)
    save = anew.save

    def once_the_clock_is_there(**kw):
        has_the_chat.set()
        until = time.monotonic() + 20
        while not _held_up() and time.monotonic() < until:
            time.sleep(0.05)
        save(**kw)
    anew.save = once_the_clock_is_there

    def run(name, do):
        try:
            got[name] = do()
        except BaseException as e:  # noqa: BLE001 — carried back to the test's own thread
            got[name] = repr(e)
        finally:
            connections.close_all()

    def told():
        has_the_chat.wait(20)
        return pr_watches._end(old.pk, None, now=now)

    threads = [threading.Thread(target=run, args=a) for a in (
        ("set", lambda: pr_watches._keep(anew).pk), ("told", told))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert got == {"set": old.pk, "told": False}
    assert PullRequestWatch.objects.get().outcome == ""
