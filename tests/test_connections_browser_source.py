"""A screen's call on a sign-in the person's browser holds (`access_sources.BrowserSource`): the Dimagi Canopy
extension keeps the refresh token, and the page sends a short-lived access token with each call.

Pinned: the token is used only when the person chose the extension (Settings → Connections), only for their own
account (`as: viewer`); it must be theirs (Google's verified email, Salesforce's userinfo email, equal to their
canopy address) and, for Salesforce, an org address that is a My Domain and this workspace's own when its app names
one; a mismatch is refused before anything is sent. It is never stored, logged, audited or answered. Everything
else is the one call path: the declaration, the click a write needs, the audit (`via: browser`). A refusal is worded
for the extension's pathway. Google and Salesforce are stubbed at the `requests` boundary.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest import mock

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from django.core.cache import cache
from django.test import Client

from apps.connections import (
    access_sources,
    call_service,
    choices,
    declarations,
    providers,
    server_key,
    server_tokens,
    services,
)
from apps.connections.models import Connection, ConnectionChoices, TemporaryAccess
from apps.connections.providers import google as _google
from apps.dynamic_views import services as view_services
from apps.events.models import Event
from tests.fixtures.connection_calls import Answer, Salesforce, TokensWorld
from tests.fixtures.connections import sf_app

pytestmark = pytest.mark.django_db

SF = "/api/connections/salesforce/request"
GOOGLE = "/api/connections/google/request"
INSTANCE = "https://dimagi.my.salesforce.com"
SF_TOKEN = "00Dorg!browser.access.token"
G_TOKEN = "ya29.browser-access-token"
CODE = "function View({ canopy }) { return <div/>; }"
SF_DECL = {"provider": "salesforce", "as": "viewer", "reads": [{"method": "GET", "path": "query"}],
           "writes": [{"method": "PATCH", "path": "sobjects/Lead/*"}]}
G_DECL = {"provider": "google", "as": "viewer", "reads": [{"method": "GET", "path": "files"}]}
LEAD = "00Q5g00000AbCdEFGH"


@pytest.fixture(autouse=True)
def _clean():
    server_tokens._forget_all()
    cache.clear()
    yield
    server_tokens._forget_all()
    cache.clear()


@pytest.fixture
def w():
    """jj (jj@dimagi.com), a member of `w` whose Salesforce and Google apps are set up, who chose the extension,
    with a view reading their own Salesforce and Drive. Nothing connected or allowed."""
    k = ec.generate_private_key(ec.SECP256R1())
    server_key.use_software_key_for_tests(k)
    world = TokensWorld()
    sf_app(world.ws, provider="google", client_id="123.apps.googleusercontent.com")
    world.view = view_services.create(workspace_id="w", project=None, user=world.person,
                                      data={"title": "Leads", "code": CODE, "connections": [SF_DECL, G_DECL]})
    world.client = Client()
    world.client.force_login(world.person)
    choices.update(world.person, signin_path="extension")
    yield world
    server_key.use_software_key_for_tests(None)


class Identity:
    """Who Salesforce's userinfo and Google's tokeninfo + userinfo say the token is, at `requests` in the
    providers' module; records every call."""

    def __init__(self, *, sf_email="jj@dimagi.com", g_email="jj@dimagi.com", status=200, scope=None):
        self.sf_email, self.g_email, self.status = sf_email, g_email, status
        self.scope = scope or "openid https://www.googleapis.com/auth/userinfo.email"
        self.calls: list[tuple[str, str, dict]] = []

    def _r(self, body, status=None):
        r = mock.Mock(status_code=status or self.status)
        r.json.return_value = body
        return r

    def get(self, url, headers=None, timeout=None):
        self.calls.append(("GET", url, dict(headers or {})))
        if url == _google.USERINFO_URL:
            return self._r({"sub": "1098", "email": self.g_email, "email_verified": True, "hd": "dimagi.com"})
        assert url.endswith("/services/oauth2/userinfo"), url
        return self._r({"organization_id": "00Dorg", "user_id": "005user", "email": self.sf_email,
                        "preferred_username": self.sf_email})

    def post(self, url, data=None, headers=None, timeout=None):
        self.calls.append(("POST", url, dict(data or {})))
        assert url == _google.TOKENINFO_URL, url
        return self._r({"scope": self.scope, "expires_in": 3000, "email": self.g_email})

    def __enter__(self):
        self._p = mock.patch.multiple("apps.connections.providers.base.requests", get=self.get, post=self.post)
        self._p.start()
        return self

    def __exit__(self, *exc):
        self._p.stop()


def _call(world, url=SF, **over):
    body = {"method": "GET", "path": "query", "query": {"q": "SELECT Id FROM Lead"},
            "surface": {"kind": "view", "id": world.view.pk, "version": world.view.version},
            "browser_token": SF_TOKEN, "browser_extra": {"instanceUrl": INSTANCE}, **over}
    body = {k: v for k, v in body.items() if v is not None}
    return world.client.post(url, json.dumps(body), content_type="application/json")


def _drive(world, **over):
    return _call(world, GOOGLE, **{"path": "files", "query": None, "browser_extra": None, "browser_token": G_TOKEN,
                                   **over})


def _nothing_kept(world, *tokens):
    """No row, no Event, no cache key anywhere holds the token."""
    rows = [*Connection.objects.all(), *TemporaryAccess.objects.all(), *ConnectionChoices.objects.all()]
    seen = json.dumps([str(r.__dict__) for r in rows] + [e.payload for e in Event.objects.all()], default=str)
    seen += json.dumps([str(v) for v in cache._cache.values()] if hasattr(cache, "_cache") else [])
    for token in tokens:
        assert token not in seen


# ---- the call ---------------------------------------------------------------------------------------

def test_a_salesforce_call_runs_on_the_browsers_token_at_the_pinned_org(w):
    with Identity() as who, Salesforce(Answer(body={"totalSize": 0, "records": []})) as sf:
        r = _call(w)
    assert r.status_code == 200, r.content
    assert sf.bearer() == f"Bearer {SF_TOKEN}"
    assert sf.calls[0]["url"].startswith(f"{INSTANCE}/services/data/")
    assert who.calls[0][1] == f"{INSTANCE}/services/oauth2/userinfo"


def test_a_google_call_runs_on_the_browsers_token(w):
    with Identity() as who, Salesforce(Answer(body={"files": []})) as drive:
        r = _drive(w)
    assert r.status_code == 200, r.content
    assert drive.bearer() == f"Bearer {G_TOKEN}"
    # tokeninfo is asked with the token in the body, never in a URL that a log could keep
    assert who.calls[0] == ("POST", _google.TOKENINFO_URL, {"access_token": G_TOKEN})


def test_it_takes_the_one_call_path_as_the_browser_source(w):
    with Identity(), Salesforce(), mock.patch.object(call_service, "_call_on_source",
                                                     wraps=call_service._call_on_source) as path:
        r = _call(w)
    assert r.status_code == 200 and path.call_count == 1
    assert isinstance(path.call_args.args[0], access_sources.BrowserSource)


def test_the_owner_check_is_asked_once_per_token(w):
    with Identity() as who, Salesforce():
        _call(w)
        _call(w)
    assert len(who.calls) == 1


def test_the_audit_says_browser_and_never_holds_the_token(w, caplog):
    with caplog.at_level(logging.DEBUG, logger="apps.connections"), Identity(), Salesforce():
        assert _call(w).status_code == 200
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("connections.connection_read ")]
    assert len(lines) == 1 and "via=browser" in lines[0] and "as=viewer" in lines[0]
    _nothing_kept(w, SF_TOKEN)
    assert SF_TOKEN not in caplog.text
    assert not Connection.objects.exists() and not TemporaryAccess.objects.exists()


def test_a_response_never_echoes_the_token(w):
    with Identity(sf_email="someone@else.org"), Salesforce():
        refused = _call(w)
    with Identity(), Salesforce():
        bad = _call(w, browser_token="not a token\r\nX-Evil: 1")
    for r in (refused, bad):
        assert SF_TOKEN not in r.content.decode() and "X-Evil" not in r.content.decode()


# ---- whose it is, and where ------------------------------------------------------------------------------

def test_someone_elses_salesforce_is_refused_and_nothing_is_sent(w):
    with Identity(sf_email="ada@dimagi.com"), Salesforce() as sf:
        r = _call(w)
    assert r.status_code == 409 and r.json()["error"] == "wrong_account"
    assert sf.calls == []


def test_someone_elses_google_is_refused_and_nothing_is_sent(w):
    with Identity(g_email="ada@dimagi.com"), Salesforce() as drive:
        r = _drive(w)
    assert r.status_code == 409 and r.json()["error"] == "wrong_account"
    assert drive.calls == []
    # Chrome chose that account, not the person: the refusal says how to change it, not "sign in as yourself".
    assert providers.get_class("google").browser_account_switch in r.json()["detail"]


@pytest.mark.parametrize("url", [
    "https://evil.example.com", "http://dimagi.my.salesforce.com", "https://dimagi.my.salesforce.com/x",
    "https://dimagi.my.salesforce.com:8443", "https://u@dimagi.my.salesforce.com", "https://login.salesforce.com",
    "", None,
])
def test_an_instance_that_isnt_a_my_domain_is_refused_before_anything_goes_out(w, url):
    with Identity() as who, Salesforce() as sf:
        r = _call(w, browser_extra=None if url is None else {"instanceUrl": url})
    assert r.status_code == 409 and r.json()["error"] == "wrong_account"
    assert who.calls == [] and sf.calls == []


def test_the_instance_is_pinned_to_the_workspaces_own_org(w):
    sf_app(w.ws, login_url="https://dimagi.my.salesforce.com")
    with Identity() as who, Salesforce() as sf:
        r = _call(w, browser_extra={"instanceUrl": "https://other.my.salesforce.com"})
    assert r.status_code == 409 and r.json()["error"] == "wrong_account"
    assert who.calls == [] and sf.calls == []
    with Identity(), Salesforce():
        assert _call(w).status_code == 200


def test_a_google_sign_in_never_names_an_address(w):
    with Identity() as who, Salesforce() as drive:
        r = _drive(w, browser_extra={"instanceUrl": "https://evil.example.com"})
    assert r.status_code == 409 and who.calls == [] and drive.calls == []


def test_a_google_token_without_the_apps_scopes_is_scope_added(w):
    gapp = sf_app(w.ws, provider="google")
    gapp.scopes = "https://www.googleapis.com/auth/drive.readonly"
    gapp.save()
    with Identity(), Salesforce() as drive:
        r = _drive(w)
    assert r.status_code == 409 and r.json()["error"] == "scope_added"
    assert r.json()["signin_path"] == "extension" and drive.calls == []


# ---- only on the path the person chose ----------------------------------------------------------------

def test_a_token_is_refused_unless_the_person_chose_the_extension(w):
    choices.update(w.person, signin_path="canopy_web")
    with Identity() as who, Salesforce() as sf:
        r = _call(w)
    assert r.status_code == 409 and r.json()["error"] == "browser_not_chosen"
    assert who.calls == [] and sf.calls == []


def test_a_page_behind_the_choice_is_told_so_not_to_sign_in(w):
    """The person switched to canopy-web while a page still thought the extension was chosen: the stored choice
    counts. The page hears `browser_not_chosen` (it reads the choice again and calls on canopy-web's way), never
    "sign in in the extension"."""
    choices.update(w.person, signin_path="canopy_web")
    with Identity() as who, Salesforce() as sf:
        r = _call(w, browser_token=None, browser_extra=None, browser_signin="signed_out")
    assert r.status_code == 409 and r.json()["error"] == "browser_not_chosen"
    assert "side panel" in r.json()["detail"]
    assert who.calls == [] and sf.calls == []


def test_a_token_is_only_for_the_viewers_own_account(w):
    with Identity() as who, Salesforce() as sf:
        r = _call(w, **{"as": "shared", "agent": "eva"})
    assert r.status_code == 403 and who.calls == [] and sf.calls == []
    # even past the declaration, the branch itself refuses it
    payload = mock.Mock(browser_token=SF_TOKEN, browser_signin=None, as_="shared")
    with pytest.raises(services.ConnectionError) as refused:
        call_service._access_source(None, w.person, "salesforce", mock.Mock(), payload)
    assert refused.value.code == "not_allowed"


# ---- the same rules, the same lease ----------------------------------------------------------------------

def test_an_undeclared_call_is_refused_before_the_token_is_looked_at(w):
    with Identity() as who, Salesforce() as sf:
        r = _call(w, method="DELETE", path=f"sobjects/Lead/{LEAD}", query=None)
    assert r.status_code == 403 and who.calls == [] and sf.calls == []


def test_a_write_still_needs_its_click(w):
    with Identity(), Salesforce() as sf:
        r = _call(w, method="PATCH", path=f"sobjects/Lead/{LEAD}", query=None, body={"Status": "Open"})
    assert r.status_code == 409 and r.json()["error"] == "needs_operation" and sf.calls == []


# ---- what the viewer is told -----------------------------------------------------------------------------

def test_a_token_salesforce_no_longer_takes_says_sign_in_again_in_the_extension(w):
    with Identity(), Salesforce(Answer(status=401, body=[{"errorCode": "INVALID_SESSION_ID"}])) as sf:
        r = _call(w)
    body = r.json()
    assert r.status_code == 409 and body["error"] == "session_ended"
    assert body["signin_path"] == "extension" and "connect_url" not in body
    assert "Dimagi Canopy extension" in body["detail"]
    assert len(sf.calls) == 1, "only the browser can renew it: no second try here"


def test_no_token_because_signed_out_says_sign_in_in_the_extension(w):
    with Identity() as who, Salesforce() as sf:
        r = _call(w, browser_token=None, browser_extra=None, browser_signin="signed_out")
    body = r.json()
    assert body["error"] == "not_connected" and body["signin_path"] == "extension"
    assert "Sign in to Salesforce in the Dimagi Canopy extension" in body["detail"]
    assert who.calls == [] and sf.calls == []


def test_not_set_up_in_the_extension_says_so_honestly(w):
    with Identity(), Salesforce():
        r = _drive(w, browser_token=None, browser_signin="not_configured")
    assert r.json()["error"] == "not_connected"
    assert "isn't set up in the Dimagi Canopy extension yet" in r.json()["detail"]


def test_canopy_webs_pathway_still_asks_to_allow(w):
    choices.update(w.person, signin_path="canopy_web")
    with Salesforce():
        r = _call(w, browser_token=None, browser_extra=None)
    body = r.json()
    assert body["error"] == "not_connected" and "connect_url" in body and "signin_path" not in body


# ---- one registry, no provider named anywhere else ---------------------------------------------------------

def test_the_registry_says_which_providers_sign_in_in_the_browser(w):
    assert [p.name for p in providers.browser_signins()] == [c.name for c in providers.CLASSES.values()
                                                             if c.browser_signin]
    r = w.client.get("/api/connections/choices")
    mine = w.person.email.lower()
    assert r.json()["browser_signins"] == [{"provider": p.name, "title": p.title,
                                            "must_be": mine if p.browser_account_switch else None,
                                            "switch_account": p.browser_account_switch}
                                           for p in providers.browser_signins()]
    # Google's account is the Chrome profile's, so it must be mine; Salesforce's is whoever signs in.
    by = {b["provider"]: b for b in r.json()["browser_signins"]}
    assert by["google"]["must_be"] == mine and by["google"]["switch_account"]
    assert by["salesforce"]["must_be"] is None and by["salesforce"]["switch_account"] == ""


def test_a_provider_without_browser_signin_is_refused(w):
    with mock.patch.object(providers.get_class("salesforce"), "browser_signin", False), \
            Identity() as who, Salesforce() as sf:
        r = _call(w)
    assert r.status_code == 403 and r.json()["error"] == "not_allowed"
    assert who.calls == [] and sf.calls == []


def test_the_source_asks_only_the_providers_own_check(w):
    seen = []

    def check(self, token, extra, user, surface):
        seen.append((self.name, extra, user.pk, surface.workspace))
        return providers.Access(token, INSTANCE, "")

    with mock.patch.object(providers.get_class("salesforce"), "check_browser_token", check), Salesforce() as sf:
        assert _call(w).status_code == 200
    assert seen == [("salesforce", {"instanceUrl": INSTANCE}, w.person.pk, "w")]
    assert sf.bearer() == f"Bearer {SF_TOKEN}"


def test_the_sign_in_path_names_no_provider():
    root = Path(__file__).resolve().parents[1] / "apps" / "connections"
    text = (root / "access_sources.py").read_text().lower()
    assert "google" not in text and "salesforce" not in text


def test_providers_for_reads_the_declaration():
    surface = declarations.Surface(kind="app", ref="sales", workspace="w", revision=None,
                                   declared=[SF_DECL, G_DECL, {**SF_DECL, "as": "shared", "agent": "eva"}])
    assert declarations.providers_for(surface) == ["salesforce", "google"]
    assert declarations.providers_for([]) == []
