"""Checking a manifest: a whole release, undone."""
from __future__ import annotations

import copy

import pytest

from apps.workspace_apps import manifest as mf
from apps.workspace_apps import services
from apps.workspace_apps.models import AppBundleBlob, AppInstallation, AppRecord, AppTemplate, AppVersion
from tests.fixtures.workspace_apps import J, _client

pytestmark = pytest.mark.django_db

URL = "/api/workspace-app-checks/dimagi"
APP = {
    "key": "notes", "name": "Notes", "version": "1",
    "collections": {"note": {"fields": {"body": {"type": "text", "required": True}}}},
    "actions": {"add": {"role": "member", "op": "create", "collection": "note", "input": ["body"]}},
    "pages": [{"slug": "home", "title": "Home", "code": "function View(){return null}"},
              {"slug": "web", "title": "Web", "kind": "bundle", "entry": "index.html"}],
    "scenarios": [{"name": "add one", "steps": [{"act": "add", "input": {"body": "x"}}]}],
}
FILES = [{"path": "index.html", "text": "<html></html>"}]


def _with(**change) -> dict:
    return {**copy.deepcopy(APP), **change}


def _check(user, manifest, files=FILES):
    return _client(user).post(URL, {"manifest": manifest, "files": files}, content_type=J)


def _kept() -> list[int]:
    return [m.objects.count() for m in (AppInstallation, AppVersion, AppTemplate, AppBundleBlob, AppRecord)]


def test_a_new_app_is_checked_whole_and_nothing_is_kept(world):
    services.sync_bundled()
    before = _kept()
    r = _check(world["admin"], APP)
    assert r.status_code == 200, r.content
    out = r.json()
    assert out["ok"] and not out["installed"] and out["problem"] == "" and out["ignored"] == []
    assert out["scenarios"] == [{"name": "add one", "ok": True, "error": ""}]
    assert [(p["slug"], p["kind"]) for p in out["pages"]] == [("home", "jsx"), ("web", "bundle")]
    assert _kept() == before


def test_an_installed_app_is_judged_against_the_live_one_even_with_a_draft_open(world):
    admin = _client(world["admin"])
    assert admin.post("/api/workspace-apps/dimagi/", {"manifest": APP, "files": FILES}, content_type=J).status_code == 201
    assert admin.post("/api/workspace-apps/dimagi/notes/draft", {}, content_type=J).status_code == 201
    before = _kept()
    wider = _with(version="2", roles={"editor": {"capability": "content.write"}})
    out = _check(world["admin"], wider, None).json()
    assert out["ok"] and out["installed"] and out["live_version"] == "1" and out["draft_open"]
    assert out["needs_approval"] == ["adds the role 'editor', held by every editor"]
    assert _kept() == before and services.open_draft(AppInstallation.objects.get(key="notes"))
    taken = _check(world["admin"], APP, None).json()
    assert not taken["ok"] and "version '1' of this app already exists" in taken["problem"]


def test_a_refusal_and_a_failed_scenario_say_why(world):
    bad = _check(world["admin"], _with(pages=[{"slug": "home", "code": "nothing"}])).json()
    assert not bad["ok"] and "pages[0].code" in bad["problem"]
    fails = _check(world["admin"], _with(scenarios=[{"name": "empty", "steps": [{"act": "add", "input": {}}]}])).json()
    assert not fails["ok"] and fails["scenarios"][0]["error"] and "checks failed: " in fails["problem"]


def test_only_whoever_could_publish_it_may_check_it(world):
    assert _check(world["editor"], APP).status_code == 403
    assert _check(world["outsider"], APP).status_code == 404


def test_an_app_can_be_installed_switched_off(world):
    r = _client(world["admin"]).post("/api/workspace-apps/dimagi/", {"manifest": APP, "files": FILES, "enabled": False},
                                     content_type=J)
    assert r.status_code == 201 and r.json()["enabled"] is False
    assert _client(world["editor"]).get("/api/workspace-apps/dimagi/").json() == []


def test_what_canopy_ignores_is_named(world):
    m = _with(conections=[{}], layout="wide")
    m["pages"][0] |= {"titel": "Home", "layout": "page", "nav": True}
    assert sorted(_check(world["admin"], m).json()["ignored"]) == ["conections", "layout", "pages[0].titel"]
    hiring = services.bundled_manifest("hiring")
    assert mf.ignored(hiring, mf.validate(hiring)) == []
