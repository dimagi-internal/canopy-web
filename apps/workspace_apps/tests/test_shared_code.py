"""An app's shared code: one string its JSX pages use by name, declared, delivered and reviewed with the app."""
from __future__ import annotations

import copy

import pytest
from django.test import Client

from apps.workspace_apps import manifest as mf
from apps.workspace_apps import template_diff
from tests.fixtures.workspace_apps import J, _client

VIEW = "function View(){return <Tag/>}"
APP = {
    "key": "notes", "name": "Notes", "shared": "function Tag(){return <Badge>t</Badge>}",
    "collections": {"note": {"fields": {"body": {"type": "text"}}}},
    "pages": [{"slug": "home", "title": "Home", "code": VIEW},
              {"slug": "about", "title": "About", "audience": "public", "code": VIEW}],
}


def _with(**change) -> dict:
    return {**copy.deepcopy(APP), **change}


def test_an_app_without_shared_code_keeps_its_shape():
    assert "shared" not in mf.validate(_with(shared="")) and mf.validate(APP)["shared"] == APP["shared"]


@pytest.mark.parametrize("code, why", [
    (["function x(){}"], "a string"),
    ("x" * 200_001, "larger than 200 kB"),
    ("function View(){return null}", "may not define `View`"),
    ("const Fill = () => null", "may not define `View` or `Fill`"),
    ("import x from 'y'", "not a module"),
    ("const a = 1\nexport default a", "not a module"),
    ("const ask = () => confirm('Sure?')", "allow-modals"),
    ("function F(){return <form></form>}", "allow-forms"),
])
def test_bad_shared_code_is_refused_naming_why(code, why):
    with pytest.raises(ValueError, match="shared: ") as refused:
        mf.validate(_with(shared=code))
    assert why in str(refused.value)


def test_names_that_only_look_like_a_page_or_a_module_are_fine():
    mf.validate(_with(shared="const ViewRow = 1\nfunction Filler(){}\nconst important = 2\n  const View2 = 3"))


@pytest.mark.django_db
def test_it_is_delivered_once_with_the_app_and_to_its_public_pages(world):
    admin = _client(world["admin"])
    assert admin.post("/api/workspace-apps/dimagi/", {"manifest": APP}, content_type=J).status_code == 201
    out = admin.get("/api/workspace-apps/dimagi/notes").json()
    assert out["shared"] == APP["shared"] and "shared" not in out["pages"][0]
    assert admin.patch("/api/workspace-apps/dimagi/notes", {"public": True}, content_type=J).status_code == 200
    assert Client().get("/api/public-apps/dimagi/notes").json()["shared"] == APP["shared"]


def test_changing_it_needs_an_admin_only_when_it_runs_outside_the_workspace():
    old, new = mf.validate(APP), mf.validate(_with(shared="const x = 1"))
    assert template_diff.changes(old, new) == ["changes the shared code, which runs on its public and link pages: “About”"]
    for m in (old, new):
        m["pages"] = m["pages"][:1]
    assert template_diff.changes(old, new) == []


@pytest.mark.django_db
def test_a_practice_has_the_live_versions_and_a_drafts_test_copy_its_own(world):
    admin, app = _client(world["admin"]), "/api/workspace-apps/dimagi/notes"
    assert admin.post("/api/workspace-apps/dimagi/", {"manifest": APP}, content_type=J).status_code == 201
    draft = admin.post(f"{app}/draft", {"manifest": _with(shared="function Tag(){return null}")}, content_type=J).json()["id"]
    practice = admin.post(f"{app}/practice", {}, content_type=J).json()["id"]
    assert admin.get(app, {"practice": practice, "code": "home"}).json()["shared"] == APP["shared"]
    assert admin.get(app, {"draft": draft}).json()["shared"] == "function Tag(){return null}"
