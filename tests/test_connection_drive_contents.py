"""A Drive file's contents from a screen (`GET files/<id>/content`), and an app's page asking Google only for
the permissions its own declared calls need (`screen_scopes.needed`)."""
from __future__ import annotations

import base64
import json
import threading
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client
from django.utils import timezone

from apps.common.encryption import encrypt_secret
from apps.connections import call_service, calls, declarations, screen_scopes, services
from apps.connections.calls import NotAllowed
from apps.connections.models import TemporaryAccess
from apps.connections.providers.google import GoogleProvider
from apps.dynamic_views import services as view_services
from tests.fixtures.built_once import built_once
from tests.fixtures.connection_calls import Answer, Salesforce, TokensWorld
from tests.fixtures.connections import sf_app

FILE = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
ROOT = calls.DRIVE_API_ROOT
TOKEN = "ya29.access-token"
CONTENT = {"method": "GET", "path": "files/*/content"}
LIST = {"method": "GET", "path": "files"}
S = "https://www.googleapis.com/auth/"
READ, META, MODIFY, SHEETS, DOCS, DFILE = (f"{S}drive.readonly", f"{S}drive.metadata", f"{S}gmail.modify",
                                           f"{S}spreadsheets", f"{S}documents", f"{S}drive.file")
EMAIL = f"{S}userinfo.email"
URL = f"{ROOT}/files/{FILE}?alt=media"


def _google(reads=(), writes=()):
    return {"provider": "google", "as": "viewer", "reads": list(reads), "writes": list(writes)}


def _hour(world, **over):
    return TemporaryAccess.objects.create(**{
        "app": world.gapp, "user": world.person, "provider": "google", "account_id": "1098",
        "account_label": "jj@dimagi.com", "token": encrypt_secret(TOKEN),
        "expires_at": timezone.now() + timedelta(minutes=50), **over})


@built_once
def g(db):
    """jj, a workspace `w` with a Google app, and a view declaring a file's details but not its contents."""
    world = TokensWorld()
    world.gapp = sf_app(world.ws, provider="google", client_id="123.apps.googleusercontent.com")
    world.view = view_services.create(workspace_id="w", project=None, user=world.person, data={
        "title": "Files", "code": "function View({ canopy }) { return <div/>; }",
        "connections": [_google([LIST, {"method": "GET", "path": "files/*"}])]})
    world.client = Client()
    world.client.force_login(world.person)
    return world


def _post(world, path, surface=None):
    body = {"method": "GET", "path": path,
            "surface": surface or {"kind": "view", "id": world.view.pk, "version": world.view.version}}
    return world.client.post("/api/connections/google/request", json.dumps(body), content_type="application/json")


# ---- the call --------------------------------------------------------------------------------

def test_contents_are_a_read_of_their_own_at_the_file_as_media():
    found = calls.match("google", "GET", f"files/{FILE}/content")
    assert (found.rule.kind, calls.is_content(found)) == ("read", True)
    assert not calls.is_content(calls.match("google", "GET", f"files/{FILE}"))
    assert calls.build_url("google", "", f"files/{FILE}/content", None, method="GET") == URL
    assert calls.build_url("google", "", f"files/{FILE}/content", {"supportsAllDrives": "true"}, method="GET") == \
        f"{URL}&supportsAllDrives=true"


@pytest.mark.parametrize("key_", ["alt", "fields", "q", "acknowledgeAbuse", "access_token"])
def test_contents_take_no_choice_that_changes_what_is_fetched(key_):
    with pytest.raises(NotAllowed):
        calls.build_url("google", "", f"files/{FILE}/content", {key_: "x"}, method="GET")


@pytest.mark.parametrize("method", ["POST", "PATCH", "DELETE"])
def test_contents_are_never_written(method):
    with pytest.raises(NotAllowed):
        calls.match("google", method, f"files/{FILE}/content")


def test_details_declared_never_cover_contents():
    found = calls.match("google", "GET", f"files/{FILE}/content")
    details = declarations.validate([_google([LIST, {"method": "GET", "path": "files/*"},
                                              {"method": "GET", "path": "files/*/listLabels"}])])
    assert not declarations.allows(details, "google", "viewer", None, found, "GET")
    named = declarations.validate([_google([CONTENT])])
    assert declarations.allows(named, "google", "viewer", None, found, "GET")
    with pytest.raises(ValueError):
        declarations.validate([_google([{"method": "GET", "path": "files/*/*"}])])


@built_once
def reader(g):
    view_services.update(g.view, data={"connections": [_google([LIST, CONTENT])]}, user=g.person)
    g.view.refresh_from_db()
    _hour(g)
    return g


@pytest.mark.parametrize("raw", [b"Date,Amount\n01/02/2026,-4.50\n", b"\xff\x00\x01%PDF", b"{\"a\": 1}", b""])
def test_the_bytes_come_back_whole_whatever_they_are(reader, raw, caplog):
    with Salesforce(Answer(raw=raw)) as drive:
        r = _post(reader, f"files/{FILE}/content")
    assert r.status_code == 200, r.content
    body = r.json()["body"]
    assert (base64.b64decode(body["base64"]), body["size"]) == (raw, len(raw))
    assert drive.calls[0]["url"] == URL
    assert drive.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert drive.calls[0]["allow_redirects"] is False
    assert "Amount" not in caplog.text


def test_a_file_may_be_as_large_as_an_upload_and_no_larger(reader):
    raw = b"x" * call_service.MAX_CONTENT_BYTES
    with Salesforce(Answer(raw=raw)):
        r = _post(reader, f"files/{FILE}/content")
    assert r.status_code == 200 and r.json()["body"]["size"] == len(raw) == 10 * 1024 * 1024
    with Salesforce(Answer(raw=raw + b"x")):
        r = _post(reader, f"files/{FILE}/content")
    assert r.status_code == 502 and r.json()["error"] == "response_too_large"
    assert "over 10 MB" in r.json()["detail"]


def test_only_a_files_contents_may_be_that_large(reader):
    with Salesforce(Answer(raw=b"x" * (call_service.MAX_RESPONSE_BYTES + 1))):
        r = _post(reader, "files")
    assert r.status_code == 502 and r.json()["error"] == "response_too_large"


def test_a_large_file_waits_for_a_place_and_a_small_one_does_not(reader, monkeypatch):
    """Each large file is in memory several times over, so only so many at once; the place is given back."""
    places = threading.BoundedSemaphore(1)
    monkeypatch.setattr(call_service, "_large_files", places)
    monkeypatch.setattr(call_service, "TOTAL_SECONDS", 0.5)
    large = b"x" * (call_service.MAX_RESPONSE_BYTES + 1)
    places.acquire()
    with Salesforce(Answer(raw=large)):
        assert _post(reader, f"files/{FILE}/content").json()["error"] == "provider_unavailable"
    with Salesforce(Answer(raw=b"small")):
        assert _post(reader, f"files/{FILE}/content").status_code == 200
    places.release()
    for _ in range(2):
        with Salesforce(Answer(raw=large)):
            assert _post(reader, f"files/{FILE}/content").status_code == 200


def test_googles_refusal_is_its_own_words_not_contents(reader):
    said = {"error": {"code": 403, "message": "Only files with binary content can be downloaded."}}
    with Salesforce(Answer(status=403, body=said)):
        r = _post(reader, f"files/{FILE}/content")
    assert r.json() == {"status": 403, "body": said}


def test_a_screen_that_declared_only_details_is_refused(g):
    with Salesforce() as drive:
        r = _post(g, f"files/{FILE}/content")
    assert r.status_code == 403 and r.json()["error"] == "not_declared"
    assert drive.calls == []


# ---- what an app asks Google for -------------------------------------------------------------

def _app(*entries):
    return declarations.Surface(kind="app", ref="box", workspace="w", revision=1,
                                declared=declarations.validate(list(entries)))


def test_every_google_rule_says_which_permissions_cover_it():
    assert set(screen_scopes.GOOGLE_SCOPES) == {(r.method, r.pattern) for r in calls.GOOGLE_RULES}
    named = {s for scopes in screen_scopes.GOOGLE_SCOPES.values() for s in scopes}
    assert named <= set(GoogleProvider.scope_choices)


@pytest.mark.parametrize("entry,chosen,needed", [
    (_google([LIST, CONTENT]), (MODIFY, READ), (READ,)),
    (_google([LIST, CONTENT]), (MODIFY, META, READ), (READ,)),  # reading contents already lists
    (_google([LIST]), (META, READ), (META,)),
    (_google([{"method": "GET", "path": "gmail/messages"}]), (MODIFY, READ), (MODIFY,)),
    (_google([{"method": "GET", "path": "sheets/*"}], [{"method": "POST", "path": "sheets/*:batchUpdate"}]),
     (READ, SHEETS), (SHEETS,)),
    (_google([LIST], [{"method": "POST", "path": "files"}]), (META, DFILE), (META, DFILE)),
    (_google([], [{"method": "POST", "path": "docs/*:batchUpdate"}]), (DFILE,), (DFILE,)),  # the app's own Doc
    (_google([CONTENT]), (MODIFY,), ()),  # nothing chosen would help: don't ask for mail instead
])
def test_an_app_needs_only_what_its_calls_use(entry, chosen, needed):
    assert screen_scopes.needed(_app(entry), "google", chosen) == needed


def test_nothing_is_narrowed_for_a_screen_in_no_app_or_another_provider():
    view = declarations.Surface(kind="view", ref="1", workspace="w", revision=1, declared=[_google([LIST])])
    assert screen_scopes.needed(view, "google", (READ,)) is None
    assert screen_scopes.needed(_app(), "salesforce", ("api",)) is None


@pytest.fixture
def box(g, monkeypatch):
    """An app `box` whose pages list and read Drive files, in a workspace whose Google app also reads mail."""
    g.gapp.scopes = f"{MODIFY} {READ}"
    g.gapp.client_secret = "sec"
    g.gapp.save()
    surface = _app(_google([LIST, CONTENT]))
    monkeypatch.setitem(declarations._surfaces, "app", lambda request, ref: surface)
    return g


def _scopes_asked(client, query):
    r = client.get(f"/auth/connections/google/w/start/?temporary=1&for_screens=1{query}")
    assert r.status_code == 302, r.content
    return set(parse_qs(urlsplit(r["Location"]).query)["scope"][0].split())


def test_an_apps_start_asks_google_only_for_what_the_app_reads(box):
    assert _scopes_asked(box.client, "&for_app=w%2Fbox") == {"openid", EMAIL, READ}
    parked = next(iter(box.client.session[services.SESSION_KEY].values()))
    assert parked["scopes"] == [READ]
    assert _scopes_asked(box.client, "") == {"openid", EMAIL, MODIFY, READ}  # a screen in no app


def _app_post(world):
    return _post(world, "files", {"kind": "app", "workspace": "w", "key": "box"})


def test_the_narrow_hour_runs_the_apps_calls(box):
    _hour(box, for_app="w/box", scopes=f"openid {EMAIL} {READ}")
    with Salesforce(Answer(body={"files": []})) as drive:
        r = _app_post(box)
    assert r.status_code == 200, r.content
    assert len(drive.calls) == 1


def test_an_hour_from_before_the_app_read_drive_is_asked_again(box):
    _hour(box, for_app="w/box", scopes=f"openid {EMAIL} {MODIFY}")
    with Salesforce() as drive:
        r = _app_post(box)
    assert r.status_code == 409 and r.json()["error"] == "scope_added", r.content
    assert "for_app=w%2Fbox" in r.json()["connect_url"]
    assert drive.calls == []
