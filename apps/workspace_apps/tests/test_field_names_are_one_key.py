"""A record field's name is one key of the record's data, never a lookup path: a NEW field may not
hold `__`, and a field an app already declared reads its stored name literally."""
from __future__ import annotations

import copy

import pytest

from apps.workspace_apps import services
from apps.workspace_apps.models import AppInstallation, AppRecord

pytestmark = pytest.mark.django_db

from tests.fixtures.workspace_apps import BASE, J, _client  # noqa: E402,F401

APP = {"key": "visitors", "name": "Visitor log", "version": "1",
       "collections": {"visit": {"fields": {"who": {"type": "text", "required": True},
                                            "note": {"type": "text"}}}},
       "actions": {"log": {"role": "member", "op": "create", "collection": "visit", "input": ["who"]}},
       "pages": [{"slug": "log", "code": "function View({data}){return <Table rows={data.v} columns={[]}/>}",
                  "sources": [{"alias": "v", "collection": "visit"}]}]}


def _with_field(m, name, version):
    m = copy.deepcopy(m)
    m["version"] = version
    m["collections"]["visit"]["fields"][name] = {"type": "text"}
    return m


def _install(world, m=APP):
    return _client(world["admin"]).post(f"{BASE}/", {"manifest": m}, content_type=J)


def _grandfather(name):
    """As if the app were published before the rule: its stored versions already declare `name`."""
    inst = AppInstallation.objects.get(workspace_id="dimagi", key="visitors")
    for tv in inst.template.versions.all():
        tv.manifest["collections"]["visit"]["fields"][name] = {"type": "text", "required": False}
        tv.save(update_fields=["manifest"])
    inst.manifest["collections"]["visit"]["fields"][name] = {"type": "text", "required": False}
    inst.save(update_fields=["manifest"])
    return inst


def test_installing_an_app_with_a_double_underscore_field_is_refused(world):
    r = _install(world, _with_field(APP, "note__regex", "1"))
    assert r.status_code == 422, r.content
    assert "note__regex" in r.content.decode()
    assert not AppInstallation.objects.filter(workspace_id="dimagi", key="visitors").exists()


def test_a_release_may_keep_an_existing_double_underscore_field_but_not_add_one(world):
    assert _install(world).status_code == 201
    _grandfather("old__name")
    admin = _client(world["admin"])
    kept = admin.post(f"{BASE}/visitors/versions", {"manifest": _with_field(APP, "old__name", "2")}, content_type=J)
    assert kept.status_code in (200, 201), kept.content
    added = admin.post(f"{BASE}/visitors/versions",
                       {"manifest": _with_field(_with_field(APP, "old__name", "3"), "new__regex", "3")},
                       content_type=J)
    assert added.status_code == 422, added.content
    assert "new__regex" in added.content.decode()


def test_a_draft_change_may_not_add_a_double_underscore_field(world, hiring):
    admin = _client(world["admin"])
    assert admin.post(f"{BASE}/hiring/draft", {}, content_type=J).status_code == 201
    bad = admin.post(f"{BASE}/hiring/draft/ops", {"op": "add_field", "collection": "application",
                                                  "key": "x__regex", "field": {"type": "text"}}, content_type=J)
    assert bad.status_code in (400, 409, 422), bad.content
    assert "__" in bad.content.decode()
    ok = admin.post(f"{BASE}/hiring/draft/ops", {"op": "add_field", "collection": "application",
                                                 "key": "x_source", "field": {"type": "text"}}, content_type=J)
    assert ok.status_code in (200, 201), ok.content


def test_an_existing_double_underscore_field_is_matched_and_ordered_as_one_key(world):
    assert _install(world).status_code == 201
    inst = _grandfather("note__startswith")
    for who, note, odd in (("Ada", "abc", "zzz"), ("Bea", "xyz", "aaa")):
        AppRecord.objects.create(installation=inst, space=services.LIVE, collection="visit",
                                 data={"who": who, "note": note, "note__startswith": odd})

    def who(**kw):
        return [r["who"] for r in services.query(inst, roles={"member", "admin"}, collection="visit", **kw)]

    # The stored name is a key, not `note` + a `startswith` lookup on it.
    assert who(where={"note__startswith": "a"}) == []
    assert who(where={"note__startswith": "zzz"}) == ["Ada"]
    assert who(where={"note__startswith": ["aaa", "zzz"]}, order="who") == ["Ada", "Bea"]
    assert who(order="note__startswith") == ["Bea", "Ada"]
    # An ordinary field matches as it always has.
    assert who(where={"note": "xyz"}) == ["Bea"]
