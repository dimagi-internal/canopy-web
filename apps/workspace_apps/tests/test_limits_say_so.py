"""Nothing an app is given is silently shortened: over a limit it is refused, with the limit in the message."""
from __future__ import annotations

import copy
import re

import pytest

from apps.workspace_apps import manifest as mf
from apps.workspace_apps import guide, overlay, services
from tests.fixtures.workspace_apps import BASE, J, _act, _client, _job

VIEW = "function View() { return <p>hello</p> }"


def _app(**kw) -> dict:
    return {"key": "notes", "name": "Notes", "version": "1", "roles": {"lead": {"description": "Leads"}},
            "settings": {"days": {"type": "number", "default": 3, "label": "Days", "help": "How long"}},
            "collections": {"note": {"label": "Note", "fields": {
                "title": {"type": "text", "label": "Title", "help": "Short"},
                "state": {"type": "enum", "options": ["a"], "option_labels": {"a": "Open"}}}}},
            "actions": {"add": {"role": "member", "op": "create", "collection": "note", "input": ["title"], "label": "Add"}},
            "pages": [{"slug": "home", "title": "Home", "code": VIEW}],
            "retention": [{"name": "old", "collection": "note", "label": "Old notes", "where": {}, "after_days": 90,
                           "delete": True}],
            "scenarios": [{"name": "Adds one", "steps": [{"act": "add", "input": {"title": "x"}}]}],
            "listing": {"highlights": [{"title": "Fast", "body": "Quick"}]},
            "setup": [{"id": "days", "title": "Choose", "body": "Pick", "check": {"setting": "days"}}], **kw}


def _at(m: dict, path: tuple, text: str) -> dict:
    m = copy.deepcopy(m)
    spot = m
    for k in path[:-1]:
        spot = spot[k]
    spot[path[-1]] = text
    return m


TEXTS = [
    (("name",), 120), (("description",), 2000), (("version",), 40), (("changelog",), 5000),
    (("roles", "lead", "description"), 300), (("settings", "days", "label"), 120), (("settings", "days", "help"), 300),
    (("collections", "note", "label"), 120), (("collections", "note", "fields", "title", "label"), 300),
    (("collections", "note", "fields", "title", "help"), 300),
    (("collections", "note", "fields", "state", "option_labels", "a"), 120), (("actions", "add", "label"), 120),
    (("pages", 0, "title"), 120), (("retention", 0, "label"), 200), (("scenarios", 0, "name"), 200),
    (("listing", "highlights", 0, "title"), 120), (("listing", "highlights", 0, "body"), 600),
    (("setup", 0, "title"), 120), (("setup", 0, "body"), 600),
]


@pytest.mark.parametrize(("path", "most"), TEXTS, ids=[".".join(map(str, p)) for p, _ in TEXTS])
def test_text_at_its_limit_is_kept_whole_and_one_more_is_refused(path, most):
    kept = mf.validate(_at(_app(), path, "a" * most))
    for k in path:
        kept = kept[k]
    assert kept == "a" * most
    with pytest.raises(ValueError, match=rf"{most + 1:,} characters; at most {most:,}"):
        mf.validate(_at(_app(), path, "a" * (most + 1)))


def test_what_was_stored_under_the_old_limits_still_validates():
    """Every compose validates the stored definition again: it must never refuse its own output."""
    m = mf.validate(_app())
    assert mf.validate(copy.deepcopy(m)) == m
    b = mf.validate(copy.deepcopy(services._read_bundled("hiring")))
    assert mf.validate(copy.deepcopy(b)) == b


def test_an_app_may_have_150_actions():
    one = _app()["actions"]["add"]
    assert len(mf.validate(_app(actions={"add": one, **{f"a{i}": one for i in range(149)}}))["actions"]) == 150
    with pytest.raises(ValueError, match="at most 150"):
        mf.validate(_app(actions={"add": one, **{f"a{i}": one for i in range(150)}}))


def test_a_long_reason_for_a_change_is_refused():
    assert overlay.new_op({"op": "set_page", "page": "home", "title": "T"}, intent="a" * 1000)["intent"] == "a" * 1000
    with pytest.raises(overlay.OpError, match="at most 1,000"):
        overlay.new_op({"op": "set_page", "page": "home", "title": "T"}, intent="a" * 1001)


@pytest.mark.django_db
def test_a_long_note_is_refused_before_a_draft_is_opened(world, hiring):
    c = _client(world["admin"])
    r = c.post(f"{BASE}/hiring/draft", {"note": "a" * 301}, content_type=J)
    assert r.status_code == 422 and "at most 300" in r.json()["detail"]
    assert services.open_draft(hiring) is None
    r = c.post(f"{BASE}/hiring/versions", {"manifest": {}, "note": "a" * 301}, content_type=J)
    assert r.status_code == 422 and "at most 300" in r.json()["detail"]
    ok = c.post(f"{BASE}/hiring/draft", {"note": "a" * 300}, content_type=J)
    assert ok.status_code < 300 and services.open_draft(hiring).note == "a" * 300


@pytest.mark.django_db
def test_an_email_delayed_past_14_days_is_refused_and_nothing_is_written(world, hiring):
    m = hiring.manifest
    action, spec = next((k, a) for k, a in m["actions"].items() if any(e.get("delay_param") for e in a["effects"]))
    param = next(e["delay_param"] for e in spec["effects"] if e.get("delay_param"))
    editor = _client(world["editor"])
    cand = _act(editor, "add_candidate", {"job": _job(editor), "name": "Grace", "email": "grace@example.org",
                                          "region": "US"}).json()["id"]
    before = services.query(hiring, roles={"recruiter", "interviewer"}, collection="application")[0]
    needed = {k: "x" for k, p in spec["params"].items() if p["required"] and k != param}
    given = {k: "Other" for k in spec["input"] if k == "rejection_reason"}

    def send(hours):
        return editor.post(f"{BASE}/hiring/actions/{action}",
                           {"input": given, "record": cand, "params": {**needed, param: hours}}, content_type=J)

    r = send(337)
    assert r.status_code == 422 and "336 hours" in r.json()["detail"], r.content
    assert services.query(hiring, roles={"recruiter", "interviewer"}, collection="application")[0] == before
    assert send(336).status_code == 200


@pytest.mark.django_db
def test_people_in_one_office_each_have_their_own_uploads(world, hiring, settings):
    settings.DEBUG = True  # no bucket here: the dev fallback keeps the bytes in the row

    def up(label, ip="10.0.0.1"):
        return services.upload(hiring, space="live", name="cv.pdf", content_type="application/pdf", body=b"%PDF",
                               label=label, client_ip=ip, accept=[".pdf"], max_mb=5)

    for _ in range(services.UPLOADS_PER_HOUR):
        up("one@example.org")
    with pytest.raises(services.TooManyRequests):
        up("one@example.org")
    with pytest.raises(services.TooManyRequests):
        up("one@example.org", ip="10.0.0.2")  # the person is counted, wherever they are
    assert up("two@example.org") and up("")
    for _ in range(services.UPLOADS_PER_HOUR - 1):
        up("")
    with pytest.raises(services.TooManyRequests):
        up("")  # a visitor has no name: the address is counted, as before
    assert up("", ip="10.0.0.3")


@pytest.mark.django_db
def test_too_large_a_request_says_the_limit_and_what_to_do(world, hiring, settings):
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 1000
    r = _client(world["admin"]).post(f"{BASE}/hiring/draft", {"note": "a" * 2000}, content_type=J)
    assert r.status_code == 413 and "1,000 bytes" in r.json()["detail"]
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 2_621_440
    # The address it sends a bundle's author to is one that takes files.
    address = re.search(r"POST (/api/\S+?)\)", r.json()["detail"])[1]
    assert address in guide.CONTRACT
    sent = _client(world["admin"]).post(address.replace("{workspace}", "dimagi"),
                                        {"files": [{"path": "a.txt", "text": "a"}]}, content_type=J)
    assert sent.status_code == 201, sent.content
