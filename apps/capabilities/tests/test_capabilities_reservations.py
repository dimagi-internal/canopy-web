"""Pool reservations, holder labels, and a host site taking the same lease.

A reservation sets slots aside for days: an acquire that does not name it is never
handed them; naming one of its slots without it is 409. A lease carries who holds it.
A host site (connect-labs) takes the same lease, signed with its own key, so one lock
guards a slot whether a device or a person in the browser uses it."""
from __future__ import annotations

import datetime as dt
import time

import pytest
from canopy_sdk.jose import new_jti, sign
from canopy_sdk.keys import generate_private_key, public_jwk, public_pem
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from apps.capabilities import aws, site_leases
from apps.capabilities.models import CapabilityLease, CapabilityReservation
from apps.tokens.models import AppCredential, AppCredentialAgent
from tests.token_helpers import pat_client

from .helpers import _as, _json, _publish

pytestmark = pytest.mark.django_db

RES = "/api/agents/ace/capabilities/test-worker/reservations"
POOL = {
    "version": 1, "name": "test-worker", "kind": "pool", "description": "Connect test workers.",
    "slots": ["worker-1", "worker-2", "worker-3", "worker-4"],
    "limits": {"max_lease_s": 14400, "idle_release_s": 900},
}


def _no_aws(region):
    raise AssertionError(f"a pool capability must never call AWS (aws.get({region!r}))")


def _grant_pool(c):
    return _json(c, "put", "/api/capabilities/grants", {"agent": "ace", "capability": "test-worker"})


def _take(c, **extra):
    return _json(c, "post", "/api/capabilities/leases", {"agent": "ace", "capability": "test-worker", **extra})


@pytest.fixture()
def pool(tenancy, monkeypatch):
    monkeypatch.setattr(aws, "get", _no_aws)
    cache.clear()
    c = _as(tenancy["owner"])
    assert _publish(c, POOL).status_code == 200
    assert _grant_pool(c).status_code == 200
    return c


def _reserve(c, name="demo", slots=("worker-1", "worker-2"), **extra):
    return _json(c, "put", f"{RES}/{name}", {"slots": list(slots), "reason": "the demo", **extra})


# ---- reservations ------------------------------------------------------------------

def test_auto_assignment_never_hands_out_a_reserved_slot(pool):
    assert _reserve(pool).status_code == 200
    assert _take(pool).json()["slot"] == "worker-3"
    assert _take(pool).json()["slot"] == "worker-4"
    queued = _take(pool).json()
    assert queued["status"] == "queued"  # as if the pool were only worker-3 and worker-4


def test_naming_a_reserved_slot_without_the_reservation_is_409(pool):
    _reserve(pool)
    r = _take(pool, params={"slot": "worker-2"})
    assert r.status_code == 409
    assert "reservation 'demo' (the demo)" in r.json()["detail"]


def test_acting_for_the_reservation_takes_its_slots_first(pool):
    _reserve(pool)
    a = _take(pool, reservation="demo", holder="demo reset").json()
    assert (a["slot"], a["reservation"], a["holder"]) == ("worker-1", "demo", "demo reset")
    assert _take(pool, reservation="demo", params={"slot": "worker-2"}).json()["slot"] == "worker-2"
    assert _take(pool, reservation="demo").json()["slot"] == "worker-3"  # then unreserved ones


def test_an_unknown_or_expired_reservation_is_422(pool):
    _reserve(pool)
    assert _take(pool, reservation="nope").status_code == 422
    CapabilityReservation.objects.update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    assert _take(pool, reservation="demo").status_code == 422
    assert _take(pool).json()["slot"] == "worker-1"  # an expired reservation holds nothing


def test_holders_narrow_who_may_act_for_it_but_the_agent_always_may(pool, tenancy):
    _reserve(pool, holders=["ed@dimagi.com"])
    assert _take(pool, reservation="demo").status_code == 403  # the owner is not a holder
    assert _take(_as(tenancy["editor"]), reservation="demo").json()["slot"] == "worker-1"
    bot = pat_client(tenancy["bot"])
    r = _json(bot, "post", "/api/capabilities/leases",
              {"agent": "ace", "capability": "test-worker", "reservation": "demo"})
    assert r.json()["slot"] == "worker-2"


def test_reservations_are_listed_validated_renewed_and_ended(pool, tenancy):
    assert _reserve(pool, days=30).status_code == 200
    assert _reserve(pool, name="other", slots=["worker-2"]).status_code == 422  # already reserved
    assert _reserve(pool, name="bad", slots=["worker-9"]).status_code == 422
    assert _reserve(pool, name="Bad Name").status_code == 422
    assert _reserve(pool, name="long", slots=["worker-4"], days=91).status_code == 422
    assert _json(_as(tenancy["viewer"]), "put", f"{RES}/v", {"slots": ["worker-4"]}).status_code == 403
    body = _json(_as(tenancy["viewer"]), "get", RES).json()
    assert [(r["name"], r["slots"]) for r in body["reservations"]] == [("demo", ["worker-1", "worker-2"])]
    slots = {s["slot"]: s for s in _json(pool, "get", "/api/agents/ace/capabilities/test-worker/slots")
             .json()["slots"]}
    assert (slots["worker-1"]["reservation"], slots["worker-3"]["reservation"]) == ("demo", None)
    cap = _json(pool, "get", "/api/agents/ace/capabilities").json()["capabilities"][0]
    assert cap["reservations"][0]["name"] == "demo"
    assert _json(pool, "delete", f"{RES}/demo").status_code == 204
    assert _take(pool).json()["slot"] == "worker-1"


def test_the_agent_login_sets_a_reservation(pool, tenancy):
    bot = pat_client(tenancy["bot"])
    r = _json(bot, "put", f"{RES}/edesia-demo", {"slots": ["worker-3"], "reason": "Edesia", "days": 60})
    assert r.status_code == 200, r.content
    assert r.json()["updated_by"] == "ace@dimagi-ai.com"


def test_a_queued_lease_for_a_slot_reserved_since_fails(pool):
    first = _take(pool, params={"slot": "worker-1"}).json()
    waiting = _take(pool, params={"slot": "worker-1"}).json()
    assert waiting["status"] == "queued"
    _reserve(pool, slots=["worker-1"])
    _json(pool, "delete", f"/api/capabilities/leases/{first['lease_id']}")
    lease = CapabilityLease.objects.get(pk=waiting["lease_id"])
    assert lease.status == "failed" and "reservation 'demo'" in lease.reason


# ---- holder labels -------------------------------------------------------------------

def test_the_holder_label_is_shown_everywhere_the_lease_is(pool):
    lease = _take(pool, holder="ACE session 3f2a — device").json()
    assert lease["held_by"] == "ACE session 3f2a — device (jj@dimagi.com)"
    listed = _json(pool, "get", "/api/capabilities/leases?status=live").json()["leases"][0]
    assert listed["holder"] == "ACE session 3f2a — device"
    slots = _json(pool, "get", "/api/agents/ace/capabilities/test-worker/slots").json()["slots"]
    assert slots[0]["holder"] == "ACE session 3f2a — device (jj@dimagi.com)"


# ---- a host site takes the same lease ------------------------------------------------

@pytest.fixture()
def site(pool, tenancy):
    key = generate_private_key("EdDSA")
    app = AppCredential.create_credential(name="connect-labs", created_by=tenancy["owner"], workspace=tenancy["ws"])
    app.public_keys = [public_pem(key)]
    app.save(update_fields=["public_keys"])
    AppCredentialAgent.objects.create(app=app, agent=tenancy["agent"])
    r = _json(pat_client(tenancy["bot"]), "put", "/api/agents/ace/capabilities/test-worker/sites",
              {"sites": ["connect-labs"]})
    assert r.status_code == 200, r.content
    return key


def _site_call(key, op, *, name="connect-labs", typ=site_leases.TYP, **claims):
    now = int(time.time())
    body = {"iss": name, "aud": site_leases.audiences()[0], "iat": now, "exp": now + 60, "jti": new_jti(),
            "canopy_workspace": "connect", "op": op, "agent": "ace", "capability": "test-worker", **claims}
    token = sign(body, key, headers={"kid": public_jwk(key)["kid"], "typ": typ})
    return Client().post(site_leases.PATH, data=token, content_type="application/jwt")


def test_a_site_checks_a_slot_out_for_a_person_and_releases_it(site, pool):
    r = _site_call(site, "acquire", slot="worker-3", holder="Jo Bloggs in connect-web", person="jo@dimagi.com")
    assert r.status_code == 200, r.content
    lease = r.json()["lease"]
    assert (lease["slot"], lease["status"], lease["site"]) == ("worker-3", "ready", "connect-labs")
    assert lease["held_by"] == "Jo Bloggs in connect-web (site connect-labs)"
    row = CapabilityLease.objects.get(pk=lease["lease_id"])
    assert row.requested_by is None  # so it never carries slot data
    # A device session's auto-pick skips it, and naming it queues behind it.
    assert _take(pool).json()["slot"] == "worker-1"
    listing = _site_call(site, "list").json()
    w3 = next(s for s in listing["slots"] if s["slot"] == "worker-3")
    assert w3["mine"] and w3["lease"]["holder"] == "Jo Bloggs in connect-web"
    assert _site_call(site, "heartbeat", lease_id=lease["lease_id"]).json()["lease"]["status"] == "ready"
    out = _site_call(site, "release", lease_id=lease["lease_id"]).json()["lease"]
    assert out["status"] == "released"


def test_a_site_is_refused_a_held_slot_naming_the_holder(site, pool):
    _take(pool, params={"slot": "worker-2"}, holder="ACE device session")
    r = _site_call(site, "acquire", slot="worker-2", holder="Jo in connect-web")
    assert r.status_code == 409
    assert "held by ACE device session (jj@dimagi.com)" in r.json()["detail"]
    assert not CapabilityLease.objects.filter(site="connect-labs").exists()  # never queued


def test_a_site_honours_reservations(site, pool):
    _reserve(pool, slots=["worker-4"], holders=["jo@dimagi.com"])
    assert _site_call(site, "acquire", slot="worker-4", holder="x").status_code == 409
    assert _site_call(site, "acquire", slot="worker-4", holder="x", reservation="demo",
                      person="al@dimagi.com").status_code == 403
    r = _site_call(site, "acquire", slot="worker-4", holder="Jo", reservation="demo", person="jo@dimagi.com")
    assert r.status_code == 200 and r.json()["lease"]["reservation"] == "demo"


def test_the_agent_acting_through_a_site_always_may(site, pool, tenancy):
    """The site names the agent by its login's email; `holders` need not list it (#3220)."""
    _reserve(pool, slots=["worker-4"], holders=["jo@dimagi.com"])
    r = _site_call(site, "acquire", slot="worker-4", holder="ACE", reservation="demo", person="ACE@dimagi-ai.com")
    assert r.status_code == 200, r.content
    assert r.json()["lease"]["reservation"] == "demo"


def test_only_the_linked_login_is_the_agent_to_a_site(site, pool, tenancy):
    """Not whatever `Agent.email` says (free text), and nobody when no login is linked."""
    _reserve(pool, slots=["worker-4"], holders=["jo@dimagi.com"])
    agent = tenancy["agent"]
    agent.email = "al@dimagi.com"
    agent.save(update_fields=["email"])

    def take(person):
        return _site_call(site, "acquire", slot="worker-4", holder="x", reservation="demo", person=person).status_code

    assert take("al@dimagi.com") == 403
    agent.user = None
    agent.save(update_fields=["user"])
    assert take("ace@dimagi-ai.com") == 403
    assert take("") == 403


def test_a_site_reaches_only_what_it_was_allowed(site, pool, tenancy):
    other = generate_private_key("EdDSA")
    assert _site_call(other, "list").status_code == 401  # not the site's key
    _json(pat_client(tenancy["bot"]), "put", "/api/agents/ace/capabilities/test-worker/sites", {"sites": []})
    r = _site_call(site, "list")
    assert r.status_code == 403 and r.json()["code"] == "not_allowed"


def test_a_site_request_is_single_use_and_typed(site):
    assert _site_call(site, "list", typ="canopy-contact-update+jwt").status_code == 401
    now = int(time.time())
    body = {"iss": "connect-labs", "aud": site_leases.audiences()[0], "iat": now, "exp": now + 60, "jti": "one",
            "canopy_workspace": "connect", "op": "list", "agent": "ace", "capability": "test-worker"}
    token = sign(body, site, headers={"kid": public_jwk(site)["kid"], "typ": site_leases.TYP})
    assert Client().post(site_leases.PATH, data=token, content_type="application/jwt").status_code == 200
    r = Client().post(site_leases.PATH, data=token, content_type="application/jwt")
    assert r.status_code == 401 and r.json()["code"] == "replayed"


def test_a_site_releases_only_its_own_leases(site, pool):
    mine = _take(pool, holder="device").json()
    r = _site_call(site, "release", lease_id=mine["lease_id"])
    assert r.status_code == 404
