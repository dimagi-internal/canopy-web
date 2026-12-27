"""An action's `offered`: a link holder picks one of the choices the record holds, and the server is what checks it."""
from __future__ import annotations

import copy

import pytest
from django.test import Client

from apps.workspace_apps import manifest as mf
from apps.workspace_apps import services, template_diff
from apps.workspace_apps.models import AppRecord
from tests.fixtures.workspace_apps import BASE, J, PUB, _act, _client, _job

SLOTS = "2026-11-04 9:00\n2026-11-04 15:00 (Nairobi)\n\n2026-11-05T11:30"


@pytest.mark.parametrize("picked, ok", [
    (["2026-11-04", "09:00"], True), (["2026-11-04", "15:00"], True), (["2026-11-05", "11:30"], True),
    (["2026-11-05", "15:00"], False), (["2026-11-04", "03:00"], False), (["2026-11-04", ""], False),
    (["2026-11-04", None], False), (["2026-11-04"], True),
])
def test_a_pick_is_a_whole_line_of_the_list(picked, ok):
    assert services.is_offered(SLOTS, picked) is ok


def test_nothing_offered_is_nothing_to_pick():
    assert not services.is_offered("", ["2026-11-04", "09:00"]) and not services.is_offered(None, ["2026-11-04"])


@pytest.mark.django_db
def test_a_candidate_cannot_book_a_time_nobody_offered(world, hiring):
    editor = _client(world["editor"])
    job = _job(editor)
    cand = _act(editor, "add_candidate", {"job": job, "name": "Test Person", "email": "test@applicants.dev"}).json()["id"]
    iv = _act(editor, "request_availability", {"application": cand, "job": job, "kind": "Phone screen", "duration": 30,
                                               "slot_options": SLOTS}).json()["id"]
    pick = f"{PUB}/link/{editor.post(f'{BASE}/hiring/links/schedule/{iv}').json()['token']}/actions/pick_slot"
    for wrong in ({"date": "2026-11-04", "time": "03:00"}, {"date": "2026-11-05", "time": "15:00"}, {"date": "2026-11-04"},
                  {"time": "15:00"}, {}):
        r = Client().post(pick, {"input": wrong}, content_type=J)
        assert r.status_code == 422, (wrong, r.content)
    assert "not one of the choices offered" in r.json()["detail"]
    assert AppRecord.objects.get(pk=iv).data["status"] == "Requested"
    assert Client().post(pick, {"input": {"date": "2026-11-04", "time": "15:00"}}, content_type=J).status_code == 200
    assert AppRecord.objects.get(pk=iv).data["time"] == "15:00"


APP = {
    "key": "slots", "name": "Slots",
    "collections": {"visit": {"fields": {"choices": {"type": "longtext"}, "day": {"type": "date"}, "n": {"type": "number"}}}},
    "links": {"pick": {"label": "Pick", "collection": "visit", "page": "pick", "fields": ["choices"], "actions": ["take"]}},
    "actions": {"take": {"role": "link", "link": "pick", "op": "update", "collection": "visit", "input": ["day"],
                         "offered": {"field": "choices", "inputs": ["day"]}}},
    "pages": [{"slug": "pick", "title": "Pick", "audience": "link", "code": "function View(){return null}"}],
}


def _with(**action) -> dict:
    m = copy.deepcopy(APP)
    m["actions"]["take"].update(action)
    return m


@pytest.mark.parametrize("action, why", [
    ({"offered": "choices"}, "must be {field, inputs}"),
    ({"offered": {"field": "day", "inputs": ["day"]}}, "longtext field"),
    ({"offered": {"field": "choices", "inputs": []}}, "text or date inputs"),
    ({"offered": {"field": "choices", "inputs": ["n"]}, "input": ["day", "n"]}, "text or date inputs"),
    ({"input": ["day", "choices"]}, "also an input"),
])
def test_a_wrong_declaration_is_refused_naming_why(action, why):
    with pytest.raises(ValueError, match=why):
        mf.validate(_with(**action))


def test_dropping_the_check_is_a_change_an_admin_must_see_and_adding_it_is_not():
    checked, loose = mf.validate(APP), mf.validate(_with(offered=None))
    assert any("can do with" in c for c in template_diff.changes(checked, loose))
    assert template_diff.changes(loose, checked) == []
