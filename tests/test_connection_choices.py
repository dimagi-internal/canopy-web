"""A person's choices about how their apps reach outside systems (`apps/connections/choices.py`): read and
written by them alone, the same value for the extension's panel and a canopy tab, audited as a setting.

Pinned: the defaults with no row (`canopy_web`, every app `server`); a change keeps what it did not name; an
app's mode goes back to the default with null; a wrong path, mode or app name is refused before anything is
written; one person's choices are never another's; a browser token is accepted only on `extension`.
"""
from __future__ import annotations

import json

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client

from apps.connections import choices
from apps.connections.models import ConnectionChoices
from apps.events.models import SettingChange
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

URL = "/api/connections/choices"
J = "application/json"


@built_once
def person():
    return get_user_model().objects.create_user(username="jj", email="jj@example.org", password="x")


@built_once
def client(person):
    c = Client()
    c.force_login(person)
    return c


def _patch(client, body):
    return client.patch(URL, json.dumps(body), content_type=J)


def test_with_nothing_chosen_it_is_canopy_web_and_server(client):
    r = client.get(URL)
    assert r.status_code == 200
    assert {k: r.json()[k] for k in ("signin_path", "gmail_mode", "extension_ids")} == {
        "signin_path": "canopy_web", "gmail_mode": {}, "extension_ids": list(settings.BROWSER_EXTENSION_IDS)}
    assert not ConnectionChoices.objects.exists()


def test_a_change_keeps_what_it_did_not_name(client, person):
    assert _patch(client, {"gmail_mode": {"dimagi/sales": "local"}}).json()["gmail_mode"] == {"dimagi/sales": "local"}
    r = _patch(client, {"signin_path": "extension"})
    assert r.status_code == 200, r.content
    assert {k: r.json()[k] for k in ("signin_path", "gmail_mode")} == {"signin_path": "extension",
                                                                         "gmail_mode": {"dimagi/sales": "local"}}
    assert choices.of(person).mode_for("dimagi/sales") == "local"
    assert choices.of(person).mode_for("dimagi/hiring") == "server"


def test_null_puts_an_app_back_to_server(client):
    _patch(client, {"gmail_mode": {"dimagi/sales": "local", "dimagi/hiring": "local"}})
    assert _patch(client, {"gmail_mode": {"dimagi/sales": None}}).json()["gmail_mode"] == {"dimagi/hiring": "local"}


@pytest.mark.parametrize("body", [
    {"signin_path": "chrome"},
    {"gmail_mode": {"dimagi/sales": "cloud"}},
    {"gmail_mode": {"not an app": "local"}},
    {"gmail_mode": {"dimagi/sales/extra": "local"}},
])
def test_a_wrong_choice_is_refused_and_nothing_is_written(client, body):
    r = _patch(client, body)
    assert r.status_code == 422, r.content
    assert not ConnectionChoices.objects.exists()


def test_one_persons_choices_are_not_anothers(client):
    _patch(client, {"signin_path": "extension"})
    other = get_user_model().objects.create_user(username="beth", email="beth@example.org", password="x")
    c = Client()
    c.force_login(other)
    assert c.get(URL).json()["signin_path"] == "canopy_web"


def test_a_change_is_a_setting_in_the_audit(client, person):
    _patch(client, {"signin_path": "extension"})
    row = SettingChange.objects.get(actor=person)
    assert row.workspace_id is None


def test_a_browser_token_is_accepted_only_on_the_extension_path(person):
    assert choices.accepts_browser_tokens(person) is False
    choices.update(person, signin_path="extension")
    assert choices.accepts_browser_tokens(person) is True
    choices.update(person, signin_path="canopy_web")
    assert choices.accepts_browser_tokens(person) is False


def test_a_person_with_no_session_reads_nothing():
    assert Client().get(URL).status_code in (401, 403)
