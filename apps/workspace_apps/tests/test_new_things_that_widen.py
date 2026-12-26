"""Something NEW that widens an app is judged like a change that does: a delete, an email, a collection
every member reads, a follow-on step, a job, a role's first write to a collection. On every way a version
goes live: a new version, a template update, a workspace's own draft change, a rollback."""
from __future__ import annotations

import copy

import pytest

from apps.workspace_apps import manifest as mf
from apps.workspace_apps import template_diff
from apps.workspace_apps.models import AppInstallation, AppRoleGrant
from tests.fixtures.workspace_apps import BASE, J, _client

pytestmark = pytest.mark.django_db

EMAIL = {"type": "email", "to_field": "contact", "subject_setting": "subject", "body_setting": "body",
         "enabled_setting": "send", "when": {"state": "open"}}


def _manifest(**over):
    m = {
        "key": "tracker", "name": "Tracker", "version": "1",
        "roles": {"lead": {"capability": "members.manage"}, "reader": {"capability": "read"}},
        "settings": {"subject": {"type": "text", "default": "Hi"}, "body": {"type": "longtext", "default": "Hello"},
                     "send": {"type": "bool", "default": True}},
        "collections": {
            "item": {"label": "Item", "read": "member", "fields": {
                "title": {"type": "text", "required": True}, "contact": {"type": "email"},
                "other": {"type": "email"}, "people": {"type": "text"}, "owner": {"type": "email"},
                "state": {"type": "enum", "options": ["open", "done"]},
                "plan": {"type": "ref", "collection": "plan"}}},
            "plan": {"label": "Plan", "read": "lead", "fields": {"title": {"type": "text"}}},
        },
        "actions": {
            "add_item": {"label": "Add item", "role": "member", "op": "create", "collection": "item",
                         "input": ["title", "contact"]},
            "edit_item": {"label": "Edit item", "role": "member", "op": "update", "collection": "item",
                          "input": ["title"], "actor_field": "owner"},
            "drop_item": {"label": "Drop item", "role": "lead", "op": "delete", "collection": "item",
                          "when": {"state": "done"}},
            "tell": {"label": "Tell them", "role": "lead", "op": "update", "collection": "item", "input": ["state"],
                     "params": {"hours": {"type": "number"}}, "effects": [EMAIL]},
            "edit_plan": {"label": "Edit plan", "role": "lead", "op": "update", "collection": "plan", "input": ["title"]},
            "ask": {"label": "Ask", "role": "public", "op": "create", "collection": "item", "input": ["title"],
                    "per_hour": 5},
        },
        "pages": [{"slug": "home", "title": "Home", "code": "function View() { return null }"}],
    }
    m.update(over)
    return m


def _found(mutate, base=None):
    old = base or _manifest()
    new = copy.deepcopy(old)
    mutate(new)
    return template_diff.changes(mf.validate(old), mf.validate(new))


def _add(name, **spec):
    return lambda m: m["actions"].update({name: {"label": "New one", **spec}})


@pytest.mark.parametrize("mutate, expect", [
    (_add("n", role="member", op="delete", collection="item"), "adds “New one”, which lets every member delete Item"),
    (_add("n", role="lead", op="delete", collection="plan"), "which lets workspace admins delete Plan"),
    (_add("n", role="lead", op="update", collection="item", input=["title"], effects=[EMAIL]),
     "adds “New one”, which emails people"),
    (lambda m: m["collections"].update(note={"label": "Note", "fields": {"t": {"type": "text"}}}),
     "adds Note, which every member can read"),
    (lambda m: m["collections"].update(note={"label": "Note", "read": "lead", "read_also": ["reader"],
                                             "fields": {"t": {"type": "text"}}}), "adds Note, which every member can read"),
    # An existing name is no way round it.
    (lambda m: m["actions"]["edit_item"].update(op="delete", input=[]), "lets “Edit item” delete Item"),
    (lambda m: m["actions"]["drop_item"].update(collection="plan", when=None), "lets “Drop item” delete Plan"),
    (lambda m: m["actions"]["drop_item"].pop("when"), "lets “Drop item” delete more"),
    (lambda m: m["actions"]["drop_item"].update(bulk=True), "lets “Drop item” run on many records at once"),
    # Emails: who, and how many.
    (lambda m: m["actions"]["add_item"].update(effects=[EMAIL]), "changes who “Add item” emails"),
    (lambda m: m["actions"]["tell"]["effects"][0].update(to_field="other"), "changes who “Tell them” emails"),
    (lambda m: m["collections"]["item"]["fields"].update(contact={"type": "text"}), "changes who “Tell them” emails"),
    (lambda m: m["actions"]["tell"]["effects"][0].pop("when"), "makes “Tell them” email more freely"),
    (lambda m: m["actions"]["tell"]["effects"][0].update(when={"state": "done"}), "makes “Tell them” email more freely"),
    (lambda m: m["actions"]["tell"]["effects"][0].pop("enabled_setting"), "makes “Tell them” email more freely"),
    (lambda m: m["actions"]["tell"].update(bulk=True), "lets “Tell them” run on many records at once"),
    # Follow-on steps are written as the app, past what the person may write.
    (_add("n", role="member", op="create", collection="item", input=["title"],
          then=[{"op": "create", "collection": "plan", "set": {"title": "x"}}]), "after “New one”, writes to Plan by itself"),
    (lambda m: m["actions"]["edit_item"].update(then=[{"op": "update", "ref": "plan", "set": {"title": "x"}}]),
     "after “Edit item”, writes to Plan by itself"),
    # Who may write, and on whose records.
    (_add("n", role="member", op="update", collection="plan", input=["title"]), "lets every member change Plan"),
    (lambda m: m["actions"]["edit_item"].pop("actor_field"), "changes who can “Edit item”"),
    (lambda m: m["actions"]["edit_item"].update(override_role="lead"), "changes who can “Edit item”"),
    # The public's form, beyond its fields.
    (lambda m: m["actions"]["ask"].update(per_hour=500), "changes what anyone on the public pages can do with “Ask”"),
    (lambda m: m["actions"]["ask"].update(set={"state": "done"}), "changes what anyone on the public pages can do with “Ask”"),
])
def test_a_widening_is_named(mutate, expect):
    found = _found(mutate)
    assert any(expect in f for f in found), found


@pytest.mark.parametrize("mutate", [
    lambda m: m["collections"]["item"]["fields"].update(size={"type": "number"}),
    _add("n", role="member", op="update", collection="item", input=["title"]),  # they could already change items
    _add("n", role="lead", op="create", collection="item", input=["title"]),    # members already could
    lambda m: m["collections"].update(note={"read": "lead", "fields": {"t": {"type": "text"}}}),
    lambda m: m["collections"].update(prefs={"personal": True, "fields": {"t": {"type": "text"}}}),
    lambda m: m["actions"].pop("drop_item"),
    lambda m: m["actions"]["drop_item"].update(label="Remove"),
    lambda m: m["actions"]["tell"].update(label="Tell"),
    lambda m: m["actions"]["ask"].update(per_hour=1),
    lambda m: m["settings"]["body"].update(default="Other words"),
    _add("n", role="member", op="delete", collection="item", enabled=False),  # nobody can run it
])
def test_an_ordinary_change_is_not_flagged(mutate):
    assert _found(mutate) == []


def test_a_stored_manifest_without_the_newer_keys_is_still_compared():
    old = mf.validate(_manifest())
    for a in old["actions"].values():
        for k in ("then", "bulk", "effects", "enabled", "params", "refs"):
            a.pop(k, None)
    new = mf.validate(_manifest())
    assert template_diff.changes(old, new) == ["changes who “Tell them” emails"]


def test_the_order_the_database_keeps_keys_in_is_no_change():
    m = _manifest()
    m["collections"]["item"]["public"] = {"fields": ["title"]}
    m["actions"]["ask"]["set"] = {"state": "open", "people": "x"}
    m["pages"].append({"slug": "list", "title": "List", "audience": "public", "code": "function View() { return null }",
                       "sources": [{"alias": "items", "collection": "item", "order": "title", "limit": 5}]})
    old = mf.validate(m)

    def turned(v):
        return {k: turned(v[k]) for k in reversed(v)} if isinstance(v, dict) else [turned(x) for x in v] \
            if isinstance(v, list) else v

    assert template_diff.changes(old, turned(old)) == []


def test_switching_a_delete_on_is_adding_it():
    off = _manifest()
    off["actions"]["drop_item"]["enabled"] = False
    found = _found(lambda m: m["actions"]["drop_item"].update(enabled=True), off)
    assert found == ["adds “Drop item”, which lets workspace admins delete Item"]


def test_an_unknown_email_limit_is_compared_strictly():
    """A limit added to emails later is judged with no edit here: a higher or missing number is looser."""
    old, new = mf.validate(_manifest()), mf.validate(_manifest())
    old["actions"]["tell"]["effects"][0]["per_day"] = 10
    new["actions"]["tell"]["effects"][0]["per_day"] = 5
    assert template_diff.changes(old, new) == []
    for looser in (50, None):
        new["actions"]["tell"]["effects"][0]["per_day"] = looser
        assert template_diff.changes(old, new) == ["makes “Tell them” email more freely"]


# --- every way a version goes live ---------------------------------------------------------


@pytest.fixture()
def tracker(world):
    r = _client(world["admin"]).post(f"{BASE}/", {"manifest": _manifest()}, content_type=J)
    assert r.status_code == 201, r.content
    inst = AppInstallation.objects.get(workspace_id="dimagi", key="tracker")
    AppRoleGrant.objects.create(installation=inst, user=world["viewer"], role="maintainer", granted_by=world["admin"],
                                level=AppRoleGrant.CONTENT)
    return inst


NEW_DELETE = {"label": "Clear", "role": "member", "op": "delete", "collection": "item"}


def test_a_content_maintainer_cannot_release_a_new_delete_and_an_admin_can(world, tracker):
    m = _manifest(version="2")
    m["actions"]["clear"] = NEW_DELETE
    r = _client(world["viewer"]).post(f"{BASE}/tracker/versions", {"manifest": m}, content_type=J)
    assert r.status_code == 403 and "delete Item" in r.json()["detail"]
    r = _client(world["admin"]).post(f"{BASE}/tracker/versions", {"manifest": m}, content_type=J)
    assert r.status_code in (200, 201), r.content


@pytest.mark.parametrize("op, says", [
    ({"op": "add_action", "key": "x_clear", "action": NEW_DELETE}, "delete Item"),
    ({"op": "add_action", "key": "x_tell", "action": {"label": "Mail", "role": "member", "op": "update",
                                                    "collection": "item", "input": ["title"], "effects": [EMAIL]}}, "emails people"),
    ({"op": "add_collection", "key": "x_note", "collection": {"label": "Note", "fields": {"t": {"type": "text"}}}},
     "every member can read"),
])
def test_a_draft_change_that_widens_is_marked_and_needs_an_admin(world, tracker, op, says):
    c = _client(world["viewer"])
    assert c.post(f"{BASE}/tracker/draft", {}, content_type=J).status_code == 201
    r = c.post(f"{BASE}/tracker/draft/ops", op, content_type=J)
    assert r.status_code < 300, r.content
    risks = c.get(f"{BASE}/tracker/draft").json()["review"]["risks"]
    assert len(risks) == 1 and says in risks[0]["risk"], risks
    r = c.post(f"{BASE}/tracker/draft/publish")
    assert r.status_code == 403 and says in r.json()["detail"]
    assert _client(world["admin"]).post(f"{BASE}/tracker/draft/publish").status_code == 200


def test_removing_a_change_that_held_something_back_needs_an_admin(world, tracker):
    """The live app switches the delete off; a draft that drops that change switches it on again."""
    admin, c = _client(world["admin"]), _client(world["viewer"])
    admin.post(f"{BASE}/tracker/draft", {}, content_type=J)
    admin.post(f"{BASE}/tracker/draft/ops", {"op": "set_action", "action": "drop_item", "enabled": False}, content_type=J)
    assert admin.post(f"{BASE}/tracker/draft/publish").status_code == 200
    d = c.post(f"{BASE}/tracker/draft", {}, content_type=J).json()
    op = d["review"]["changes"][0]["id"]
    assert c.delete(f"{BASE}/tracker/draft/ops/{op}").status_code < 300
    r = c.post(f"{BASE}/tracker/draft/publish")
    assert r.status_code == 403 and "delete Item" in r.json()["detail"]
