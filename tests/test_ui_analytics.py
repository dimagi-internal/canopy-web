"""UI analytics (Umami): `/api/me/` names canopy-web's website, or nothing when it is off.

The browser sends page views and app events only when this is present
(frontend/src/lib/uiAnalytics.ts; docs/architecture/analytics.md § UI analytics)."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client

pytestmark = pytest.mark.django_db

HOST = "https://labs.connect.dimagi.com/umami"
SITE = "11111111-2222-3333-4444-555555555555"


def _me(settings, host, site):
    settings.UMAMI_HOST_URL = host
    settings.UMAMI_WEBSITE_ID = site
    c = Client()
    c.force_login(User.objects.create_user("una", "una@example.org", "pw"))
    return c.get("/api/me/").json()


def test_on_names_the_website_and_the_user_by_id(settings):
    me = _me(settings, HOST, SITE)
    assert me["ui_analytics"] == {"host_url": HOST, "website_id": SITE}
    assert isinstance(me["user_id"], int)  # the only thing about the person the browser sends


@pytest.mark.parametrize("host,site", [("", SITE), (HOST, ""), ("", "")])
def test_either_setting_empty_is_off(settings, host, site):
    assert _me(settings, host, site)["ui_analytics"] is None
