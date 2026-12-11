"""Rotating a sensitive conversation's key (`apps/canopy_sessions/key_rotation.py`): a new
RSA-4096 key made in a browser, wrapped to everyone still in it, the history re-sealed to
it page by page (checked without being opened, swapped compare-and-swap), and the old
key deleted when nothing is left under it.

The test stands in for the rotating person's browser (`tests/fixtures/conversation_rsa.py`);
the RSA keys are the vectors'."""
from __future__ import annotations

import json
import struct
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone

from apps.canopy_sessions import content_deletion, conversation_keys, private_attachments
from apps.canopy_sessions.models import Attachment, Message, Session, SessionKey, SessionKeyWrap, SessionParticipant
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
    reopen_raw,
    seal_message,
    wrap_ec,
    wrap_rsa,
)
from tests.fixtures.sensitive import vault_key, world

pytestmark = pytest.mark.django_db
RSA = reg.RSA_OAEP_4096
STORAGE = "apps.canopy_sessions.attachment_storage"
NEW = jwk(CONV_RSA)


class Bucket:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []

    def put(self, key, body, content_type):
        self.objects[key] = body

    def get(self, key):
        return mock.Mock(body=self.objects[key], content_type="application/octet-stream")

    def delete(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)


@pytest.fixture()
def bucket(settings):
    settings.CANOPY_ATTACHMENTS_BUCKET = "test-bucket"
    b = Bucket()
    with mock.patch(f"{STORAGE}.put", side_effect=b.put), mock.patch(f"{STORAGE}.get", side_effect=b.get), \
            mock.patch(f"{STORAGE}.delete", side_effect=b.delete):
        yield b


def _person(w, name):
    u = User.objects.create_user(name, f"{name}@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=u, workspace=w["ws"], role=WorkspaceMembership.EDITOR)
    priv = vault_key(u)
    SessionParticipant.objects.create(session=w["hot"], user=u, role=SessionParticipant.EDITOR)
    c = Client()
    c.force_login(u)
    return u, priv, c


def _jkt(user):
    return ecdh_es.jkt(UserVaultKeyset.objects.get(user=user).public_jwk)


@pytest.fixture()
def r(bucket):
    """A P-256 conversation (the owner, `bo` and `cy` hold copies; the owner has an RSA key
    too), three sealed rows, one sent file, and `cy` gone."""
    w = world()
    hot = w["hot"]
    SessionParticipant.objects.create(session=hot, user=w["user"], role=SessionParticipant.OWNER)
    key = conversation_keys.key_of(hot)
    scalar = open_wrap(SessionKeyWrap.objects.get(session=hot, user=w["user"]).wrap, w["key"],
                       key.conversation, w["user"].pk)
    w["old"] = conversation_priv(scalar, key.public_jwk)
    give_rsa(w["user"], PERSON_RSA)
    w["bo"], w["bo_priv"], w["bo_c"] = _person(w, "bo")
    w["cy"], _, _ = _person(w, "cy")
    for u in (w["bo"], w["cy"]):
        SessionKeyWrap.objects.create(session=hot, user=u, recipient_jkt=_jkt(u),
                                      wrap=wrap_ec(scalar, UserVaultKeyset.objects.get(user=u).public_jwk,
                                                   key.conversation, u.pk))
    for i, (role, text) in enumerate([("user", "Amina?"), ("assistant", "Amina, HIV+"), ("tool_use", "q")]):
        Message.objects.create(session=hot, turn_index=i * 10, role=role,
                               sealed=conversation_keys.seal_words(hot, i * 10, {"plaintext": text, "content": {}},
                                                                   role=role))
    a = Attachment.objects.create(session=hot, uploaded_by=w["user"], filename="", content_type="image/*",
                                  size_bytes=4096, sensitive=True, sent_at=timezone.now())
    name, blob = _seal_file_v1(key, a)
    old_blob_key = private_attachments.blob_key(hot.pk, a.pk)
    bucket.put(old_blob_key, blob, "")
    Attachment.objects.filter(pk=a.pk).update(sealed_name=name, sealed_blob_key=old_blob_key)
    w["file"] = a
    assert w["c"].delete(f"/api/canopy-sessions/{hot.pk}/participants/{w['cy'].pk}").status_code == 200
    w["ck"] = key
    return w


def _seal_file_v1(key, a):
    c, aid, u = str(key.conversation), str(a.pk), str(a.uploaded_by_id)
    meta = json.dumps({"name": "scan.png", "type": "image/png", "size": 3}).encode()
    head = ecdh_es.wrap(meta, key.public_jwk, private_attachments.name_info(c, aid, u))
    name = "cf1:" + ecdh_es.b64u(json.dumps({"c": c, "a": aid, "u": u, **head}).encode())
    wrapped = ecdh_es.wrap(b"abc" + b"\0" * 4093, key.public_jwk, private_attachments.blob_info(c, aid, u))
    header = json.dumps({"c": c, "a": aid, "u": u, "alg": wrapped["alg"], "epk": wrapped["epk"],
                         "n": wrapped["n"]}).encode()
    return name, b"cfb1" + struct.pack(">I", len(header)) + header + ecdh_es.unb64u(wrapped["ct"])


def _seal_file_v3(key_jwk, conversation, a):
    c, aid, u = str(conversation), str(a.pk), str(a.uploaded_by_id)
    meta = json.dumps({"name": "scan.png", "type": "image/png", "size": 3}).encode()
    ni = reg.v3_info(private_attachments.name_info(c, aid, u), RSA)
    env = reg.seal_envelope(RSA, meta, key_jwk, info=ni, aad=ni.encode())
    name = "cf3:" + reg.b64u(json.dumps({"c": c, "a": aid, "u": u, **env}).encode())
    bi = reg.v3_info(private_attachments.blob_info(c, aid, u), RSA)
    benv = reg.seal_envelope(RSA, b"abc" + b"\0" * 4093, key_jwk, info=bi, aad=bi.encode())
    header = json.dumps({"c": c, "a": aid, "u": u, **{k: v for k, v in benv.items() if k != "ct"}}).encode()
    return name, b"cfb3" + struct.pack(">I", len(header)) + header + reg.unb64u(benv["ct"])


def _wraps(r, *, new=CONV_RSA, who=("user", "bo")):
    conv = r["ck"].conversation
    out = []
    for name in who:
        u = r[name]
        ks = UserVaultKeyset.objects.get(user=u)
        wrap = (wrap_rsa(pkcs8(new), ks.rsa_public_jwk, conv, u.pk) if ks.rsa_kid
                else wrap_ec(pkcs8(new), ks.public_jwk, conv, u.pk))
        out.append({"user_id": u.pk, "wrap": {**wrap, "recipient_jkt": _jkt(u)}})
    return out


def _rotate(r, client=None, *, new=CONV_RSA, who=("user", "bo")):
    return (client or r["c"]).post(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/rotate",
                                   {"public_jwk": jwk(new), "wraps": _wraps(r, new=new, who=who)},
                                   content_type="application/json")


def _state(r, client=None):
    res = (client or r["c"]).get(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/rotation")
    assert res.status_code == 200, res.content
    return res.json()


def _resealed(r, rows):
    out = []
    for m in rows:
        head = conversation_keys.header(m["sealed"])
        out.append({"id": m["id"], "sealed": seal_message(reopen_raw(m["sealed"], r["old"]), NEW,
                                                          head["c"], head["i"], head.get("r"))})
    return out


def _reseal(r, items, client=None):
    return (client or r["c"]).post(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/reseal",
                                   {"messages": items}, content_type="application/json")


def test_a_rotation_must_wrap_the_new_key_to_everyone_still_in_it(r):
    state = _state(r)
    assert state["pending"] is False and state["version"] == 1
    # Who must get the new key: the owner and bo, never cy, who left.
    assert {p["user_id"] for p in state["recipients"]} == {r["user"].pk, r["bo"].pk}
    res = _rotate(r, who=("user",))
    assert res.status_code == 409, res.content
    assert res.json()["error"] == "missing_wraps" and res.json()["missing"] == [r["bo"].pk]
    assert "bo@dimagi.com" in res.json()["detail"]
    assert SessionKey.objects.filter(session=r["hot"]).count() == 1


def test_only_an_rsa_4096_key_and_well_formed_wraps_start_a_rotation(r):
    res = r["c"].post(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/rotate",
                      {"public_jwk": ecdh_es.jwk_of(r["old"].public_key()), "wraps": _wraps(r)},
                      content_type="application/json")
    assert res.status_code == 422 and "RSA-4096" in res.json()["detail"]
    wraps = _wraps(r)
    wraps[0]["wrap"]["kid"] = reg.kid(jwk(OTHER_RSA))  # the owner's copy names another RSA key
    res = r["c"].post(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/rotate",
                      {"public_jwk": NEW, "wraps": wraps}, content_type="application/json")
    assert res.status_code == 422, res.content
    # cy is not in it any more: no copy for them.
    cy_wraps = _wraps(r)
    cy_wraps.append({**cy_wraps[1], "user_id": r["cy"].pk})
    res = r["c"].post(f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/rotate",
                      {"public_jwk": NEW, "wraps": cy_wraps}, content_type="application/json")
    assert res.status_code == 422 and "is in this conversation" in res.json()["detail"]


def test_someone_without_a_current_copy_cannot_rotate(r):
    c = Client()
    c.force_login(r["cy"])
    assert _rotate(r, c).status_code in (403, 404)


def test_a_rotation_starts_once_is_idempotent_and_new_words_go_to_the_new_key(r):
    res = _rotate(r)
    assert res.status_code == 200, res.content
    state = res.json()
    assert state["pending"] is True and state["version"] == 2
    assert [v["alg"] for v in state["versions"]] == [reg.ECDH_ES, RSA]
    assert state["messages_left"] == 3 and state["attachments_left"] == 1
    assert _rotate(r).status_code == 200  # the same key again: the same version
    assert SessionKey.objects.filter(session=r["hot"]).count() == 2
    other = _rotate(r, new=OTHER_RSA)
    assert other.status_code == 409 and "already being rotated" in other.json()["detail"]
    # The new key: the owner's copy RSA, bo's ecdh-es; both open to its PKCS#8.
    owner = SessionKeyWrap.objects.get(session=r["hot"], user=r["user"], version=2)
    bo = SessionKeyWrap.objects.get(session=r["hot"], user=r["bo"], version=2)
    assert owner.wrap["alg"] == RSA and bo.wrap["alg"] == reg.ECDH_ES
    conv = r["ck"].conversation
    assert open_wrap(bo.wrap, r["bo_priv"], conv, r["bo"].pk) == pkcs8(CONV_RSA)
    # New words: cc3 to the new key, at once — even through a session loaded before.
    sealed = conversation_keys.seal_words(r["hot"], 99, {"plaintext": "new", "content": {}}, role="user")
    assert conversation_keys.header(sealed)["kid"] == reg.kid(NEW)
    # A reader gets the current key and their copy of the old one.
    key = bo_key = r["bo_c"].get(f"/api/canopy-sessions/{r['hot'].pk}").json()["sealed_key"]
    assert key["version"] == 2 and key["public_jwk"] == NEW and key["wrap"]["alg"] == reg.ECDH_ES
    assert [p["version"] for p in bo_key["previous"]] == [1] and bo_key["previous"][0]["wrap"]["alg"] == reg.ECDH_ES
    assert crypto_coverage.report()["conversations"]["rotations_in_progress"] == 1


def test_a_reseal_is_checked_against_the_old_envelope_without_opening_it(r):
    assert _rotate(r).status_code == 200
    rows = _state(r)["messages"]
    good = _resealed(r, rows)
    first = rows[0]
    head = conversation_keys.header(first["sealed"])
    raw = reopen_raw(first["sealed"], r["old"])
    bad = {
        "not cc3": first["sealed"],
        "another key": seal_message(raw, jwk(OTHER_RSA), head["c"], head["i"], head.get("r")),
        "another place": seal_message(raw, NEW, head["c"], head["i"] + 1, head.get("r")),
        "another speaker": seal_message(raw, NEW, head["c"], head["i"], "assistant"),
        "another conversation": seal_message(raw, NEW, "0b7c1d2e-3f40-4a5b-8c6d-7e8f90a1b2c3", head["i"],
                                             head.get("r")),
    }
    for why, sealed in bad.items():
        res = _reseal(r, [{"id": first["id"], "sealed": sealed}])
        assert res.status_code == 422, (why, res.content)
    assert Message.objects.get(pk=first["id"]).sealed == first["sealed"]
    # A message of another conversation is not this one's to swap.
    stranger = Message.objects.create(session=r["cold"], turn_index=0, role="user", sealed=first["sealed"])
    assert _reseal(r, [{"id": stranger.pk, "sealed": good[0]["sealed"]}]).status_code == 422
    # The good ones swap, and open with the new key to the same words.
    res = _reseal(r, good[:2])
    assert res.status_code == 200 and res.json() == {"resealed": 2, "skipped": 0, "finished": False}
    assert open_message(Message.objects.get(pk=first["id"]).sealed, CONV_RSA) == open_message(first["sealed"],
                                                                                              r["old"])
    # Again (an interrupted run, a second browser): left alone.
    assert _reseal(r, good[:2]).json() == {"resealed": 0, "skipped": 2, "finished": False}
    assert _state(r)["messages_left"] == 1


def test_compare_and_swap_leaves_a_row_that_moved_on(r):
    assert _rotate(r).status_code == 200
    rows = _state(r)["messages"]
    good = _resealed(r, rows)
    # Another browser re-sealed row 0 first, with a different (equally good) envelope.
    first_head = conversation_keys.header(rows[0]["sealed"])
    theirs = seal_message(reopen_raw(rows[0]["sealed"], r["old"]), NEW, first_head["c"], first_head["i"],
                          first_head.get("r"))
    Message.objects.filter(pk=rows[0]["id"]).update(sealed=theirs)
    assert _reseal(r, good).json()["skipped"] == 1
    assert Message.objects.get(pk=rows[0]["id"]).sealed == theirs


def test_finishing_deletes_the_old_key_and_every_copy_of_it(r, bucket, django_capture_on_commit_callbacks):
    assert _rotate(r).status_code == 200
    # An unsent file still sealed to the old key goes with it.
    unsent = Attachment.objects.create(session=r["hot"], uploaded_by=r["user"], filename="", content_type="image/*",
                                       size_bytes=4096, sensitive=True)
    name, _ = _seal_file_v1(r["ck"], unsent)
    Attachment.objects.filter(pk=unsent.pk).update(sealed_name=name, sealed_blob_key="sessions/x/unsent/sealed")
    assert _reseal(r, _resealed(r, _state(r)["messages"])).json()["finished"] is False  # the file is left
    state = _state(r)
    assert state["messages_left"] == 0 and state["attachments_left"] == 1
    f = state["attachments"][0]
    assert f["blob_url"] == f"/api/canopy-sessions/attachments/{r['file'].pk}/sealed"
    # Refused: a v1 copy, or one sealed to another key.
    v1_name, v1_blob = _seal_file_v1(r["ck"], r["file"])
    url = f"/api/canopy-sessions/{r['hot'].pk}/conversation-key/reseal-attachment/{r['file'].pk}"
    res = r["c"].post(url, {"sealed_name": v1_name, "file": SimpleUploadedFile("sealed", v1_blob)})
    assert res.status_code == 422, res.content
    wrong_name, wrong_blob = _seal_file_v3(jwk(OTHER_RSA), r["ck"].conversation, r["file"])
    res = r["c"].post(url, {"sealed_name": wrong_name, "file": SimpleUploadedFile("sealed", wrong_blob)})
    assert res.status_code == 422, res.content
    old_blob_key = Attachment.objects.get(pk=r["file"].pk).sealed_blob_key
    new_name, new_blob = _seal_file_v3(NEW, r["ck"].conversation, r["file"])
    with django_capture_on_commit_callbacks(execute=True):
        res = r["c"].post(url, {"sealed_name": new_name, "file": SimpleUploadedFile("sealed", new_blob)})
    assert res.status_code == 200, res.content
    assert res.json() == {"resealed": 1, "skipped": 0, "finished": True}
    row = Attachment.objects.get(pk=r["file"].pk)
    assert row.sealed_name == new_name and bucket.objects[row.sealed_blob_key] == new_blob
    assert old_blob_key in bucket.deleted
    # Finished: one version left, and nobody holds a copy of the old key.
    assert list(SessionKey.objects.filter(session=r["hot"]).values_list("version", flat=True)) == [2]
    assert set(SessionKeyWrap.objects.filter(session=r["hot"]).values_list("version", flat=True)) == {2}
    assert not Attachment.objects.filter(pk=unsent.pk).exists()
    state = _state(r)
    assert state["pending"] is False and state["version"] == 2
    assert r["bo_c"].get(f"/api/canopy-sessions/{r['hot'].pk}").json()["sealed_key"]["previous"] == []
    # And it is over: a re-seal now is refused, and a NEW rotation may start.
    assert _reseal(r, []).status_code == 409
    owner_new = SessionKeyWrap.objects.get(session=r["hot"], user=r["user"])
    assert owner_new.version == 2


def test_someone_added_mid_rotation_gets_the_newest_key(r):
    assert _rotate(r).status_code == 200
    dee, dee_priv, _ = _person(r, "dee")
    wrap = wrap_ec(pkcs8(CONV_RSA), UserVaultKeyset.objects.get(user=dee).public_jwk, r["ck"].conversation, dee.pk)
    conversation_keys.add_wrap(r["hot"], dee, wrap, recipient_jkt=_jkt(dee), by=r["user"])
    assert list(SessionKeyWrap.objects.filter(session=r["hot"], user=dee).values_list("version", flat=True)) == [2]
    assert conversation_keys.has_current_wrap(r["hot"], dee)


def test_a_fork_mid_rotation_carries_every_version_and_copy(r):
    assert _rotate(r).status_code == 200
    fork = Session.objects.create(workspace=r["ws"], agent=r["agent"], created_by=r["user"], title="fork")
    conversation_keys.copy_key(r["hot"], fork)
    assert list(SessionKey.objects.filter(session=fork).order_by("version").values_list("version", flat=True)) \
        == [1, 2]
    assert sorted(SessionKeyWrap.objects.filter(session=fork).values_list("user_id", "version")) == sorted(
        SessionKeyWrap.objects.filter(session=r["hot"]).values_list("user_id", "version"))
    assert conversation_keys.key_of(fork).version == 2


def test_deleting_the_content_takes_every_version(r):
    assert _rotate(r).status_code == 200
    with mock.patch.object(content_deletion, "_delete_bytes", return_value=0):
        content_deletion._drop_words(r["hot"], binding=None, turn_ids=[], now=timezone.now())
    assert not SessionKey.objects.filter(session=r["hot"]).exists()
    assert not SessionKeyWrap.objects.filter(session=r["hot"]).exists()


def test_my_copies_list_each_version_while_a_rotation_is_unfinished(r):
    assert _rotate(r).status_code == 200
    mine = r["bo_c"].get("/api/canopy-sessions/my-keys").json()
    assert sorted(m["version"] for m in mine if m["session_id"] == str(r["hot"].pk)) == [1, 2]
