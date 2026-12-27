"""A whole new version tried as a draft, then published exactly as tried; and removing an unused store app."""
from __future__ import annotations

import copy

import pytest

from apps.workspace_apps import ai, services, template_diff
from apps.workspace_apps import manifest as mf
from apps.workspace_apps.models import (
    LIVE,
    AppAiCall,
    AppInstallation,
    AppRecord,
    AppRoleGrant,
    AppTemplate,
    AppTemplateVersion,
    AppVersion,
)
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.accounts import user_with_password as _user
from tests.fixtures.workspace_apps import BASE, J, _act, _client

pytestmark = pytest.mark.django_db
S = f"{BASE}/sales"
STORE = "/api/workspace-app-store/dimagi"

APP = {
    "key": "sales", "name": "Sales", "version": "1",
    "collections": {"note": {"fields": {"body": {"type": "text"}}}},
    "actions": {"add_note": {"collection": "note", "op": "create", "role": "member", "input": ["body"]}},
    "pages": [{"slug": "home", "title": "Home", "code": "function View(){return <Card>one</Card>}"}],
    "fixtures": {"note": [{"body": "made up"}]},
    "scenarios": [{"name": "adds a note", "steps": [
        {"act": "add_note", "input": {"body": "x"}}, {"expect": {"collection": "note", "where": {"body": "x"}}}]}],
}
SF = [{"provider": "salesforce", "as": "viewer", "reads": [{"method": "GET", "path": "query"}], "writes": []}]


def _version(version, **changes):
    m = copy.deepcopy(APP)
    m["version"] = version
    m["pages"][0]["code"] = f"function View(){{return <Card>{version}</Card>}}"
    m.update(changes)
    return m


@pytest.fixture()
def sales(world):
    r = _client(world["admin"]).post(f"{BASE}/", {"manifest": APP}, content_type=J)
    assert r.status_code == 201, r.content
    return AppInstallation.objects.get(workspace_id="dimagi", key="sales")


def _try(client, m, **extra):
    return client.post(f"{S}/draft", {"manifest": m, **extra}, content_type=J)


def _publish(client, digest=None):
    return client.post(f"{S}/draft/publish" + (f"?digest={digest}" if digest else ""))


def test_a_version_is_tried_on_made_up_data_and_published_exactly_as_tried(world, sales):
    admin = _client(world["admin"])
    assert _act(admin, "add_note", {"body": "real"}, base=S).status_code == 200
    r = _try(admin, _version("2", name="Sales two"))
    assert r.status_code == 201, r.content
    d = r.json()
    assert d["origin"] == "release" and d["template_version"] == "2" and d["review"]["checks"]["ok"]
    # Its test copy holds the made-up records only, and draws the new page.
    rows = admin.get(f"{S}/query", {"collection": "note", "draft": d["id"]}).json()
    assert [x["body"] for x in rows] == ["made up"]
    tried = admin.get(f"{S}?draft={d['id']}").json()
    assert "<Card>2</Card>" in tried["pages"][0]["code"]
    # Meanwhile nothing else sees it: the live app, the store and updates stay on version 1.
    live = admin.get(S).json()
    assert "<Card>one</Card>" in live["pages"][0]["code"] and live["upgrade_available"] is None
    detail = admin.get(f"{STORE}/detail", {"template": "dimagi/sales"}).json()
    assert detail["version"] == "1" and detail["name"] == "Sales" and [v["version"] for v in detail["versions"]] == ["1"]
    assert next(a for a in admin.get(f"{STORE}/").json() if a["key"] == "dimagi/sales")["version"] == "1"

    r = _publish(admin, d["digest"])
    assert r.status_code == 200, r.content
    sales.refresh_from_db()
    assert sales.live_id == d["id"] and sales.manifest == tried["manifest"] and sales.name == "Sales two"
    assert not sales.live.template_version.pending
    assert admin.get(f"{STORE}/detail", {"template": "dimagi/sales"}).json()["version"] == "2"
    assert [x.data["body"] for x in AppRecord.objects.filter(installation=sales)] == ["real"]
    assert admin.post(f"{S}/rollback", {"number": 1}, content_type=J).status_code == 200


def test_only_the_draft_that_was_tried_can_be_published(world, sales):
    admin = _client(world["admin"])
    first = _try(admin, _version("2")).json()
    # Sent again: a NEW draft, with its own test copy, under the same version string.
    second = _try(admin, _version("2", description="changed")).json()
    assert second["id"] != first["id"] and second["digest"] != first["digest"]
    assert admin.get(f"{S}?draft={first['id']}").status_code == 404
    assert not AppRecord.objects.filter(space=f"draft-{first['id']}").exists()
    r = _publish(admin)
    assert r.status_code == 409 and "digest" in r.json()["detail"]
    r = _publish(admin, first["digest"])
    assert r.status_code == 409 and "changed after you opened it" in r.json()["detail"]
    # A change added to the draft after it was looked at counts too.
    op = {"op": "add_field", "collection": "note", "key": "x_mood", "field": {"type": "text", "label": "Mood"}}
    r = admin.post(f"{S}/draft/ops", op, content_type=J)
    assert r.status_code == 201, r.content
    assert _publish(admin, second["digest"]).status_code == 409
    assert _publish(admin, r.json()["digest"]).status_code == 200
    sales.refresh_from_db()
    assert sales.manifest["description"] == "changed" and "x_mood" in sales.manifest["collections"]["note"]["fields"]


def test_what_it_reaches_is_shown_and_needs_someone_who_may_widen(world, sales):
    molly = _user("molly")
    WorkspaceMembership.objects.create(user=molly, workspace=world["ws"], role=WorkspaceMembership.VIEWER)
    AppRoleGrant.objects.create(installation=sales, user=molly, role="maintainer", granted_by=world["admin"])
    c = _client(molly)
    d = _try(c, _version("2", connections=SF)).json()  # trying it is hers; it reaches nothing
    assert any("Salesforce" in x for x in d["review"]["template_change"]["risks"])
    r = _publish(c, d["digest"])
    assert r.status_code == 403 and "Salesforce" in r.json()["detail"]
    assert _publish(_client(world["admin"]), d["digest"]).status_code == 200
    sales.refresh_from_db()
    assert sales.live.published_under == "admin" and sales.live.reach_changes


def test_discarding_or_uninstalling_leaves_nothing_of_it(world, sales):
    admin = _client(world["admin"])
    d = _try(admin, _version("2")).json()
    assert admin.delete(f"{S}/draft").status_code == 204
    assert not AppVersion.objects.filter(pk=d["id"]).exists()
    assert not AppTemplateVersion.objects.filter(template=sales.template, version="2").exists()
    assert _try(admin, _version("2")).status_code == 201  # the version string is free again
    assert admin.delete(S).status_code == 204
    assert [v.version for v in AppTemplateVersion.objects.filter(template_id=sales.template_id)] == ["1"]


def test_a_failing_check_is_shown_not_published_and_a_bad_manifest_keeps_the_open_draft(world, sales):
    admin = _client(world["admin"])
    bad = _version("2")
    bad["scenarios"][0]["steps"][1]["expect"]["count"] = 5
    d = _try(admin, bad).json()
    assert d["review"]["checks"]["ok"] is False
    r = _publish(admin, d["digest"])
    assert r.status_code == 409 and "adds a note" in r.json()["detail"]
    r = _try(admin, _version("3", pages=[]))
    assert r.status_code == 422, r.content
    assert services.open_draft(sales).pk == d["id"]


def test_what_cannot_be_tried(world, sales, hiring):
    admin = _client(world["admin"])
    assert _try(admin, _version("1")).status_code == 409  # that version is out
    assert _try(admin, _version("2", key="other")).status_code == 422
    assert _try(admin, _version("2"), upgrade=True).status_code == 422
    assert admin.post(f"{S}/draft", {"files": []}, content_type=J).status_code == 422
    assert _try(_client(world["viewer"]), _version("2")).status_code == 403
    # An open draft of the workspace's own changes is never thrown away for it.
    assert admin.post(f"{S}/draft", {}, content_type=J).status_code == 201
    r = _try(admin, _version("2"))
    assert r.status_code == 409 and "its own changes" in r.json()["detail"]
    m = {**services.bundled_manifest("hiring"), "version": "99"}
    r = admin.post(f"{BASE}/hiring/draft", {"manifest": m}, content_type=J)
    assert r.status_code == 409 and "canopy's own template" in r.json()["detail"]


def test_changes_that_no_longer_fit_are_listed_to_remove(world, sales):
    admin = _client(world["admin"])
    admin.post(f"{S}/draft", {}, content_type=J)
    op = {"op": "add_field", "collection": "note", "key": "x_mood", "field": {"type": "text", "label": "Mood"}}
    assert admin.post(f"{S}/draft/ops", op, content_type=J).status_code == 201
    assert admin.post(f"{S}/draft/publish", content_type=J).status_code == 200  # an edit needs no digest
    m = _version("2", collections={"memo": {"fields": {"body": {"type": "text"}}}}, fixtures={}, scenarios=[],
                 actions={"add_note": {"collection": "memo", "op": "create", "role": "member", "input": ["body"]}})
    d = _try(admin, m).json()
    (q,) = d["review"]["quarantine"]
    assert _publish(admin, d["digest"]).status_code == 409
    d = admin.delete(f"{S}/draft/ops/{q['id']}").json()
    assert _publish(admin, d["digest"]).status_code == 200


def test_a_test_copy_never_asks_the_real_model(world, sales, monkeypatch):
    def called(*a, **k):
        raise AssertionError("the model was called")
    monkeypatch.setattr(ai, "_post", called)
    admin = _client(world["admin"])
    made_up = {"ai": [
        {"feature": "look", "answer": {"tool_use": {"name": "find", "input": {"q": "x"}}}},
        {"feature": "look", "answer": {"text": "found it"}},
        {"contains": "renewal", "answer": {"json": {"month": "May"}}}]}
    d = _try(admin, _version("2", ai={"purpose": "Summarizes notes."}, samples=made_up)).json()

    def ask(text, status=200, **more):
        messages = text if isinstance(text, list) else [{"role": "user", "content": text}]
        r = admin.post(f"{S}/ai/complete?draft={d['id']}", {"messages": messages, **more}, content_type=J)
        assert r.status_code == status, r.content
        return r.json()

    assert "samples.ai" in ask("hi", 409, feature="other")["detail"]
    assert ask("about the renewal", json_schema={"type": "object"})["json"] == {"month": "May"}
    ask("hi", 422, model="gemini-x")  # checked as a live request is
    first = ask("hi", feature="look", tools=[{"name": "find"}])
    assert first["stop_reason"] == "tool_use" and first["content"][0]["name"] == "find"
    said = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": first["content"]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "sample", "content": "1"}]}]
    assert ask(said, feature="look", tools=[{"name": "find"}])["text"] == "found it"
    assert not AppAiCall.objects.exists()


def test_a_test_copys_pages_are_given_the_declared_samples_and_live_ones_are_not(world, sales):
    admin = _client(world["admin"])
    made_up = {"connections": [{"provider": "salesforce", "method": "get", "path": "query",
                                "query": {"q": "*FROM Contact*"}, "answer": {"body": {"records": []}}}]}
    d = _try(admin, _version("2", connections=SF, samples=made_up)).json()
    got = admin.get(f"{S}?draft={d['id']}").json()["samples"]
    assert got["connections"][0]["method"] == "GET" and got["connections"][0]["answer"]["status"] == 200
    assert _publish(admin, d["digest"]).status_code == 200
    assert admin.get(S).json()["samples"] is None


SAMPLE = {"provider": "salesforce", "method": "GET", "path": "query", "answer": {"body": 1}}


@pytest.mark.parametrize("samples, why", [
    ({"pages": []}, "takes ai, connections, tasks"),
    ({"connections": [{**SAMPLE, "path": "sobjects/Contact/1"}]}, "not a call this app declares"),
    ({"connections": [{**SAMPLE, "provider": "google"}]}, "not a call this app declares"),
    ({"connections": [{**SAMPLE, "refuse": "no"}]}, "one of them"),
    ({"connections": [{**SAMPLE, "answer": {"status": "ok"}}]}, "HTTP status"),
    ({"connections": [{**SAMPLE, "query": {"q": 1}}]}, "any text"),
    ({"ai": [{"answer": {"text": "x"}}]}, "does not declare `ai`"),
    ({"ai": [{"answer": {"text": "x", "json": 1}}]}, "one of text, json or tool_use"),
    ({"tasks": [{"title": "x"}]}, "does not declare `tasks`"),
    ({"tasks": [{"due": "2026-01-01"}]}, "needs a title"),
])
def test_samples_are_checked(samples, why):
    with pytest.raises(ValueError, match=why):
        mf.validate(_version("2", connections=SF, samples=samples))


def test_samples_cover_what_a_declared_call_covers_and_change_no_access():
    google = [{"provider": "google", "as": "viewer", "reads": [{"method": "GET", "path": "files/*"}], "writes": []}]
    base = mf.validate(_version("2", connections=SF + google))
    assert "samples" not in base
    m = mf.validate(_version("2", connections=SF + google, samples={"connections": [
        SAMPLE, {**SAMPLE, "path": "query/01g-2000"}, {**SAMPLE, "method": "POST", "path": "composite/batch"},
        {**SAMPLE, "provider": "google", "path": "files/abc"}]}))
    assert len(m["samples"]["connections"]) == 4 and mf.validate(m)["samples"] == m["samples"]
    assert template_diff.changes(base, m) == []


# --- removing an app nobody has installed ----------------------------------------------------


def _remove(client, template="dimagi/sales", confirm="dimagi/sales"):
    return client.delete(f"{STORE}/detail?template={template}&confirm={confirm}")


def test_an_unused_app_of_ours_can_be_removed_and_nothing_else(world, sales, hiring):
    admin = _client(world["admin"])
    detail = admin.get(f"{STORE}/detail", {"template": "dimagi/sales"}).json()
    assert detail["own"] and detail["installed"]
    r = _remove(admin)
    assert r.status_code == 409 and "Uninstall it first" in r.json()["detail"]
    assert AppRecord.objects.filter(installation=hiring, space=LIVE).count() == 0
    assert admin.delete(S).status_code == 204
    assert _remove(_client(world["editor"])).status_code == 403
    assert _remove(_client(world["outsider"])).status_code == 404
    assert _remove(admin, confirm="sales").status_code == 422
    assert _remove(admin, template="hiring", confirm="hiring").status_code == 409  # canopy's own
    assert _remove(admin, template="nobody/x", confirm="nobody/x").status_code == 404
    assert AppTemplate.objects.filter(key="dimagi/sales").exists()
    assert _remove(admin).status_code == 204
    assert not AppTemplate.objects.filter(key="dimagi/sales").exists()
    # The key is free again.
    assert admin.post(f"{BASE}/", {"manifest": APP}, content_type=J).status_code == 201


def test_a_long_note_is_refused_and_the_draft_already_open_stays(world, sales):
    admin = _client(world["admin"])
    first = _try(admin, _version("2")).json()
    r = admin.post(f"{S}/draft", {"manifest": _version("3"), "note": "a" * 301}, content_type=J)
    assert r.status_code == 422 and "at most 300" in r.json()["detail"]
    assert services.open_draft(sales).pk == first["id"]
    assert admin.get(f"{S}/query", {"collection": "note", "draft": first["id"]}).json()[0]["body"] == "made up"
