"""Encrypted collections: app records the server stores and cannot open.

A collection the manifest marks ``encrypted`` (`manifest._validate_encrypted`) keeps each LIVE record as one
sealed blob. canopy's page around the app's sandbox seals and opens it (`frontend/src/workspaceApps/sealedCalls.ts`);
the app's code calls `app.query` / `app.act` as for any collection and never holds a key.

* **A record** is `{"_sealed": "zk1:…", "_uid": …, "_dk": n}` in `AppRecord.data`: every field as JSON, AES-GCM under
  data key `n`, bound to the app's vault, the collection and the record's own `_uid` (docs/architecture/app-encryption.md).
* **The data keys** are values (`~data-key-<n>`) of the app's own `Vault` (kind `app`), under a vault key wrapped only to
  people. The rules for that key are every vault's (`vault_engine`); no machine or keeper is ever eligible.
* **Who may hold it** is `people`: whoever holds an app role that reads an encrypted collection. The role makes them
  eligible and opens nothing: a person who already holds the key lets them in from their own browser, after checking
  whose key it is. So nobody who can give roles can give themselves the data.
* **Which version may open it**: `~approved-version`, a value under the vault key, names the live version a holder
  looked at. The page opens nothing for a later one until a holder approves it, and the server cannot write that value.

What the server refuses: any live write that is not a sealed record under the current data key, at the `updated_at` the
writer read. A draft's test copy holds sample records only and is stored as they are.
"""
from __future__ import annotations

import re

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils.dateparse import parse_datetime

from apps.agents.credentials import vault_members, workspace_vaults, zk
from apps.agents.models import Vault, VaultSecret
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership

from . import access, paging, services
from .app_email import outbox
from .models import LIVE, AppEmail, AppInstallation, AppRecord, AppRecordEvent

SEALED_KEYS = frozenset({"_sealed", "_uid", "_dk"})
APPROVED_VERSION = "~approved-version"
DATA_KEY = "~data-key-"
_DATA_KEY = re.compile(r"^~data-key-([1-9][0-9]{0,5})$")
_UID = re.compile(r"^[A-Za-z0-9_-]{22}$")
#: One sealed record at most, in characters (Django refuses a body over DATA_UPLOAD_MAX_MEMORY_SIZE anyway).
MAX_SEALED = 1_500_000
#: Records one reseal call replaces at most.
MAX_RESEAL = 200


def collections(m: dict) -> set[str]:
    """The encrypted collections of a manifest."""
    return {c for c, spec in (m.get("collections") or {}).items() if spec.get("encrypted")}


def _reader_roles(m: dict) -> set[str]:
    return {r for c in collections(m) for r in (m["collections"][c]["read"], *(m["collections"][c].get("read_also") or []))}


# --- the vault, and who may hold its key -------------------------------------------------------


def ensure_vault(inst: AppInstallation, m: dict) -> None:
    """Give an app whose version declares an encrypted collection its vault (no key yet). Sets `inst.vault`;
    the caller saves."""
    if collections(m) and inst.vault_id is None:
        inst.vault = Vault.objects.create(workspace_id=inst.workspace_id, kind=Vault.APP, name=inst.name[:120])


def people(vault: Vault) -> list:
    """Everyone who may be given the key: the holders of a role that reads an encrypted collection of the live
    version. `vault_members` leaves out agents' logins."""
    inst = AppInstallation.objects.filter(vault=vault).select_related("workspace").first()
    if inst is None:
        return []
    needed = _reader_roles(inst.manifest)
    if not needed:
        return []
    named, teams = set(), set()
    for user_id, team_id in inst.grants.filter(role__in=needed).values_list("user_id", "team_id"):
        (teams if team_id else named).add(team_id or user_id)
    if any(((inst.manifest.get("roles") or {}).get(r) or {}).get("capability") for r in needed) or teams:
        named |= {row.user.pk for row in wsvc.effective_memberships(inst.workspace)}
    named |= set(WorkspaceMembership.objects.filter(workspace=inst.workspace, role=WorkspaceMembership.GUEST)
                 .values_list("user_id", flat=True))
    users = get_user_model().objects.filter(pk__in=named, is_active=True)
    return [u for u in users if access.roles_for(u, inst) & needed]


def is_eligible(inst: AppInstallation, user) -> bool:
    return inst.vault_id is not None and vault_members.role_of(inst.vault, user) is not None


def _require_holder(inst: AppInstallation, user) -> None:
    if workspace_vaults.my_wrap(inst.vault, user) is None:
        raise services.Refused("you do not hold this app's key, so you cannot change who does", status=403)


def current_data_key(vault: Vault) -> int:
    """The data key new records are sealed under: the highest one stored (0: none yet)."""
    names = VaultSecret.objects.filter(vault=vault).values_list("name", flat=True)
    return max((int(m.group(1)) for n in names if (m := _DATA_KEY.match(n))), default=0)


# --- records ------------------------------------------------------------------------------------


def _records(inst: AppInstallation):
    """Every live record of an encrypted collection, and any sealed one besides: a data key is deleted only once
    nothing is sealed under it, whatever the live version declares."""
    return AppRecord.objects.filter(Q(collection__in=collections(inst.manifest)) | Q(data__has_key="_sealed"),
                                    installation=inst, space=LIVE)


def _clear(inst: AppInstallation):
    """Records saved before their collection was encrypted."""
    return _records(inst).exclude(data__has_key="_sealed")


def _stale(inst: AppInstallation, dk: int):
    """Sealed records still under an earlier data key."""
    qs, key = services._data_keys(_records(inst).filter(data__has_key="_sealed"), "_dk")
    return qs.exclude(**{key("_dk"): dk})


def _envelope(raw: dict, dk: int) -> dict:
    """The sealed record in `raw`, checked in shape, or ValueError. The server cannot check more."""
    if set(raw) - {"_updated_at"} != SEALED_KEYS:
        raise ValueError("this collection is encrypted: canopy seals a record in the browser of someone who holds the "
                         "app's key, and takes nothing else for it")
    value, uid = raw["_sealed"], raw["_uid"]
    if not isinstance(value, str) or not value.startswith(zk.ZK_PREFIX) or len(value) > MAX_SEALED:
        raise ValueError(f"_sealed must be a {zk.ZK_PREFIX} value of at most {MAX_SEALED} characters")
    try:
        body = zk.b64u_bytes(value[len(zk.ZK_PREFIX):], "_sealed")
    except zk.ZkError as exc:
        raise ValueError(str(exc)) from exc
    if len(body) < zk.NONCE_LEN + zk.TAG_LEN:
        raise ValueError("_sealed is shorter than a nonce and a tag")
    if not isinstance(uid, str) or not _UID.match(uid):
        raise ValueError("_uid must be 22 base64url characters")
    if type(raw["_dk"]) is not int:
        raise ValueError("_dk must be the number of a data key")
    if raw["_dk"] != dk:
        raise services.Refused("this app's key was changed since you opened it: reload the page and unlock it again",
                               status=409)
    return {k: raw[k] for k in ("_sealed", "_uid", "_dk")}


def _require_read_version(rec: AppRecord, raw: dict) -> None:
    """The writer saw the record as it is now: the server cannot merge two changes it cannot read."""
    seen = raw.get("_updated_at")
    if not isinstance(seen, str) or parse_datetime(seen) != rec.updated_at:
        raise services.Refused("someone changed this record since it was read: reload and try again", status=409)


def _lock(inst: AppInstallation) -> tuple[Vault, int]:
    """The app's vault, locked, with its current data key: no record lands under a key being replaced."""
    vault = Vault.objects.select_for_update().get(pk=inst.vault_id) if inst.vault_id else None
    dk = current_data_key(vault) if vault is not None and vault.kv else 0
    if not dk:
        raise services.Refused("this app's encryption is not set up yet: someone with its role opens the app on canopy "
                               "and sets it up", status=409)
    return vault, dk


def read_page(inst: AppInstallation, collection: str, *, where: dict, order: str, limit: int, after: str,
              count: bool) -> paging.Page:
    """The stored rows, for the page to open. The server can only pick by id and by its own times, and order by
    them: matching or ordering on a field is the browser's (`sealedCalls.ts`)."""
    if set(where) - {"id", *paging.OWN_TIMES}:
        raise ValueError(f"'{collection}' is encrypted: the server cannot match on its fields")
    if order.lstrip("-") not in paging.OWN_TIMES:
        raise ValueError(f"'{collection}' is encrypted: order it by created_at or updated_at")
    qs = AppRecord.objects.filter(installation=inst, space=LIVE, collection=collection)
    for k, v in where.items():
        if k == "id":
            qs = qs.filter(pk__in=v) if isinstance(v, list) else qs.filter(pk=v)
        elif isinstance(v, dict):
            qs = qs.filter(paging.in_range(k, "time", k, v))
        else:
            raise ValueError(f"match {k} on a range: {{\"gte\": …, \"lt\": …}}")
    name = order.lstrip("-")
    return paging.page(qs, column=name, order=order, limit=limit, after=after, count=count, row=services._row,
                       value_of=lambda r: getattr(r, name).isoformat())


@transaction.atomic
def act(inst: AppInstallation, spec: dict, *, action: str, record_id: int | None, input: dict, params: dict | None,
        user) -> dict:
    """`services.act` on an encrypted collection, the role already checked: store the sealed record, or delete one."""
    if params:
        raise ValueError(f"'{action}' takes no param")
    if not getattr(user, "is_authenticated", False):
        raise services.Refused("sign in to use this app")
    coll, op = spec["collection"], spec["op"]
    _, dk = _lock(inst)
    if op == "delete":
        if input:
            raise ValueError(f"'{action}' takes no input")
    else:
        data = _envelope(input, dk)
    if op == "create":
        rec = AppRecord.objects.create(installation=inst, space=LIVE, collection=coll, data=data, created_by=user,
                                       created_by_label=user.email)
    else:
        rec = (AppRecord.objects.select_for_update()
               .filter(installation=inst, space=LIVE, collection=coll, pk=record_id or 0).first())
        if rec is None:
            raise services.Refused(f"no {coll} {record_id}", status=404)
        if op == "update":
            _require_read_version(rec, input)
            if rec.data.get("_uid", data["_uid"]) != data["_uid"]:
                raise ValueError("_uid is the record's own and never changes")
            rec.data = data
            rec.save()
    # Who did what and when; what it said is in no place but the record.
    AppRecordEvent.objects.create(installation=inst, space=LIVE, record=None if op == "delete" else rec,
                                  record_ref=rec.pk, collection=coll, action=action, op=op, changes={}, effects=[],
                                  actor=user, actor_label=user.email)
    if op == "delete":
        rec.delete()
        return {"id": record_id}
    rec.refresh_from_db()
    return services._row(rec)


def _scrub_history(inst: AppInstallation) -> None:
    """Empty what the history of these collections kept from before they were encrypted: the values an action wrote
    and the emails it sent, or was still to send. That each thing happened, when, and by whom stays."""
    outbox.forget(AppEmail.objects.filter(installation=inst, record__collection__in=collections(inst.manifest)))
    (AppRecordEvent.objects.filter(installation=inst, space=LIVE, collection__in=collections(inst.manifest))
     .filter(~Q(changes={}) | ~Q(effects=[])).update(changes={}, effects=[]))


@transaction.atomic
def reseal(inst: AppInstallation, *, records: list, user) -> dict:
    """Replace stored records with the same ones sealed under the current data key: those saved before the collection
    was encrypted, and those under an earlier key after a rotation. Leaves `updated_at` alone. Once nothing is under an
    earlier data key it is deleted, and once nothing is unencrypted the history's old values are emptied."""
    _require_holder(inst, user)
    vault, dk = _lock(inst)
    if len(records) > MAX_RESEAL:
        raise ValueError(f"at most {MAX_RESEAL} records at a time")
    rows = {r.pk: r for r in _records(inst).select_for_update().filter(pk__in=[r.id for r in records])}
    done = 0
    for item in records:
        rec = rows.get(item.id)
        if rec is None:
            continue  # deleted meanwhile
        if rec.data.get("_dk") == dk:
            continue  # already under the current key: changing what a record says is an action's, never this
        data = _envelope(item.input, dk)
        if parse_datetime(str(item.input.get("_updated_at"))) != rec.updated_at:
            continue  # changed meanwhile: it is read again on the next pass
        if rec.data.get("_uid", data["_uid"]) != data["_uid"]:
            raise ValueError("_uid is the record's own and never changes")
        AppRecord.objects.filter(pk=rec.pk).update(data=data)
        done += 1
    left = _settle(inst, vault, dk)
    return {"done": done, **left}


def _settle(inst: AppInstallation, vault: Vault, dk: int) -> dict:
    clear, stale = _clear(inst).count(), _stale(inst, dk).count()
    if not clear:
        _scrub_history(inst)
    if not stale:
        workspace_vaults.drop_values(vault, [f"{DATA_KEY}{n}" for n in range(1, dk)])
    return {"clear": clear, "stale": stale}


def to_reseal(inst: AppInstallation, *, user, after: int = 0, limit: int = 50) -> list[dict]:
    """Some of the records `reseal` still has to replace, as stored, with the collection each is in: those past id
    `after`, so one that cannot be replaced holds up no other."""
    _require_holder(inst, user)
    dk = current_data_key(inst.vault)
    ids = sorted([*_clear(inst).filter(pk__gt=after).order_by("pk").values_list("pk", flat=True)[:limit],
                  *_stale(inst, dk).filter(pk__gt=after).order_by("pk").values_list("pk", flat=True)[:limit]])[:limit]
    return [{"id": r.pk, "collection": r.collection, "updated_at": r.updated_at.isoformat(), "data": r.data}
            for r in AppRecord.objects.filter(pk__in=ids).order_by("pk")]


# --- the key ------------------------------------------------------------------------------------


def state(inst: AppInstallation, user) -> dict:
    """What a browser needs to open the app's data, for someone who may hold its key."""
    vault, live = inst.vault, inst.live
    dk = current_data_key(vault)
    return {
        "zk": workspace_vaults.state(vault, include_values=True), "data_key": dk,
        "clear": _clear(inst).count(), "stale": _stale(inst, dk).count() if dk else 0,
        "version": {"number": live.number, "note": live.note, "published_at": live.published_at,
                    "published_by": live.published_by.email if live.published_by_id else "",
                    "reach_changes": live.reach_changes or []},
    }


def _names(values: list) -> set[str]:
    return {(v.name or "").strip() for v in values}


def _people_only(wraps: list) -> None:
    if any(w.kind != "member" for w in wraps):
        raise zk.ZkError(422, "zk_invalid_target", "an app's key goes only to people, never to a machine")


@transaction.atomic
def enable(inst: AppInstallation, *, kv: int, wraps: list, values: list, user) -> None:
    """The app's first key, made in the browser of someone who may hold it, with its first data key."""
    _people_only(wraps)
    if _names(values) != {f"{DATA_KEY}1", APPROVED_VERSION}:
        raise zk.ZkError(422, "app_key_values", "send the first data key and the approved version")
    workspace_vaults.enable(inst.vault, kv=kv, wraps=wraps, values=values, user=user)
    inst.vault.refresh_from_db()
    _settle(inst, inst.vault, 1)


@transaction.atomic
def let_in(inst: AppInstallation, *, kv: int, wraps: list, user) -> None:
    """A holder gives people waiting for the key their copy. Never replaces one."""
    _require_holder(inst, user)
    _people_only(wraps)
    workspace_vaults.add_wraps(inst.vault, kv=kv, wraps=wraps, user=user, only_new=True)


@transaction.atomic
def rotate(inst: AppInstallation, *, new_kv: int, wraps: list, values: list, user) -> None:
    """A new vault key and a new data key, for the holders who still qualify. Records move to the new data key in
    batches after it (`reseal`); until then the earlier one stays, under the new vault key."""
    _require_holder(inst, user)
    _people_only(wraps)
    vault = Vault.objects.select_for_update().get(pk=inst.vault_id)
    dk = current_data_key(vault)
    have = set(VaultSecret.objects.filter(vault=vault).values_list("name", flat=True))
    if _names(values) != have | {f"{DATA_KEY}{dk + 1}"}:
        raise zk.ZkError(422, "app_key_values", "send every value the app's vault holds and one new data key")
    workspace_vaults.rotate(vault, new_kv=new_kv, wraps=wraps, values=values, user=user)
    _settle(inst, vault, dk + 1)


def approve_version(inst: AppInstallation, *, kv: int, values: list, user) -> None:
    """A holder's record of the live version they let open the data (the server cannot read or make it)."""
    _require_holder(inst, user)
    if _names(values) != {APPROVED_VERSION} or any(v.expect is None for v in values):
        raise zk.ZkError(422, "app_key_values", "send only the approved version, with the value it replaces (`expect`)")
    workspace_vaults.set_values(inst.vault, kv=kv, values=values, user=user)


def refuse_unsealing(inst: AppInstallation, m: dict) -> None:
    """A version may not leave stored records where they cannot be read, or unencrypted. It may not stop encrypting, or
    drop, a collection that holds sealed records; nor encrypt one whose records hold files, which stay as they are."""
    held = (AppRecord.objects.filter(installation=inst, space=LIVE, data__has_key="_sealed")
            .exclude(collection__in=collections(m)).values_list("collection", flat=True).distinct())
    if held:
        raise services.Refused(f"{', '.join(sorted(held))} holds encrypted records, so this version cannot remove it or "
                               "make it unencrypted: delete them first, or keep it encrypted", status=409)
    for c in sorted(collections(m) - collections(inst.manifest)):
        was = ((inst.manifest.get("collections") or {}).get(c) or {}).get("fields") or {}
        files = [f for f, spec in was.items() if spec.get("type") == "file"]
        rows = AppRecord.objects.filter(installation=inst, space=LIVE, collection=c).values_list("data", flat=True)
        if files and any(d.get(f) for d in rows.iterator() for f in files):
            raise services.Refused(f"{c} holds records with files, and a file is stored unencrypted, so this version "
                                   "cannot encrypt it: keep them in a collection of their own", status=409)


def went_live(inst: AppInstallation) -> None:
    """A version just went live. A collection it encrypts may hold no record any more, only a history that still says
    what they said, and nothing else would come by to empty it."""
    if inst.vault_id and collections(inst.manifest) and inst.vault.kv:
        _settle(inst, inst.vault, current_data_key(inst.vault))
