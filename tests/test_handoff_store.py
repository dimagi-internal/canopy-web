"""A moved chat's packed work is received, checked and served without this process holding
all of it for every part: that filled the web task's memory when many chats moved at once."""
import hashlib
import re

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.canopy_sessions import handoff, handoff_store
from apps.canopy_sessions.models import HandoffArchive, Session, SessionHandoff
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db

#: Every byte value, NUL and invalid UTF-8 included: the database must not treat it as text.
RAW = bytes(range(256)) * 41 + b"\x00\xff\x00"


@pytest.fixture
def h():
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=User.objects.create_user("jj"))
    return SessionHandoff.objects.create(session=Session.objects.create(workspace=ws, title="t"))


def _send(h, data, n=4):
    step = -(-len(data) // n)
    for i in range(n):
        handoff.receive_part(h, part=i, parts=n, data=data[i * step:(i + 1) * step])


def test_the_parts_come_back_byte_for_byte(h, monkeypatch):
    monkeypatch.setattr(handoff_store, "PIECE_BYTES", 1000)
    _send(h, RAW)
    pieces = list(handoff_store.pieces(h.pk))
    assert max(map(len, pieces)) == 1000 and b"".join(pieces) == RAW
    assert handoff_store.size(h.pk) == len(RAW)
    assert handoff_store.sha256(h.pk) == hashlib.sha256(RAW).hexdigest()
    assert bytes(HandoffArchive.objects.get(handoff=h).data) == RAW


def test_part_zero_starts_over(h):
    _send(h, b"an earlier try that broke off")
    _send(h, RAW)
    assert b"".join(handoff_store.pieces(h.pk)) == RAW


def test_a_part_over_the_cap_is_refused_and_not_stored(h, monkeypatch):
    monkeypatch.setattr(handoff, "MAX_ARCHIVE_BYTES", 10)
    handoff.receive_part(h, part=0, parts=2, data=b"12345678")
    with pytest.raises(ValueError, match="cap"):
        handoff.receive_part(h, part=1, parts=2, data=b"90123")
    assert handoff_store.size(h.pk) == 8


def test_nothing_stored_has_no_checksum(h):
    assert handoff_store.sha256(h.pk) == "" and handoff_store.size(h.pk) == 0
    done = handoff.record_capture(h, ok=True, manifest={"sha256": ""}, error="")
    assert done.capture_status == SessionHandoff.FAILED


def test_no_query_reads_or_rewrites_the_whole_archive(h):
    _send(h, RAW)
    with CaptureQueriesContext(connection) as seen:
        _send(h, RAW)
        handoff.record_capture(h, ok=True, manifest={"sha256": hashlib.sha256(RAW).hexdigest()}, error="")
    h.refresh_from_db()
    assert h.capture_status == SessionHandoff.CAPTURED
    sql = [q["sql"] for q in seen.captured_queries if "handoffarchive" in q["sql"].lower()]
    whole = [s for s in sql if re.search(r'SELECT[^()]*"data"[^()]*FROM', s)]
    assert sql and not whole, whole
