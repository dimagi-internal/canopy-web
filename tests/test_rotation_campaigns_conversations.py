"""Rotation campaigns over sensitive conversations (`rotation_campaigns`, `key_rotation`):
`when_ready` waits until everyone in it holds an RSA key, then the next of them to open it
rotates it; `immediate` refuses new words until it is rotated and leaves out whoever has no
RSA key. The test stands in for the rotating browser; the RSA keys are the vectors'."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.agents.credentials import rotation_campaigns as rc
from apps.agents.models import RotationItem
from apps.canopy_sessions import conversation_keys
from apps.canopy_sessions.models import SessionKey, SessionKeyWrap, SessionParticipant
from apps.common import crypto_registry as reg
from apps.common import ecdh_es
from apps.passkeys.models import UserVaultKeyset
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.conversation_rsa import CONV_RSA, PERSON_RSA, give_rsa, jwk, open_wrap, pkcs8, wrap_ec, wrap_rsa
from tests.fixtures.sensitive import vault_key, world

pytestmark = pytest.mark.django_db
RSA = reg.RSA_OAEP_4096


def _jkt(user):
    return ecdh_es.jkt(UserVaultKeyset.objects.get(user=user).public_jwk)


@built_once
def r():
    """A P-256 conversation the owner (with an RSA key) and `bo` (P-256 only) hold copies of."""
    w = world()
    hot = w["hot"]
    SessionParticipant.objects.create(session=hot, user=w["user"], role=SessionParticipant.OWNER)
    key = conversation_keys.key_of(hot)
    scalar = open_wrap(SessionKeyWrap.objects.get(session=hot, user=w["user"]).wrap, w["key"],
                       key.conversation, w["user"].pk)
    give_rsa(w["user"], PERSON_RSA)
    bo = User.objects.create_user("bo", "bo@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=bo, workspace=w["ws"], role=WorkspaceMembership.EDITOR)
    w["bo_priv"] = vault_key(bo)
    SessionParticipant.objects.create(session=hot, user=bo, role=SessionParticipant.EDITOR)
    SessionKeyWrap.objects.create(session=hot, user=bo, recipient_jkt=_jkt(bo),
                                  wrap=wrap_ec(scalar, UserVaultKeyset.objects.get(user=bo).public_jwk,
                                               key.conversation, bo.pk))
    w["bo"], w["ck"] = bo, key
    w["bo_c"] = Client()
    w["bo_c"].force_login(bo)
    return w


def _start(r, mode):
    return rc.start(reason="move to RSA-4096", mode=mode, scope={"vaults": "none", "conversations": [str(r["hot"].pk)]},
                    by=r["user"])


def _wrap(r, user):
    ks = UserVaultKeyset.objects.get(user=user)
    conv = r["ck"].conversation
    wrap = (wrap_rsa(pkcs8(CONV_RSA), ks.rsa_public_jwk, conv, user.pk) if ks.rsa_kid
            else wrap_ec(pkcs8(CONV_RSA), ks.public_jwk, conv, user.pk))
    return {"user_id": user.pk, "wrap": {**wrap, "recipient_jkt": _jkt(user)}}


def _rotate(r, *who):
    return r["c"].post(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/rotate",
                       {"public_jwk": jwk(CONV_RSA), "wraps": [_wrap(r, u) for u in who]},
                       content_type="application/json")


def _item(c):
    return RotationItem.objects.get(campaign=c)


def test_when_ready_waits_for_everyone_in_it_to_hold_an_rsa_key(r):
    c = _start(r, "when_ready")
    item = _item(c)
    assert item.state == "waiting" and [d["label"] for d in item.lacking] == ["bo@dimagi.com"]
    # Not due: the reader's browser is not told to rotate, and words are still taken.
    assert r["c"].get(f"/api/canopy-sessions/{r['hot'].pk}").json()["sealed_key"]["campaign_rotation"] is None
    conversation_keys.require_key(r["hot"], user=r["user"])
    give_rsa(r["bo"], PERSON_RSA)
    assert rc.assess_conversation(item).state == "ready"
    sealed_key = r["c"].get(f"/api/canopy-sessions/{r['hot'].pk}").json()["sealed_key"]
    assert sealed_key["campaign_rotation"]["required"] is False and sealed_key["campaign_rotation"]["campaign"] == str(c.pk)


def test_a_due_conversation_rotation_writes_rsa_copies_only(r):
    c = _start(r, "when_ready")
    give_rsa(r["bo"], PERSON_RSA)
    rc.check(c)
    bad = {"public_jwk": jwk(CONV_RSA), "wraps": [_wrap(r, r["user"]),
                                                  {"user_id": r["bo"].pk, "wrap": {**wrap_ec(
                                                      pkcs8(CONV_RSA), UserVaultKeyset.objects.get(user=r["bo"]).public_jwk,
                                                      r["ck"].conversation, r["bo"].pk), "recipient_jkt": _jkt(r["bo"])}}]}
    res = r["c"].post(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/rotate", bad,
                      content_type="application/json")
    assert res.status_code == 422, res.content
    assert _rotate(r, r["user"], r["bo"]).status_code == 200
    # Nothing is left under the old key (no rows), so reading the rotation finishes it.
    assert r["c"].get(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/rotation").json()["pending"] is False
    item = _item(c)
    assert item.state == "done" and item.done_version == 2
    assert SessionKey.objects.filter(session=r["hot"]).count() == 1


def test_immediate_refuses_new_words_and_leaves_out_who_has_no_rsa_key(r):
    c = _start(r, "immediate")
    item = _item(c)
    assert item.required and item.state == "ready"
    with pytest.raises(conversation_keys.RotationRequired):
        conversation_keys.require_key(r["hot"], user=r["user"])
    assert r["c"].get(f"/api/canopy-sessions/{r['hot'].pk}").json()["sealed_key"]["campaign_rotation"]["required"]
    # Whom the new key must reach: the owner only; bo, with no RSA key, is left out.
    state = r["c"].get(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/rotation").json()
    assert [p["user_id"] for p in state["recipients"]] == [r["user"].pk]
    assert _rotate(r, r["user"]).status_code == 200, "the owner's browser rotates without bo"
    # Words are taken again at once: they go to the new key.
    conversation_keys.require_key(r["hot"], user=r["user"])
    item = _item(c)
    assert [d["label"] for d in item.dropped] == ["bo@dimagi.com"] and item.dropped[0]["restore"]
    assert not SessionKeyWrap.objects.filter(session=r["hot"], user=r["bo"], version=2).exists()
    r["c"].get(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/rotation")
    assert _item(c).state == "done"
