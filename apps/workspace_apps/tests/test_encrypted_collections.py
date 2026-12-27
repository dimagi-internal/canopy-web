"""Encrypted collections: records the server stores and cannot open, and who may hold the app's key.

The key and the records are made with the vault's reference crypto (docs/vault/zk-v1), so what these tests
open is what a person's browser would, and nothing the server holds opens anything."""
from __future__ import annotations

import copy
import json
import os
from types import SimpleNamespace

import pytest
from django.db import connection
from django.utils import timezone

from apps.agents import app_entries
from apps.agents.credentials import vault_members, workspace_vaults
from apps.agents.models import Vault, VaultKeyWrap, VaultSecret
from apps.passkeys.models import UserVaultKeyset
from apps.passkeys.testing import give_vault_key, grant_step_up
from apps.workspace_apps import manifest as mf
from apps.workspace_apps import encrypted_records, services, template_diff
from apps.workspace_apps.agent_host import Host
from apps.workspace_apps.models import AppInstallation, AppRecord, AppRecordEvent, AppEmail, AppRoleGrant
from apps.workspaces.models import WorkspaceMembership
from cryptography.hazmat.primitives.asymmetric import ec
from tests.fixtures.vault_zk import ref
from tests.fixtures.workspace_apps import BASE, J, _act, _client
from tests.fixtures.accounts import user_with_password as _user

pytestmark = pytest.mark.django_db

APP = {
    "key": "ledger", "name": "Ledger", "version": "1",
    "roles": {"keeper": {"description": "Reads and writes the ledger"}},
    "collections": {
        "entry": {"read": "keeper", "encrypted": True,
                  "fields": {"title": {"type": "text", "required": True}, "amount": {"type": "number"},
                             "rows": {"type": "json", "max_kb": 256}}},
        "note": {"read": "member", "fields": {"body": {"type": "text"}}},
    },
    "actions": {
        "add_entry": {"role": "keeper", "op": "create", "collection": "entry", "input": ["title", "amount", "rows"]},
        "edit_entry": {"role": "keeper", "op": "update", "collection": "entry", "input": ["title", "amount", "rows"]},
        "drop_entry": {"role": "keeper", "op": "delete", "collection": "entry", "bulk": True},
        "add_note": {"role": "member", "op": "create", "collection": "note", "input": ["body"]},
    },
    "pages": [{"slug": "home", "title": "Home", "audience": "member", "role": "keeper",
               "code": "function View() { return <div/>; }"}],
    "fixtures": {"entry": [{"title": "Sample", "amount": 1}]},
}
S = f"{BASE}/ledger"
V = f"{S}/vault"
MARK = "PLAINTEXT-MARKER-71"


def _with(change, m=APP):
    m = copy.deepcopy(m)
    change(m)
    return m


def _install(world, m=APP):
    r = _client(world["admin"]).post("/api/workspace-apps/dimagi/", {"manifest": m}, content_type=J)
    assert r.status_code == 201, r.content
    return AppInstallation.objects.get(workspace_id="dimagi", key="ledger")


def _give(inst, user, by):
    AppRoleGrant.objects.create(installation=inst, user=user, role="keeper", granted_by=by)


def _keyset(user):
    priv = give_vault_key(user)
    UserVaultKeyset.objects.filter(user=user).update(seals=[{"alg": "recovery"}])
    return priv


def _browser(user):
    c = _client(user)
    grant_step_up(c)
    return c


class Holder:
    """One person's browser: their key, and what they opened with it."""

    def __init__(self, inst, user, priv):
        self.user, self.priv, self.client = user, priv, _browser(user)
        self.bind = workspace_vaults.binding_id(inst.vault)

    def wrap(self, vk, kv, user=None, pub=None):
        user = user or self.user
        return {"kind": "member", "target": str(user.pk), "wrap": ref.wrap_ecdh_es(
            vk, pub or self.priv.public_key(), ref.member_info(self.bind, kv, str(user.pk)),
            ec.generate_private_key(ec.SECP256R1()), os.urandom(12))}

    def value(self, vk, name, kv, plain):
        return {"name": name, "value_zk": ref.encrypt_value(vk, self.bind, name, kv, plain, os.urandom(12))}

    def set_up(self):
        vk, dk = os.urandom(32), os.urandom(32)
        return vk, dk, self.client.post(f"{V}/enable", {"kv": 1, "wraps": [self.wrap(vk, 1)], "values": [
            self.value(vk, "~data-key-1", 1, ref.b64u(dk)),
            self.value(vk, "~approved-version", 1, json.dumps({"version": 1}))]}, content_type=J)

    def open(self):
        """(vault key, {n: data key}) from what the server serves, or an error when this person has no copy."""
        z = self.client.get(V).json()["zk"]
        mine = [w for w in z["wraps"] if w["target"] == str(self.user.pk) and w["kv"] == z["kv"]]
        assert mine, "no copy of the key"
        vk = ref.unwrap_ecdh_es(mine[0]["wrap"], self.priv, ref.member_info(self.bind, z["kv"], str(self.user.pk)))
        return vk, {int(n.rsplit("-", 1)[1]): ref.unb64u(ref.decrypt_value(vk, self.bind, n, z["kv"], v))
                    for n, v in z["values"].items() if n.startswith("~data-key-")}

    def seal(self, dk, n, data, uid=None, collection="entry", **extra):
        uid = uid or ref.b64u(os.urandom(16))
        return {"_sealed": ref.encrypt_value(dk, self.bind, f"~record/{collection}/{uid}", n, json.dumps(data),
                                             os.urandom(12)), "_uid": uid, "_dk": n, **extra}

    def read(self, dks, row, collection="entry"):
        return json.loads(ref.decrypt_value(dks[row["_dk"]], self.bind, f"~record/{collection}/{row['_uid']}",
                                            row["_dk"], row["_sealed"]))

    def rows(self):
        r = self.client.get(f"{S}/query?collection=entry&limit=2000")
        assert r.status_code == 200, r.content
        return r.json()


@pytest.fixture()
def ledger(world):
    inst = _install(world)
    _give(inst, world["editor"], world["admin"])
    me = Holder(inst, world["editor"], _keyset(world["editor"]))
    vk, dk, r = me.set_up()
    assert r.status_code == 200, r.content
    inst.refresh_from_db()
    return SimpleNamespace(inst=inst, me=me, vk=vk, dk=dk, **world)


def _add(w, data, **kw):
    r = _act(w.me.client, "add_entry", w.me.seal(w.dk, 1, data, **kw), base=S)
    assert r.status_code == 200, r.content
    return r.json()


# --- what the server holds -------------------------------------------------------------------


def test_a_record_is_ciphertext_everywhere_in_the_database_and_opens_for_the_holder(ledger):
    row = _add(ledger, {"title": MARK, "amount": 12.5})
    edited = _act(ledger.me.client, "edit_entry", ledger.me.seal(
        ledger.dk, 1, {"title": f"{MARK}-2"}, uid=row["_uid"], _updated_at=row["updated_at"]), record=row["id"], base=S)
    assert edited.status_code == 200, edited.content
    _, dks = ledger.me.open()
    assert [ledger.me.read(dks, r) for r in ledger.me.rows()] == [{"title": f"{MARK}-2"}]
    with connection.cursor() as cur:
        for table in ("workspace_apps_apprecord", "workspace_apps_apprecordevent", "agents_vaultsecret"):
            cur.execute(f"SELECT * FROM {table}")  # noqa: S608 — the three names above
            assert MARK not in str(cur.fetchall()), table
    events = list(AppRecordEvent.objects.filter(record_ref=row["id"]).values_list("op", "changes", "actor_label"))
    assert {(op, who) for op, _, who in events} == {("create", ledger.editor.email), ("update", ledger.editor.email)}
    assert all(c == {} for _, c, _ in events)


@pytest.mark.parametrize("body", [
    {"title": MARK},
    {"_sealed": MARK, "_uid": "a" * 22, "_dk": 1},
    {"_sealed": "zk1:AAAA", "_uid": "a" * 22, "_dk": 1},
    {"_sealed": "zk1:" + "A" * 80, "_uid": "short", "_dk": 1},
    {"_sealed": "zk1:" + "A" * 80, "_uid": "a" * 22, "_dk": 1, "title": MARK},
])
def test_anything_but_a_sealed_record_is_refused(ledger, body):
    assert _act(ledger.me.client, "add_entry", body, base=S).status_code == 422
    assert not AppRecord.objects.filter(installation=ledger.inst, space="live").exists()


def test_nothing_is_stored_before_encryption_is_set_up(world):
    inst = _install(world)
    _give(inst, world["editor"], world["admin"])
    r = _act(_client(world["editor"]), "add_entry", {"title": MARK}, base=S)
    assert r.status_code == 409 and "not set up" in r.content.decode()
    assert not AppRecord.objects.filter(installation=inst, space="live").exists()


def test_two_people_changing_one_record_never_lose_a_change(ledger):
    row = _add(ledger, {"title": "a"})
    seal = lambda t, at: ledger.me.seal(ledger.dk, 1, {"title": t}, uid=row["_uid"], _updated_at=at)  # noqa: E731
    first = _act(ledger.me.client, "edit_entry", seal("b", row["updated_at"]), record=row["id"], base=S)
    assert first.status_code == 200
    late = _act(ledger.me.client, "edit_entry", seal("c", row["updated_at"]), record=row["id"], base=S)
    assert late.status_code == 409
    assert _act(ledger.me.client, "edit_entry", ledger.me.seal(ledger.dk, 1, {"title": "x"}, uid=row["_uid"]),
                record=row["id"], base=S).status_code == 409  # one that does not say what it read
    _, dks = ledger.me.open()
    assert ledger.me.read(dks, ledger.me.rows()[0]) == {"title": "b"}


def test_a_delete_and_a_bulk_delete_need_no_key(ledger):
    ids = [_add(ledger, {"title": str(i)})["id"] for i in range(3)]
    assert _act(ledger.me.client, "drop_entry", {}, record=ids[0], base=S).status_code == 200
    r = ledger.me.client.post(f"{S}/actions/drop_entry/bulk", {"records": ids[1:]}, content_type=J)
    assert r.json()["done"] == ids[1:] and ledger.me.rows() == []


def test_the_server_refuses_to_match_or_order_on_what_it_cannot_read(ledger):
    q = f"{S}/query?collection=entry"
    assert ledger.me.client.get(f'{q}&where={{"title":"a"}}').status_code == 422
    assert ledger.me.client.get(f"{q}&order=amount").status_code == 422
    row = _add(ledger, {"title": "a"})
    assert [r["id"] for r in ledger.me.client.get(f'{q}&where={{"id":{row["id"]}}}').json()] == [row["id"]]


def test_a_draft_keeps_its_sample_records_clear_and_apart(ledger):
    services.start_draft(ledger.inst, user=ledger.admin)
    d = services.open_draft(ledger.inst)
    rows = _client(ledger.admin).get(f"{S}/query?collection=entry&draft={d.pk}").json()
    assert [r["title"] for r in rows] == ["Sample"]


# --- who may hold the key --------------------------------------------------------------------


def test_a_role_alone_opens_nothing_until_a_holder_lets_them_in(ledger):
    """An admin can give themselves the role; that makes them wait, not read."""
    _add(ledger, {"title": MARK})
    _give(ledger.inst, ledger.admin, ledger.admin)
    boss = Holder(ledger.inst, ledger.admin, _keyset(ledger.admin))
    z = boss.client.get(V).json()["zk"]
    assert [p["target"] for p in z["pending"]] == [str(ledger.admin.pk)]
    with pytest.raises(AssertionError, match="no copy"):
        boss.open()
    # Nor can they write themselves a copy of a key of their own, replace the key, or approve a version.
    fake = os.urandom(32)
    assert boss.client.post(f"{V}/wraps", {"kv": 1, "wraps": [boss.wrap(fake, 1)]}, content_type=J).status_code == 403
    values = [boss.value(fake, n, 2, "x") for n in ("~data-key-1", "~data-key-2", "~approved-version")]
    assert boss.client.post(f"{V}/rotate", {"new_kv": 2, "wraps": [boss.wrap(fake, 2)], "values": values},
                            content_type=J).status_code == 403
    assert boss.client.put(f"{V}/approved-version", {"kv": 1, "values": [
        {**boss.value(fake, "~approved-version", 1, "x"), "expect": ""}]}, content_type=J).status_code == 403
    assert boss.client.post(f"{V}/reseal", {"records": []}, content_type=J).status_code == 403

    r = ledger.me.client.post(f"{V}/wraps", {"kv": 1, "wraps": [
        ledger.me.wrap(ledger.vk, 1, ledger.admin, boss.priv.public_key())]}, content_type=J)
    assert r.status_code == 200, r.content
    _, dks = boss.open()
    assert boss.read(dks, boss.rows()[0]) == {"title": MARK}


def test_someone_without_the_role_sees_no_key_and_no_record(ledger):
    for user in (ledger.viewer, ledger.admin):
        c = _browser(user)
        assert c.get(V).status_code == 403
        assert c.get(f"{S}/query?collection=entry").status_code == 403
        assert not c.get(S).json()["needs_key"]
    assert _client(ledger.outsider).get(V).status_code == 404
    assert ledger.me.client.get(S).json()["needs_key"]


def test_an_agents_login_and_a_machine_never_qualify(ledger):
    from apps.agents.models import Agent

    login = _user("robot")
    WorkspaceMembership.objects.create(user=login, workspace=ledger.ws, role=WorkspaceMembership.EDITOR)
    Agent.objects.create(slug="robot", name="Robot", workspace=ledger.ws, owner=ledger.admin, user=login)
    _give(ledger.inst, login, ledger.admin)
    give_vault_key(login)
    assert login.pk not in vault_members.member_ids(ledger.inst.vault)
    assert workspace_vaults.eligible_device_keys(ledger.inst.vault) == []
    wrap = {"kind": "device", "target": "0" * 8 + "-0000-4000-8000-" + "0" * 12, "wrap": {"alg": "ecdh-es"}}
    assert ledger.me.client.post(f"{V}/wraps", {"kv": 1, "wraps": [wrap]}, content_type=J).status_code == 422


def test_a_key_change_takes_a_passkey_and_never_a_token(ledger, world):
    c = _client(ledger.editor)
    r = c.post(f"{V}/wraps", {"kv": 1, "wraps": []}, content_type=J)
    assert r.status_code == 403 and r.json()["error"] == "step_up_required"


def test_an_app_vault_is_in_no_workspace_vault_list_or_route(ledger):
    _add(ledger, {"title": "a"})
    c = _browser(ledger.admin)
    assert c.get("/api/workspaces/dimagi/vaults").json() == []
    assert c.get(f"/api/vaults/{ledger.inst.vault_id}/zk?values=true").status_code == 404


def test_an_agent_is_told_it_cannot_read_or_write_it(ledger):
    host = Host()
    assert host.describe("dimagi", "ledger", ledger.editor)["collections"]["entry"]["encrypted"] is True
    with pytest.raises(app_entries.Refused, match="encrypted"):
        host.query("dimagi", "ledger", ledger.editor, collection="entry", where=None, order="", limit=10)
    with pytest.raises(app_entries.Refused, match="encrypted"):
        host.act("dimagi", "ledger", ledger.editor, None, action="add_entry", record=None, input={"title": "x"},
                 params=None)


# --- changing the key ------------------------------------------------------------------------


def _rotate(w, me=None, wraps=None):
    me = me or w.me
    old, dks = me.open()
    z = me.client.get(V).json()
    vk, dk, n, kv = os.urandom(32), os.urandom(32), z["data_key"] + 1, z["zk"]["kv"] + 1
    values = [me.value(vk, f"~data-key-{i}", kv, ref.b64u(k)) for i, k in dks.items()]
    values += [me.value(vk, f"~data-key-{n}", kv, ref.b64u(dk)), me.value(vk, "~approved-version", kv, '{"version": 1}')]
    r = me.client.post(f"{V}/rotate", {"new_kv": kv, "wraps": wraps(vk, kv) if wraps else [me.wrap(vk, kv)],
                                       "values": values}, content_type=J)
    return vk, dk, n, r


def _reseal_all(me, dks, n):
    for _ in range(5):
        todo = me.client.get(f"{V}/reseal").json()
        if not todo:
            return
        records = []
        for t in todo:
            d = t["data"]
            plain = me.read(dks, d) if "_sealed" in d else d
            records.append({"id": t["id"], "input": me.seal(dks[n], n, plain, uid=d.get("_uid"), _updated_at=t["updated_at"])})
        r = me.client.post(f"{V}/reseal", {"records": records}, content_type=J)
        assert r.status_code == 200, r.content
        out = r.json()
    return out


def test_an_app_member_with_several_roles_may_hold_the_key_while_any_of_them_reads(world):
    """Eligible while one role reads; the holders are asked to change the key only once none does."""
    def two(m):
        m["roles"].update(auditor={"description": "Reads"}, helper={"description": "Neither"})
        m["collections"]["entry"]["read_also"] = ["auditor"]
    inst = _install(world, _with(two))
    _give(inst, world["editor"], world["admin"])
    me = Holder(inst, world["editor"], _keyset(world["editor"]))
    vk, _, r = me.set_up()
    assert r.status_code == 200, r.content
    row = WorkspaceMembership.objects.create(user=world["outsider"], workspace_id="dimagi", role=WorkspaceMembership.GUEST,
                                             scope={"apps": {"ledger": ["auditor", "helper", "keeper"]}})
    them = Holder(inst, world["outsider"], _keyset(world["outsider"]))
    assert world["outsider"] in encrypted_records.people(inst.vault)
    assert me.client.post(f"{V}/wraps", {"kv": 1, "wraps": [me.wrap(vk, 1, world["outsider"], them.priv.public_key())]},
                          content_type=J).status_code == 200
    for roles, opens in ((["helper", "keeper"], True), (["auditor"], True), ("auditor", True), (["helper"], False)):
        row.scope = {"apps": {"ledger": roles}}
        row.save(update_fields=["scope"])
        assert (world["outsider"] in encrypted_records.people(inst.vault)) is opens, roles
        assert them.client.get(V).status_code == (200 if opens else 403), roles
        assert me.client.get(V).json()["zk"]["rotation_recommended"] is not opens, roles


def test_someone_removed_keeps_a_key_that_opens_nothing_after_the_change(ledger):
    row = _add(ledger, {"title": "before"})
    _give(ledger.inst, ledger.admin, ledger.admin)
    ex = Holder(ledger.inst, ledger.admin, _keyset(ledger.admin))
    ledger.me.client.post(f"{V}/wraps", {"kv": 1, "wraps": [
        ledger.me.wrap(ledger.vk, 1, ledger.admin, ex.priv.public_key())]}, content_type=J)
    kept_vk, kept = ex.open()
    AppRoleGrant.objects.filter(installation=ledger.inst, user=ledger.admin).delete()
    assert ex.client.get(V).status_code == 403
    assert ledger.me.client.get(V).json()["zk"]["rotation_recommended"]

    vk, dk, n, r = _rotate(ledger)
    assert r.status_code == 200, r.content
    assert (r.json()["data_key"], r.json()["stale"]) == (2, 1)
    # A page still on the old data key cannot save under it.
    assert _act(ledger.me.client, "add_entry", ledger.me.seal(ledger.dk, 1, {"title": "x"}), base=S).status_code == 409
    _, dks = ledger.me.open()
    _reseal_all(ledger.me, dks, n)
    stored = AppRecord.objects.get(pk=row["id"]).data
    assert stored["_dk"] == 2 and ledger.me.read({2: dk}, stored) == {"title": "before"}
    for key in (kept[1], kept_vk):
        with pytest.raises(Exception):  # noqa: B017, PT011 — whatever the cipher raises
            ref.decrypt_value(key, ex.bind, f"~record/entry/{stored['_uid']}", 2, stored["_sealed"])
    names = set(VaultSecret.objects.filter(vault=ledger.inst.vault).values_list("name", flat=True))
    assert names == {"~data-key-2", "~approved-version"}  # the old data key went with its last record


def test_a_key_change_may_not_leave_out_a_holder_who_still_qualifies(ledger):
    _give(ledger.inst, ledger.admin, ledger.admin)
    boss = Holder(ledger.inst, ledger.admin, _keyset(ledger.admin))
    ledger.me.client.post(f"{V}/wraps", {"kv": 1, "wraps": [
        ledger.me.wrap(ledger.vk, 1, ledger.admin, boss.priv.public_key())]}, content_type=J)
    assert _rotate(ledger)[3].status_code == 422
    assert VaultKeyWrap.objects.filter(vault=ledger.inst.vault, kv=1).count() == 2


def test_resealing_never_changes_a_record_already_under_the_current_key(ledger):
    row = _add(ledger, {"title": "a"})
    r = ledger.me.client.post(f"{V}/reseal", {"records": [{"id": row["id"], "input": ledger.me.seal(
        ledger.dk, 1, {"title": "b"}, uid=row["_uid"], _updated_at=row["updated_at"])}]}, content_type=J)
    assert r.json()["done"] == 0
    assert AppRecord.objects.get(pk=row["id"]).data["_sealed"] == row["_sealed"]


# --- a holder replaces their own vault key ---------------------------------------------------


def _replace_vault_key(who, priv, **body):
    """`who`'s browser puts `priv` in place of their vault key, sealed by a passphrase."""
    seal = ref.seal_user_key_2skd(os.urandom(32), str(who.user.pk), "a passphrase", os.urandom(16), os.urandom(16), os.urandom(12))
    return who.client.put("/api/vault/keyset", {"public_jwk": ref.jwk(priv.public_key()), "replace": True,
                                                "seals": [seal], **body}, content_type=J)


def _carried(who, priv, to=None):
    """`who`'s copy of the app's key, opened with their vault key and wrapped to the new one, `priv`."""
    [held] = who.client.get("/api/vault/app-keys").json()
    assert held["binding_id"] == who.bind
    vk = ref.unwrap_ecdh_es(held["wrap"], who.priv, ref.member_info(who.bind, held["kv"], str(who.user.pk)))
    return {"vault_id": held["vault_id"], "kv": held["kv"],
            "wrap": who.wrap(vk, held["kv"], pub=(to or priv).public_key())["wrap"]}


def _new_key():
    return ec.generate_private_key(ec.SECP256R1())


def test_the_only_holder_does_not_lose_the_data_unasked(ledger):
    row = _add(ledger, {"title": MARK})
    [held] = ledger.me.client.get("/api/vault/app-keys").json()
    assert (held["name"], held["workspace"], held["others"]) == ("Ledger", "dimagi", [])
    r = _replace_vault_key(ledger.me, _new_key())
    assert (r.status_code, r.json()["error"]) == (409, "app_data_at_stake"), r.content
    assert "Ledger" in r.json()["detail"]
    _, dks = ledger.me.open()  # their key and their copy are as they were
    assert ledger.me.read(dks, row) == {"title": MARK}
    assert _replace_vault_key(ledger.me, _new_key(), leave_app_data=True).status_code == 200
    assert not VaultKeyWrap.objects.filter(vault=ledger.inst.vault).exists()


def test_a_copy_sent_with_the_new_vault_key_opens_the_same_data(ledger):
    row = _add(ledger, {"title": MARK})
    priv = _new_key()
    r = _replace_vault_key(ledger.me, priv, app_copies=[_carried(ledger.me, priv)])
    assert r.status_code == 200, r.content
    ledger.me.priv = priv
    _, dks = ledger.me.open()
    assert ledger.me.read(dks, row) == {"title": MARK}


def test_a_copy_that_would_not_fit_the_new_key_changes_nothing(ledger):
    priv, other = _new_key(), _new_key()
    good = _carried(ledger.me, priv)
    for bad in ([_carried(ledger.me, priv, to=other) | {"kv": 7}], [good, good],
                [good | {"vault_id": "00000000-0000-0000-0000-000000000000"}]):
        assert _replace_vault_key(ledger.me, priv, app_copies=bad).status_code in (409, 422)
        ledger.me.open()


def test_with_another_holder_a_new_vault_key_waits_to_be_let_in(ledger):
    _give(ledger.inst, ledger.admin, ledger.admin)
    boss = Holder(ledger.inst, ledger.admin, _keyset(ledger.admin))
    r = ledger.me.client.post(f"{V}/wraps", {"kv": 1, "wraps": [
        ledger.me.wrap(ledger.vk, 1, ledger.admin, boss.priv.public_key())]}, content_type=J)
    assert r.status_code == 200, r.content
    assert ledger.me.client.get("/api/vault/app-keys").json()[0]["others"] == [ledger.admin.email]
    assert boss.client.get("/api/vault/app-keys").json()[0]["others"] == [ledger.me.user.email]
    assert _replace_vault_key(ledger.me, _new_key()).status_code == 200
    pending = boss.client.get(V).json()["zk"]["pending"]
    assert str(ledger.me.user.pk) in [p["target"] for p in pending]
    # Now the last one: someone waiting is not someone who can let them back in.
    assert _replace_vault_key(boss, _new_key()).status_code == 409
    # A copy made for the key they had before is refused: it would open for nobody and stop a good one.
    stale = boss.wrap(ledger.vk, 1, ledger.me.user, ledger.me.priv.public_key()) | {"recipient_jkt": ref.jkt(ledger.me.priv.public_key())}
    r = boss.client.post(f"{V}/wraps", {"kv": 1, "wraps": [stale]}, content_type=J)
    assert (r.status_code, r.json()["error"]) == (409, "zk_recipient_changed"), r.content


def test_a_role_taken_away_for_a_while_does_not_cost_the_only_copy(ledger):
    row = _add(ledger, {"title": MARK})
    AppRoleGrant.objects.filter(installation=ledger.inst, user=ledger.me.user).delete()
    assert ledger.me.client.get(V).status_code == 403
    priv = _new_key()
    assert _replace_vault_key(ledger.me, priv).status_code == 409
    assert _replace_vault_key(ledger.me, priv, app_copies=[_carried(ledger.me, priv)]).status_code == 200
    ledger.me.priv = priv
    assert ledger.me.client.get(V).status_code == 403  # the copy opens nothing without the role
    _give(ledger.inst, ledger.me.user, ledger.admin)
    _, dks = ledger.me.open()
    assert ledger.me.read(dks, row) == {"title": MARK}


# --- turning it on and off -------------------------------------------------------------------


def test_records_saved_before_are_sealed_and_their_history_emptied(world):
    clear = _with(lambda m: m["collections"]["entry"].pop("encrypted"))
    inst = _install(world, clear)
    _give(inst, world["editor"], world["admin"])
    c = _client(world["editor"])
    for i in range(2):
        assert _act(c, "add_entry", {"title": f"{MARK}{i}"}, base=S).status_code == 200
    gone = _act(c, "add_entry", {"title": f"{MARK}-gone"}, base=S).json()["id"]
    assert _act(c, "drop_entry", {}, record=gone, base=S).status_code == 200

    services.release(inst, manifest=_with(lambda m: m.update(version="2")), user=world["admin"], may_widen=True)
    inst.refresh_from_db()
    me = Holder(inst, world["editor"], _keyset(world["editor"]))
    _, dk, r = me.set_up()
    assert (r.status_code, r.json()["clear"]) == (200, 2)
    before = dict(AppRecord.objects.filter(installation=inst).values_list("pk", "updated_at"))
    _reseal_all(me, {1: dk}, 1)
    assert sorted(me.read({1: dk}, r)["title"] for r in me.rows()) == [f"{MARK}0", f"{MARK}1"]
    assert dict(AppRecord.objects.filter(installation=inst).values_list("pk", "updated_at")) == before
    assert MARK not in str(list(AppRecord.objects.filter(installation=inst).values()))
    events = AppRecordEvent.objects.filter(installation=inst)
    assert MARK not in str(list(events.values())) and events.count() == 4


def test_a_version_cannot_stop_encrypting_what_is_stored(ledger):
    clear = _with(lambda m: (m["collections"]["entry"].pop("encrypted"), m.update(version="2")))
    assert any("stops encrypting" in c for c in template_diff.changes(mf.validate(APP), mf.validate(clear)))
    row = _add(ledger, {"title": "a"})
    with pytest.raises(services.Refused, match="holds encrypted records"):
        services.release(ledger.inst, manifest=clear, user=ledger.admin, may_widen=True)
    _act(ledger.me.client, "drop_entry", {}, record=row["id"], base=S)
    services.release(ledger.inst, manifest=clear, user=ledger.admin, may_widen=True)


def test_a_version_cannot_drop_a_collection_that_holds_sealed_records(ledger):
    """Its records would sit under a data key the next key change deletes."""
    two = _with(lambda m: (m["collections"].update(plan={"read": "keeper", "encrypted": True, "fields": {"x": {"type": "text"}}}),
                           m["actions"].update(add_plan={"role": "keeper", "op": "create", "collection": "plan", "input": ["x"]}),
                           m.update(version="2")))
    services.release(ledger.inst, manifest=two, user=ledger.admin, may_widen=True)
    r = _act(ledger.me.client, "add_plan", ledger.me.seal(ledger.dk, 1, {"x": MARK}, collection="plan"), base=S)
    assert r.status_code == 200, r.content
    with pytest.raises(services.Refused, match="plan holds encrypted records"):
        services.release(ledger.inst, manifest=_with(lambda m: m.update(version="3")), user=ledger.admin, may_widen=True)
    with pytest.raises(services.Refused, match="plan holds encrypted records"):
        services.rollback(ledger.inst, number=1, user=ledger.admin, may_widen=True)


def test_turning_it_on_empties_held_emails_and_the_history_of_deleted_records(ledger):
    """`note` is encrypted later, when its only remaining trace is history and an email not sent yet."""
    c = _client(ledger.editor)
    kept, gone = (_act(c, "add_note", {"body": f"{MARK}{i}"}, base=S).json()["id"] for i in range(2))
    held = AppEmail.objects.create(installation=ledger.inst, record_id=kept, action="add_note", to="a@dimagi.com",
                                   to_hash="x", subject=MARK, body=MARK, send_at=timezone.now())
    AppRecordEvent.objects.create(installation=ledger.inst, record_ref=gone, collection="note", action="x", op="delete",
                                  changes={"body": MARK})
    AppRecord.objects.filter(pk=gone).delete()

    def encrypt(m):
        m["collections"]["note"].update(read="keeper", encrypted=True)
        m["actions"]["add_note"].update(role="keeper")
        m.update(version="2")
    services.release(ledger.inst, manifest=_with(encrypt), user=ledger.admin, may_widen=True)
    ledger.inst.refresh_from_db()
    _reseal_all(ledger.me, {1: ledger.dk}, 1)
    assert MARK not in str(list(AppRecordEvent.objects.filter(installation=ledger.inst).values()))
    held.refresh_from_db()
    assert (held.state, held.to, held.subject, held.body) == ("cancelled", "", "", "")

    # With no record left at all, going live is what empties it.
    more = _with(encrypt)
    more["collections"]["old"] = {"read": "keeper", "fields": {"x": {"type": "text"}}}
    more["version"] = "3"
    services.release(ledger.inst, manifest=more, user=ledger.admin, may_widen=True)
    AppRecordEvent.objects.create(installation=ledger.inst, record_ref=1, collection="old", action="x", op="delete",
                                  changes={"x": MARK})
    more["collections"]["old"]["encrypted"] = True
    more["version"] = "4"
    services.release(ledger.inst, manifest=more, user=ledger.admin, may_widen=True)
    assert MARK not in str(list(AppRecordEvent.objects.filter(installation=ledger.inst).values()))


def test_a_collection_whose_records_hold_files_is_not_encrypted_around_them(world):
    with_file = _with(lambda m: (m["collections"]["entry"].pop("encrypted"),
                                 m["collections"]["entry"]["fields"].update(doc={"type": "file"})))
    inst = _install(world, with_file)
    AppRecord.objects.create(installation=inst, collection="entry", data={"title": "a", "doc": 7})
    with pytest.raises(services.Refused, match="records with files"):
        services.release(inst, manifest=_with(lambda m: m.update(version="2")), user=world["admin"], may_widen=True)


def test_one_record_that_cannot_be_replaced_holds_up_no_other(ledger):
    ids = sorted(_add(ledger, {"title": str(i)})["id"] for i in range(3))
    assert _rotate(ledger)[3].status_code == 200
    page = lambda after: [r["id"] for r in ledger.me.client.get(f"{V}/reseal?after={after}").json()]  # noqa: E731
    assert (page(0), page(ids[0]), page(ids[2])) == (ids, ids[1:], [])


def test_a_new_unencrypted_place_beside_encrypted_data_is_an_admins_to_publish():
    more = _with(lambda m: m["collections"].update(copy={"read": "keeper", "fields": {"x": {"type": "text"}}}))
    assert any("stored unencrypted" in c for c in template_diff.changes(mf.validate(APP), mf.validate(more)))


def test_a_holder_approves_a_version_and_a_stale_approval_is_refused(ledger):
    services.release(ledger.inst, manifest=_with(lambda m: m.update(version="2")), user=ledger.admin, may_widen=True)
    z = ledger.me.client.get(V).json()
    assert z["version"]["number"] == 2
    held = z["zk"]["values"]["~approved-version"]
    assert json.loads(ref.decrypt_value(ledger.vk, ledger.me.bind, "~approved-version", 1, held)) == {"version": 1}
    put = lambda expect: ledger.me.client.put(f"{V}/approved-version", {"kv": 1, "values": [  # noqa: E731
        {**ledger.me.value(ledger.vk, "~approved-version", 1, '{"version": 2}'), "expect": expect}]}, content_type=J)
    from apps.agents.credentials.vault_engine import value_digest

    assert put(value_digest(held)).status_code == 200
    assert put(value_digest(held)).status_code == 409
    other = {"kv": 1, "values": [{**ledger.me.value(ledger.vk, "~data-key-1", 1, "x"), "expect": ""}]}
    assert ledger.me.client.put(f"{V}/approved-version", other, content_type=J).status_code == 422


def test_removing_the_app_removes_its_key(ledger):
    vault = ledger.inst.vault_id
    assert _client(ledger.admin).delete(S).status_code == 204
    assert not Vault.objects.filter(pk=vault).exists()


def test_a_subject_export_says_what_it_could_not_search(ledger):
    out = services.subject_export(ledger.inst, email="someone@dimagi.com")
    assert out["not_searched_encrypted"] == ["entry"]


def test_people_follows_the_roles_that_read(world):
    inst = _install(world)
    assert encrypted_records.people(inst.vault) == []
    _give(inst, world["viewer"], world["admin"])
    assert [u.pk for u in encrypted_records.people(inst.vault)] == [world["viewer"].pk]


# --- the manifest ----------------------------------------------------------------------------


@pytest.mark.parametrize(("change", "says"), [
    (lambda m: m["collections"]["entry"].update(read="member"), "role of its own"),
    (lambda m: m["collections"]["entry"].update(public={"fields": ["title"]}), "no public projection"),
    (lambda m: m["collections"]["entry"].update(personal=True), "not personal"),
    (lambda m: (m["roles"].update(other={"description": "x"}), m["collections"].update(
        more={"read": "other", "encrypted": True, "fields": {"x": {"type": "text"}}})), "same roles must read"),
    (lambda m: m["collections"]["entry"]["fields"].update(doc={"type": "file"}), "holds no files"),
    (lambda m: m["collections"]["entry"]["fields"].update(n={"type": "ref", "collection": "note"}), "number field"),
    (lambda m: m["collections"]["note"]["fields"].update(e={"type": "ref", "collection": "entry"}), "number field"),
    (lambda m: m["collections"]["entry"]["fields"]["title"].update(read="keeper"), "one key opens"),
    (lambda m: m["actions"]["add_entry"].update(role="member"), "one that reads it"),
    (lambda m: m["actions"]["edit_entry"].update(input=["title"], set={"amount": 1}), "runs on the server"),
    (lambda m: m["actions"]["edit_entry"].update(when={"title": "a"}), "runs on the server"),
    (lambda m: m["actions"]["add_note"].update(then=[{"op": "create", "collection": "entry", "set": {"title": "a"}}]),
     "cannot write an encrypted"),
    (lambda m: m.update(retention=[{"name": "old", "collection": "entry", "after_days": 9, "anonymize": ["title"]}]),
     "only deletes"),
])
def test_what_needs_the_server_to_read_is_refused(change, says):
    with pytest.raises(ValueError, match=says):
        mf.validate(_with(change))


def test_retention_may_delete_by_age(ledger):
    mf.validate(_with(lambda m: m.update(retention=[{"name": "old", "collection": "entry", "after_days": 9, "delete": True}])))
