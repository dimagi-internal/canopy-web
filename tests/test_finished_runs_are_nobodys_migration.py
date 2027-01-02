"""0106: a run the settle had handed to a person is its agent's own again; one handed over on purpose stays. Goes once it is deployed."""
import importlib

import pytest
from django.apps import apps

from apps.canopy_sessions.models import Session, SessionOwnershipEvent
from apps.harness.models import Turn

from .fixtures.session_ownership import w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w


def _handed(w, *systems, status=Session.ACTIVE):
    s = Session.objects.create(workspace=w["ws"], agent=w["hal"], owner_agent=w["hal"], title="nightly", status=status,
                               ownership="handoff", handoff_to=w["jj"], handoff_reason="Which one?")
    for system in systems:
        SessionOwnershipEvent.objects.create(session=s, workspace=w["ws"], kind="hand_off", to_ownership="handoff",
                                             system=system)
    return s


def test_only_what_the_settle_handed_over_goes_back(w):
    settled, meant, later_meant = _handed(w, "settle"), _handed(w, ""), _handed(w, "settle", "")
    closed = _handed(w, "settle", status=Session.ARCHIVED)
    written_in = _handed(w, "settle")
    Turn.objects.create(chat_session=written_in, origin="canopy_web_chat", prompt="A", initiator_kind="user",
                        initiator_user=w["jj"], idempotency_key="theirs")
    importlib.import_module("apps.canopy_sessions.migrations.0106_finished_runs_are_nobodys").take_back(apps, None)
    for s in (settled, meant, later_meant, closed, written_in):
        s.refresh_from_db()
    assert (settled.ownership, settled.handoff_to, settled.handoff_reason) == ("own", None, "")
    assert settled.ownership_events.last().kind == "hand_back"
    assert {s.ownership for s in (meant, later_meant, closed, written_in)} == {"handoff"}
