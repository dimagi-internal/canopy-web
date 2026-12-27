"""Many new records in one call: all or none, each one checked and recorded as if created alone."""
from __future__ import annotations

import json

import pytest

from apps.workspace_apps.models import LIVE, AppInstallation, AppRecord, AppRecordEvent
from tests.fixtures.workspace_apps import BASE, J, _client

pytestmark = pytest.mark.django_db

APP = {
    "key": "stock", "name": "Stock", "version": "1",
    "settings": {"hi": {"type": "text", "label": "Hi", "default": "Hi"},
                 "hello": {"type": "text", "label": "Hello", "default": "Hello"}},
    "roles": {"keeper": {"description": "Keeps the stock"}},
    "collections": {
        "item": {"read": "member", "public": {"fields": ["name"]}, "fields": {
            "name": {"type": "text", "required": True}, "size": {"type": "number", "max": 10},
            "kind": {"type": "text", "default": "plain"}, "mail": {"type": "email"}}},
        "mine": {"read": "member", "personal": True, "key": "name",
                 "fields": {"name": {"type": "text", "required": True}, "size": {"type": "number"}}},
    },
    "actions": {
        "add": {"role": "member", "op": "create", "collection": "item", "input": ["name", "size"]},
        "stock_up": {"role": "keeper", "op": "create", "collection": "item", "input": ["name"]},
        "tell": {"role": "member", "op": "create", "collection": "item", "input": ["name", "mail"],
                 "effects": [{"type": "email", "to_field": "mail", "subject_setting": "hi", "body_setting": "hello"}]},
        "ask": {"role": "public", "op": "create", "collection": "item", "input": ["name"]},
        "edit": {"role": "member", "op": "update", "collection": "item", "input": ["size"], "bulk": True},
        "put": {"role": "member", "op": "create", "collection": "mine", "input": ["name", "size"]},
    },
    "pages": [{"slug": "home", "title": "Home", "audience": "member", "code": "function View() { return <div/>; }"}],
}


@pytest.fixture()
def stock(world):
    r = _client(world["admin"]).post("/api/workspace-apps/dimagi/", {"manifest": APP}, content_type=J)
    assert r.status_code == 201, r.content
    return AppInstallation.objects.get(workspace_id="dimagi", key="stock")


def _make(client, action, inputs, **body):
    return client.post(f"{BASE}/stock/actions/{action}/create-many", json.dumps({"inputs": inputs, **body}), content_type=J)


def test_each_row_is_a_create_of_its_own(stock, world):
    r = _make(_client(world["viewer"]), "add", [{"name": "a", "size": "2"}, {"name": "b"}])
    assert r.status_code == 200, r.content
    assert [(x["name"], x.get("size"), x["kind"]) for x in r.json()] == [("a", 2, "plain"), ("b", None, "plain")]
    events = AppRecordEvent.objects.filter(installation=stock, action="add").order_by("id")
    assert [(e.record_id, e.op, e.actor) for e in events] == [(x["id"], "create", world["viewer"]) for x in r.json()]


@pytest.mark.parametrize("bad, says", [
    ({"size": 1}, "row 2: required"), ({"name": "b", "size": 11}, "row 2: "), ({"name": "b", "kind": "x"}, "row 2: 'add' does not take"),
])
def test_one_refused_row_saves_nothing(stock, world, bad, says):
    r = _make(_client(world["viewer"]), "add", [{"name": "a"}, bad, {"name": "c"}])
    assert r.status_code == 422 and says in r.json()["detail"] and "Nothing was saved" in r.json()["detail"]
    assert not AppRecord.objects.filter(installation=stock, space=LIVE).exists()
    assert not AppRecordEvent.objects.filter(installation=stock, op="create").exists()


@pytest.mark.parametrize("action, status", [("stock_up", 403), ("tell", 409), ("ask", 409), ("edit", 409), ("nope", 404)])
def test_what_it_refuses(stock, world, action, status):
    assert _make(_client(world["viewer"]), action, [{"name": "a"}]).status_code == status
    assert not AppRecord.objects.filter(installation=stock, space=LIVE).exists()


def test_who_and_how_many(stock, world):
    assert _make(_client(world["outsider"]), "add", [{"name": "a"}]).status_code in (403, 404)
    c = _client(world["viewer"])
    assert _make(c, "add", []).status_code == 422
    assert _make(c, "add", [{"name": "a"}] * 201).status_code == 422
    assert _make(c, "add", [{"name": "a"}] * 200).status_code == 200
    assert AppRecord.objects.filter(installation=stock, space=LIVE).count() == 200


def test_a_personal_collection_keeps_one_record_per_key(stock, world):
    r = _make(_client(world["viewer"]), "put", [{"name": "a", "size": 1}, {"name": "b"}, {"name": "a", "size": 2}])
    assert r.status_code == 200, r.content
    rows = AppRecord.objects.filter(installation=stock, collection="mine").order_by("id")
    assert [(x.data["name"], x.data.get("size")) for x in rows] == [("a", 2), ("b", None)]
