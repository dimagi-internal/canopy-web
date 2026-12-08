"""The app header's shape a manifest may declare: a `menu` grouping its member pages, and a page's
`chrome: "collapsible"` (canopy's header folds away on scroll). `manifest.py::_validate_menu`, `_chrome`."""
from __future__ import annotations

import copy

import pytest

from apps.workspace_apps import manifest as mf
from apps.workspace_apps.models import AppInstallation
from tests.fixtures.workspace_apps import J, _client

pytestmark = pytest.mark.django_db

_CODE = "function View(){return <Card>x</Card>}"
APP = {
    "key": "sales", "name": "Sales",
    "collections": {"note": {"fields": {"body": {"type": "text"}}}},
    "pages": [
        {"slug": "today", "title": "Today", "code": _CODE},
        {"slug": "compose", "title": "Compose", "code": _CODE},
        {"slug": "meeting-logger", "title": "Meeting Logger", "code": _CODE},
        {"slug": "email-logger", "title": "Email Logger", "code": _CODE},
        {"slug": "settings", "title": "Settings", "code": _CODE},
        {"slug": "apply", "title": "Apply", "audience": "public", "role": "public", "code": _CODE},
    ],
}
MENU = {"primary": ["today", "compose"], "groups": [{"label": "Log", "pages": ["meeting-logger", "email-logger"]}]}


def _with(**top):
    m = copy.deepcopy(APP)
    m.update(top)
    return m


def _install(world, m):
    return _client(world["admin"]).post("/api/workspace-apps/dimagi/", {"manifest": m}, content_type=J)


def test_a_declared_menu_is_kept_and_served_to_members(world):
    r = _install(world, _with(menu=MENU))
    assert r.status_code == 201, r.content
    assert r.json()["menu"] == MENU
    assert AppInstallation.objects.get(key="sales").manifest["menu"] == MENU


def test_an_app_without_a_menu_keeps_its_shape(world):
    r = _install(world, _with())
    assert r.status_code == 201, r.content
    assert r.json()["menu"] is None
    assert "menu" not in AppInstallation.objects.get(key="sales").manifest
    assert mf.validate(_with(menu={"primary": [], "groups": []})).get("menu") is None, "an empty menu is no menu"


def test_a_group_label_is_trimmed():
    m = mf.validate(_with(menu={"groups": [{"label": "  Log ", "pages": ["email-logger"]}]}))
    assert m["menu"] == {"primary": [], "groups": [{"label": "Log", "pages": ["email-logger"]}]}


@pytest.mark.parametrize("menu, why", [
    (["today"], "must be an object"),
    ({"primary": ["today"], "more": []}, "has only 'primary' and 'groups'"),
    ({"primary": "today"}, "must be a list of page slugs"),
    ({"primary": ["nope"]}, "'nope' is not a member page"),
    ({"primary": ["apply"]}, "'apply' is not a member page"),
    ({"primary": ["today"], "groups": [{"label": "Log", "pages": ["today"]}]}, "listed twice"),
    ({"groups": [{"label": "Log", "pages": []}]}, "non-empty list"),
    ({"groups": [{"label": " ", "pages": ["today"]}]}, "must be 1-32 characters"),
    ({"groups": [{"label": "x" * 33, "pages": ["today"]}]}, "must be 1-32 characters"),
    ({"groups": [{"label": "Log", "pages": ["today"]}, {"label": "log", "pages": ["compose"]}]}, "used twice"),
    ({"groups": [{"label": "Log", "pages": ["today"], "icon": "x"}]}, "must be {label, pages}"),
    ({"groups": [{"label": f"G{i}", "pages": [s]} for i, s in
                 enumerate(["today", "compose", "meeting-logger", "email-logger", "settings", "today"])]
      + [{"label": "G9", "pages": ["settings"]}]}, "at most 6"),
])
def test_a_bad_menu_is_refused_naming_why(world, menu, why):
    r = _install(world, _with(menu=menu))
    assert r.status_code == 422 and why in r.json()["detail"], r.content


def test_a_page_may_let_canopys_chrome_collapse(world):
    m = _with()
    m["pages"][0]["chrome"] = "collapsible"
    m["pages"][1]["chrome"] = "fixed"
    r = _install(world, m)
    assert r.status_code == 201, r.content
    pages = {p["slug"]: p for p in r.json()["pages"]}
    assert pages["today"]["chrome"] == "collapsible" and pages["compose"]["chrome"] == "fixed"
    stored = {p["slug"]: p for p in AppInstallation.objects.get(key="sales").manifest["pages"]}
    assert stored["today"]["chrome"] == "collapsible"
    assert "chrome" not in stored["compose"], "the default is never stored"


@pytest.mark.parametrize("change, why", [
    ({"slug": "apply", "chrome": "collapsible"}, "only a member page"),
    ({"slug": "today", "chrome": "hidden"}, "must be 'fixed'"),
    ({"slug": "today", "chrome": "collapsible", "layout": "full"}, "has no canopy chrome to collapse"),
])
def test_collapsible_chrome_is_for_member_pages_inside_canopys_header(world, change, why):
    m = _with()
    page = next(p for p in m["pages"] if p["slug"] == change["slug"])
    page.update(change)
    r = _install(world, m)
    assert r.status_code == 422 and why in r.json()["detail"], r.content
