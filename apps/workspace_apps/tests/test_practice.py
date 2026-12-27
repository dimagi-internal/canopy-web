"""Practice mode (`practice.py`): the live version on made-up records of one person's own."""
from __future__ import annotations

import copy
import inspect
from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.canopy_sessions import attachment_storage
from apps.workspace_apps import practice
from apps.workspace_apps.models import LIVE, AppEmail, AppFile, AppInstallation, AppPractice, AppRecord, AppRecordEvent
from tests.fixtures.workspace_apps import BASE, J, _act, _client

pytestmark = pytest.mark.django_db
S = f"{BASE}/ledger"

APP = {
    "key": "ledger", "name": "Ledger", "version": "1",
    "roles": {"boss": {"capability": "members.manage"}, "keeper": {"capability": "sessions.operate"}},
    "collections": {
        "note": {"fields": {"body": {"type": "text"}, "scan": {"type": "file", "accept": [".txt"]}}},
        "entry": {"encrypted": True, "read": "keeper", "fields": {"amount": {"type": "number"}}},
    },
    "actions": {
        "add_note": {"collection": "note", "op": "create", "role": "member", "input": ["body", "scan"]},
        "close_note": {"collection": "note", "op": "delete", "role": "boss", "input": []},
        "add_entry": {"collection": "entry", "op": "create", "role": "keeper", "input": ["amount"]},
    },
    "pages": [{"slug": "home", "title": "Home", "code": "function View(){return <Card>one</Card>}"}],
    "fixtures": {"note": [{"body": "made up"}], "entry": [{"amount": 5}]},
}


@pytest.fixture()
def ledger(world):
    r = _client(world["admin"]).post(f"{BASE}/", {"manifest": copy.deepcopy(APP)}, content_type=J)
    assert r.status_code == 201, r.content
    return AppInstallation.objects.get(workspace_id="dimagi", key="ledger")


def _start(client, **body):
    r = client.post(f"{S}/practice", body, content_type=J)
    assert r.status_code == 201, r.content
    return r.json()["id"]


def _bodies(client, p=None):
    r = client.get(f"{S}/query", {"collection": "note", **({"practice": p} if p else {})})
    assert r.status_code == 200, r.content
    return sorted(x.get("body", "") for x in r.json())


def test_a_member_practises_alone_and_nothing_live_changes(world, ledger):
    viewer, editor = _client(world["viewer"]), _client(world["editor"])
    assert _act(editor, "add_note", {"body": "real"}, base=S).status_code == 200
    p = _start(viewer)
    seen = viewer.get(S, {"practice": p}).json()
    assert seen["practice"]["id"] == p and seen["draft"] is None and not seen["needs_key"]
    assert seen["samples"] == {} and seen["page_records"] == {}  # a viewer holds no role that reads `entry`
    assert _bodies(viewer, p) == ["made up"]
    r = viewer.post(f"{S}/actions/add_note?practice={p}", {"input": {"body": "mine"}}, content_type=J)
    assert r.status_code == 200, r.content
    assert _bodies(viewer, p) == ["made up", "mine"] and _bodies(viewer) == ["real"]
    # Theirs alone, and with the roles they hold live; a maintainer holds them all.
    assert editor.get(f"{S}/query", {"collection": "note", "practice": p}).status_code == 404
    note = viewer.get(f"{S}/query", {"collection": "note", "practice": p}).json()[0]["id"]
    r = viewer.post(f"{S}/actions/close_note?practice={p}", {"record": note}, content_type=J)
    assert r.status_code == 403 and "boss" in r.json()["detail"]
    assert "boss" in _client(world["admin"]).get(S, {"practice": _start(_client(world["admin"]))}).json()["my_roles"]
    live = viewer.get(S).json()
    assert live["practice"] is None and live["samples"] is None and live["page_records"] is None and live["may_practice"]
    assert _client(world["outsider"]).post(f"{S}/practice", {}, content_type=J).status_code == 404
    assert viewer.get(S, {"practice": p, "draft": 1}).status_code == 422


def test_an_encrypted_collection_never_comes_to_the_server(world, ledger):
    viewer = _client(world["admin"])
    p = _start(viewer, empty=True)
    assert viewer.get(S, {"practice": p}).json()["page_records"] == {"entry": []}
    p = _start(viewer)
    assert viewer.get(S, {"practice": p}).json()["page_records"] == {"entry": [{"amount": 5}]}
    assert not AppRecord.objects.filter(installation=ledger, collection="entry").exists()
    assert viewer.get(f"{S}/query", {"collection": "entry", "practice": p}).status_code == 409
    for sent in ({"amount": 7}, {"_sealed": "zk1.x", "_uid": "u", "_dk": 1}):
        r = viewer.post(f"{S}/actions/add_entry?practice={p}", {"input": sent}, content_type=J)
        assert r.status_code == 409 and "stay in the browser" in r.json()["detail"]
    r = viewer.post(f"{S}/actions/add_entry/bulk?practice={p}", {"records": [1], "input": {}}, content_type=J)
    assert r.status_code == 409


def test_empty_one_at_a_time_and_all_gone_on_leaving(world, ledger, settings, monkeypatch,
                                                     django_capture_on_commit_callbacks):
    stored, viewer = {}, _client(world["viewer"])
    monkeypatch.setattr(attachment_storage, "is_configured", lambda: True)
    monkeypatch.setattr(attachment_storage, "put", lambda key, body, kind: stored.update({key: body}))
    monkeypatch.setattr(attachment_storage, "delete", lambda key: stored.pop(key))
    first = _start(viewer)
    second = _start(viewer, empty=True)
    assert viewer.get(S, {"practice": first}).status_code == 404  # starting again ended it
    assert _bodies(viewer, second) == [] and viewer.get(S, {"practice": second}).json()["practice"]["empty"]
    r = viewer.post(f"{S}/files?practice={second}", {"collection": "note", "field": "scan",
                                                     "file": SimpleUploadedFile("a.txt", b"hello", "text/plain")})
    assert r.status_code == 201, r.content
    r = viewer.post(f"{S}/actions/add_note?practice={second}", {"input": {"scan": r.json()["id"]}}, content_type=J)
    assert r.status_code == 200, r.content
    assert list(stored.values()) == [b"hello"]
    assert _client(world["editor"]).delete(f"{S}/practice/{second}").status_code == 404
    with django_capture_on_commit_callbacks(execute=True):
        assert viewer.delete(f"{S}/practice/{second}").status_code == 204
    assert not stored
    for model in (AppRecord, AppRecordEvent, AppFile):
        assert not model.objects.filter(installation=ledger).exclude(space=LIVE).exists()
    assert not AppPractice.objects.exists()


def test_it_ends_by_itself(world, ledger):
    viewer = _client(world["viewer"])
    p = _start(viewer)
    AppPractice.objects.filter(pk=p).update(created_at=timezone.now() - timedelta(hours=practice.HOURS, minutes=1))
    assert viewer.get(S, {"practice": p}).status_code == 404
    assert practice.sweep() == 1
    assert not AppRecord.objects.filter(installation=ledger).exists()
    _start(viewer)
    world["viewer"].delete()
    assert not AppPractice.objects.exists() and not AppRecord.objects.filter(installation=ledger).exists()


def test_no_route_a_page_calls_can_mistake_practice_for_live(world, ledger):
    """A page passes `?practice=` on every call. A route that did not know it would run on the live app."""
    from apps.workspace_apps import api

    routes = [f for _, f in inspect.getmembers(api, inspect.isfunction)
              if f.__module__ == api.__name__ and not f.__name__.startswith("_") and "draft" in inspect.signature(f).parameters]
    assert len(routes) > 8 and not [f.__name__ for f in routes if "practice" not in inspect.signature(f).parameters]

    admin = _client(world["admin"])
    p = _start(admin, empty=True)
    many = lambda a, inputs: admin.post(f"{S}/actions/{a}/create-many?practice={p}", {"inputs": inputs}, content_type=J)  # noqa: E731
    r = many("add_note", [{"body": "one"}, {"body": "two"}])
    assert r.status_code == 200, r.content
    assert _bodies(admin, p) == ["one", "two"] and _bodies(admin) == []
    assert many("add_entry", [{"amount": 1}]).status_code == 409
    assert admin.post(f"{S}/links/any/1?practice={p}", {}, content_type=J).status_code == 409
    assert admin.get(f"{S}/tasks?practice={p}").status_code == 409
    assert admin.post(f"{S}/tasks/actions/any?practice={p}", {"input": {}}, content_type=J).status_code == 409


def test_an_email_an_action_sets_off_is_worded_in_practice_and_never_queued(world, hiring, emailing):
    """`emailing` turns every switch on, so practice is the only thing in the way."""
    boss, base = _client(world["admin"]), f"{BASE}/hiring"
    p = boss.post(f"{base}/practice", {}, content_type=J).json()["id"]

    def act(name, **body):
        r = boss.post(f"{base}/actions/{name}?practice={p}", body, content_type=J)
        assert r.status_code == 200, r.content
        return r.json()

    job = act("create_job", input={"title": "Made up", "department": "Engineering", "description": "Made up."})["id"]
    cand = act("add_candidate", input={"job": job, "name": "Made Up", "email": "made@up.test"})
    out = act("reject_and_email", record=cand["id"], input={"rejection_reason": "Other"}, params={})
    assert out["_effects"][0]["status"] == "test copy — not sent" and out["_effects"][0]["subject"]
    assert not AppEmail.objects.exists()
