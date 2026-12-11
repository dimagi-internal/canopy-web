"""chat-v3 writers: a conversation's key is RSA-4096, its words are sealed `cc3`, and a
copy of it goes RSA to a person who has an RSA key (`apps/canopy_sessions/conversation_keys.py`,
docs/design/crypto-agility.md § Conversations: chat-v3).

The test stands in for the people's browsers (`tests/fixtures/conversation_rsa.py`); the
RSA keys are the vectors', never generated, but for the one test that checks canopy-web's
own generation."""
from __future__ import annotations

import json
import struct
import uuid

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.canopy_sessions import conversation_keys, private_attachments
from apps.canopy_sessions.models import (
    Attachment,
    Message,
    Session,
    SessionKey,
    SessionKeyWrap,
    SessionParticipant,
)
from apps.common import crypto_registry as reg
from apps.common import ecdh_es
from apps.passkeys.models import UserVaultKeyset
from apps.system import crypto_coverage
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.conversation_rsa import (
    CONV_RSA,
    OTHER_RSA,
    PERSON_RSA,
    conversation_priv,
    give_rsa,
    jwk,
    open_message,
    open_wrap,
    pkcs8,
    rsa_policy,
    wrap_ec,
    wrap_rsa,
)
from tests.fixtures.sensitive import SENSITIVE, vault_key, world

pytestmark = pytest.mark.django_db
rsa_keys = rsa_policy
RSA, EC = reg.RSA_OAEP_4096, reg.ECDH_ES
WORDS = {"plaintext": "Amina, HIV+", "content": {"text": "Amina, HIV+"}}


def _starter(name="ada"):
    user = User.objects.create_user(name, f"{name}@dimagi.com", "pw")
    return user, vault_key(user)


def test_canopy_web_makes_an_rsa_4096_key_under_the_default_policy_and_keeps_no_private_half(settings):
    settings.CRYPTO_POLICY = None
    der, public = conversation_keys._new_key_pair()
    assert reg.key_type(public) == "RSA" and len(reg.unb64u(public["n"])) == 512 and public["e"] == "AQAB"
    assert conversation_priv(der, public).public_key().public_numbers().n == int.from_bytes(reg.unb64u(public["n"]),
                                                                                             "big")
    settings.CRYPTO_POLICY = {"kem": {"conversation": [EC, RSA]}}
    scalar, ec_public = conversation_keys._new_key_pair()
    assert len(scalar) == 32 and ec_public["kty"] == "EC"


def test_a_server_made_key_is_wrapped_rsa_to_a_starter_with_an_rsa_key(rsa_keys):
    w = world()
    give_rsa(w["user"], PERSON_RSA)
    hot = Session.objects.create(workspace=w["ws"], agent=w["agent"], created_by=w["user"], metadata=dict(SENSITIVE))
    key = conversation_keys.key_of(hot)
    assert key.public_jwk == jwk(CONV_RSA) and key.version == 1
    wrap = SessionKeyWrap.objects.get(session=hot, user=w["user"])
    assert wrap.wrap["alg"] == RSA and wrap.wrap["kid"] == reg.kid(jwk(PERSON_RSA))
    assert wrap.recipient_jkt == ecdh_es.jkt(UserVaultKeyset.objects.get(user=w["user"]).public_jwk)
    assert open_wrap(wrap.wrap, PERSON_RSA, key.conversation, w["user"].pk) == pkcs8(CONV_RSA)
    # Nothing canopy-web keeps holds the private half.
    assert "d" not in key.public_jwk and set(key.public_jwk) == {"kty", "n", "e"}


def test_a_server_made_rsa_key_goes_ecdh_es_to_a_starter_with_only_a_p256_key(rsa_keys):
    w = world()  # the owner has a P-256 key only; `hot` was keyed at birth
    wrap = SessionKeyWrap.objects.get(session=w["hot"], user=w["user"])
    assert wrap.wrap["alg"] == EC
    key = conversation_keys.key_of(w["hot"])
    assert open_wrap(wrap.wrap, w["key"], key.conversation, w["user"].pk) == pkcs8(CONV_RSA)


def test_words_sealed_to_an_rsa_key_are_cc3_bound_to_their_place_and_speaker(rsa_keys):
    w = world()
    sealed = conversation_keys.seal_words(w["hot"], 7, WORDS, role="assistant")
    assert sealed.startswith("cc3:")
    head = conversation_keys.header(sealed)
    key = conversation_keys.key_of(w["hot"])
    assert head["alg"] == RSA and head["kid"] == reg.kid(key.public_jwk)
    assert (head["c"], head["i"], head["r"]) == (str(key.conversation), 7, "assistant")
    assert open_message(sealed, CONV_RSA) == WORDS
    # Bound: the same envelope read as another place does not open.
    body = json.loads(reg.unb64u(sealed[4:]))
    moved = "cc3:" + reg.b64u(json.dumps({**body, "i": 8}).encode())
    with pytest.raises(Exception):
        open_message(moved, CONV_RSA)
    Message.objects.create(session=w["hot"], turn_index=7, role="assistant", sealed=sealed)
    assert conversation_keys.message_algs() == {RSA: 1}


def test_a_p256_conversation_keeps_writing_cc1_until_it_is_rotated(settings):
    w = world()  # keyed P-256 under the test policy
    settings.CRYPTO_POLICY = None  # RSA preferred now, for NEW keys
    assert conversation_keys.seal_words(w["hot"], 0, WORDS).startswith("cc1:")


def _offer(user, ec_priv, *, conv_priv=CONV_RSA, wrap=None, public=None):
    conversation = uuid.uuid4()
    public = public or jwk(conv_priv)
    keyset = UserVaultKeyset.objects.get(user=user)
    if wrap is None:
        wrap = (wrap_rsa(pkcs8(conv_priv), keyset.rsa_public_jwk, conversation, user.pk) if keyset.rsa_kid
                else wrap_ec(pkcs8(conv_priv), keyset.public_jwk, conversation, user.pk))
    return {"conversation": str(conversation), "public_jwk": public, "wrap": wrap,
            "recipient_jkt": ecdh_es.jkt(keyset.public_jwk)}


def test_check_offer_takes_a_browser_made_rsa_key_wrapped_rsa_to_its_starter(rsa_keys):
    user, ec_priv = _starter()
    give_rsa(user, PERSON_RSA)
    clean = conversation_keys.check_offer(user, _offer(user, ec_priv))
    assert clean["public_jwk"] == jwk(CONV_RSA) and clean["wrap"]["alg"] == RSA
    # …or ecdh-es to their P-256 key while the downgrade guard is off.
    keyset = UserVaultKeyset.objects.get(user=user)
    offer = _offer(user, ec_priv)
    offer["wrap"] = wrap_ec(pkcs8(CONV_RSA), keyset.public_jwk, offer["conversation"], user.pk)
    assert conversation_keys.check_offer(user, offer)["wrap"]["alg"] == EC


def test_check_offer_refuses_what_is_not_a_4096_bit_65537_key_or_not_this_persons_rsa_key(rsa_keys, settings):
    user, ec_priv = _starter()
    give_rsa(user, PERSON_RSA)
    short = {"kty": "RSA", "n": reg.b64u(b"\xc1" * 256), "e": "AQAB"}
    with pytest.raises(conversation_keys.WrapRefused, match="RSA-4096"):
        conversation_keys.check_offer(user, _offer(user, ec_priv, public=short))
    odd_e = {**jwk(CONV_RSA), "e": reg.b64u((3).to_bytes(1, "big"))}
    with pytest.raises(conversation_keys.WrapRefused, match="RSA-4096"):
        conversation_keys.check_offer(user, _offer(user, ec_priv, public=odd_e))
    # Wrapped RSA to someone else's RSA key: the kid is not theirs.
    offer = _offer(user, ec_priv)
    offer["wrap"] = wrap_rsa(pkcs8(CONV_RSA), jwk(OTHER_RSA), offer["conversation"], user.pk)
    with pytest.raises(conversation_keys.WrapRefused, match="current RSA key"):
        conversation_keys.check_offer(user, offer)
    # The end-state policy refuses a P-256 conversation key.
    settings.CRYPTO_POLICY = {"kem": {"conversation": [RSA]}}
    ec_offer = _offer(user, ec_priv)
    ec_offer["public_jwk"] = ecdh_es.jwk_of(ec_priv.public_key())
    with pytest.raises(conversation_keys.WrapRefused, match="not allowed"):
        conversation_keys.check_offer(user, ec_offer)


def test_the_downgrade_guard_refuses_an_ecdh_es_copy_to_someone_with_an_rsa_key(rsa_keys, settings):
    user, ec_priv = _starter()
    give_rsa(user, PERSON_RSA)
    keyset = UserVaultKeyset.objects.get(user=user)
    offer = _offer(user, ec_priv)
    offer["wrap"] = wrap_ec(pkcs8(CONV_RSA), keyset.public_jwk, offer["conversation"], user.pk)
    settings.CRYPTO_REFUSE_DOWNGRADE = True
    with pytest.raises(conversation_keys.WrapRefused, match="crypto_downgrade_refused"):
        conversation_keys.check_offer(user, offer)
    # An RSA copy is still taken, and someone with no RSA key still gets ecdh-es.
    assert conversation_keys.check_offer(user, _offer(user, ec_priv))["wrap"]["alg"] == RSA
    other, other_priv = _starter("bo")
    assert conversation_keys.check_offer(other, _offer(other, other_priv))["wrap"]["alg"] == EC


def test_a_person_added_gets_an_rsa_copy_and_the_recipient_route_says_what_to_wrap_to(rsa_keys):
    w = world()
    peer = User.objects.create_user("bo", "bo@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=peer, workspace=w["ws"], role=WorkspaceMembership.EDITOR)
    vault_key(peer)
    give_rsa(peer, OTHER_RSA)
    SessionParticipant.objects.create(session=w["hot"], user=w["user"], role=SessionParticipant.OWNER)
    r = w["c"].get(f"/api/canopy-sessions/{w['hot'].pk}/participants/recipient?email=bo@dimagi.com")
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["rsa_kid"] == reg.kid(jwk(OTHER_RSA)) and body["rsa_public_jwk"] == jwk(OTHER_RSA)
    assert body["rsa_binding"] and body["kem_algs"][0] == RSA and body["conversation_kem_algs"][0] == RSA
    key = conversation_keys.key_of(w["hot"])
    wrap = wrap_rsa(pkcs8(CONV_RSA), jwk(OTHER_RSA), key.conversation, peer.pk)
    r = w["c"].post(f"/api/canopy-sessions/{w['hot'].pk}/participants",
                    {"email": "bo@dimagi.com", "role": "editor", "wrap": {**wrap, "recipient_jkt": body["jkt"]}},
                    content_type="application/json")
    assert r.status_code == 200, r.content
    stored = SessionKeyWrap.objects.get(session=w["hot"], user=peer)
    assert stored.wrap["alg"] == RSA and open_wrap(stored.wrap, OTHER_RSA, key.conversation, peer.pk) == pkcs8(CONV_RSA)
    # The reader's own copy comes back RSA, with what the policy lets a conversation key be.
    c = Client()
    c.force_login(peer)
    sealed_key = c.get(f"/api/canopy-sessions/{w['hot'].pk}").json()["sealed_key"]
    assert sealed_key["wrap"]["alg"] == RSA and sealed_key["version"] == 1 and sealed_key["previous"] == []
    assert sealed_key["kem_algs"][0] == RSA


def test_my_vault_key_names_my_rsa_key_and_the_policy(rsa_keys):
    user, _ = _starter()
    give_rsa(user, PERSON_RSA)
    c = Client()
    c.force_login(user)
    body = c.get("/api/canopy-sessions/my-vault-key").json()
    assert body["rsa_kid"] == reg.kid(jwk(PERSON_RSA)) and body["conversation_kem_algs"][0] == RSA
    assert body["kem_algs"][0] == RSA


def test_my_copies_carry_over_to_a_new_keysets_rsa_key(rsa_keys):
    w = world()
    key = conversation_keys.key_of(w["hot"])
    c = w["c"]
    mine = c.get("/api/canopy-sessions/my-keys").json()
    assert [(m["session_id"], m["version"]) for m in mine] == [(str(w["hot"].pk), 1)]
    # A new vault keyset, with an RSA key: the browser re-wraps RSA.
    new_ec = vault_key(w["user"])
    give_rsa(w["user"], PERSON_RSA)
    wrap = wrap_rsa(pkcs8(CONV_RSA), jwk(PERSON_RSA), key.conversation, w["user"].pk)
    r = c.put("/api/canopy-sessions/my-keys", {"copies": [{
        "session_id": str(w["hot"].pk), "version": 1, "wrap": wrap,
        "recipient_jkt": ecdh_es.jkt(ecdh_es.jwk_of(new_ec.public_key()))}]}, content_type="application/json")
    assert r.status_code == 200, r.content
    assert r.json() == {"stored": 1}
    assert SessionKeyWrap.objects.get(session=w["hot"], user=w["user"]).wrap["alg"] == RSA


def _rsa_attachment(w):
    a = Attachment.objects.create(session=w["hot"], uploaded_by=w["user"], filename="", content_type="image/*",
                                  size_bytes=4096, sensitive=True)
    return a


def _seal_file(key_jwk, c, a, u, priv_for_kid=None):
    meta = json.dumps({"name": "scan.png", "type": "image/png", "size": 3}).encode()
    name_info = reg.v3_info(private_attachments.name_info(c, a, u), RSA)
    env = reg.seal_envelope(RSA, meta, key_jwk, info=name_info, aad=name_info.encode())
    name = "cf3:" + reg.b64u(json.dumps({"c": c, "a": a, "u": u, **env}).encode())
    blob_info = reg.v3_info(private_attachments.blob_info(c, a, u), RSA)
    benv = reg.seal_envelope(RSA, b"abc" + b"\0" * 4093, key_jwk, info=blob_info, aad=blob_info.encode())
    header = json.dumps({"c": c, "a": a, "u": u, **{k: v for k, v in benv.items() if k != "ct"}}).encode()
    blob = b"cfb3" + struct.pack(">I", len(header)) + header + reg.unb64u(benv["ct"])
    return name, blob


def test_a_files_people_copy_to_an_rsa_key_is_cf3_cfb3_naming_its_kid(rsa_keys):
    w = world()
    key = conversation_keys.key_of(w["hot"])
    a = _rsa_attachment(w)
    c, u = str(key.conversation), str(w["user"].pk)
    name, blob = _seal_file(key.public_jwk, c, str(a.pk), u)
    assert private_attachments.check_sealed_name(name, a, key.conversation, key_jwk=key.public_jwk) == name
    private_attachments.check_sealed_blob(blob, a, key.conversation, key_jwk=key.public_jwk, max_bytes=10**6)
    # Sealed to another RSA key: refused by kid.
    other_name, other_blob = _seal_file(jwk(OTHER_RSA), c, str(a.pk), u)
    with pytest.raises(private_attachments.SealedRefused, match="another RSA key"):
        private_attachments.check_sealed_name(other_name, a, key.conversation, key_jwk=key.public_jwk)
    with pytest.raises(private_attachments.SealedRefused, match="another RSA key"):
        private_attachments.check_sealed_blob(other_blob, a, key.conversation, key_jwk=key.public_jwk,
                                              max_bytes=10**6)


def test_coverage_counts_conversation_keys_wraps_messages_and_files_by_alg(rsa_keys):
    w = world()
    Message.objects.create(session=w["hot"], turn_index=0, role="user",
                           sealed=conversation_keys.seal_words(w["hot"], 0, WORDS, role="user"))
    key = conversation_keys.key_of(w["hot"])
    a = _rsa_attachment(w)
    name, _ = _seal_file(key.public_jwk, str(key.conversation), str(a.pk), str(w["user"].pk))
    Attachment.objects.filter(pk=a.pk).update(sealed_name=name, sealed_blob_key="sessions/x/y/sealed")
    conv = crypto_coverage.report()["conversations"]
    assert conv["messages"]["by_alg"] == {RSA: 1}
    assert conv["wraps"]["by_alg"] == {EC: 1}
    assert conv["attachment_names"]["by_alg"] == {RSA: 1} and conv["attachment_blobs"]["by_alg"] == {RSA: 1}
    assert conv["key_versions"] == {"1": {RSA: 1}} and conv["rotations_in_progress"] == 0
    assert SessionKey.objects.count() == 1
