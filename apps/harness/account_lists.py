"""Account lists: one ordered list of Claude credentials that several cloud runners
read as their own (`RunnerAccountList`; docs/architecture/runner-fleets.md § Account lists).

An account list is shared by every runner on it, in whatever workspace tree each one
serves: an entry added, renamed, reordered or removed from any member's Credentials
tab changes it for all of them (`runners.list_owner`). Its VALUES are not shared
across trees. A vault never serves two isolation boundaries
(`workspace_vaults.isolation_boundary`), so a shared list keeps ONE VAULT PER WORKSPACE TREE
(`vault_in_tree`): the first runner of the list in a tree brings or gets that tree's
vault, every later one in the tree is attached to it, and each tree's vault holds its
own copy of each value — sealed by a person of that tree's vault in their browser, or
by one of its boxes after a sign-in. A runner of the list reads the list's names and
its own tree's values, so an entry with no value in its tree is one it skips.

How a runner comes onto a shared list:
* a fleet member, as it joins (`fleets.join` → `attach_member`);
* `share` — a cloud runner's own list becomes a new set, its entries and vault with it;
* `join` — a cloud runner with no list of its own reads an existing set.
Every runner on a shared list and the list itself have one owner: an isolation boundary is
one person's, so a shared list that crossed people could never share a vault anyway.
"""
from __future__ import annotations

from django.db import transaction

from apps.workspaces import services as wsvc

from . import runners as harness_runners
from .models import Runner, RunnerAccountList, RunnerLogin


class AccountListError(ValueError):
    """A shared list change that may not happen (see the message); `status` is the HTTP code."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _root(slug: str) -> str:
    return wsvc.tree_roots({slug}).get(slug, slug)


def vault_in_tree(alist: RunnerAccountList, workspace_slug: str):
    """The list's vault for the workspace tree `workspace_slug` is in, or None."""
    root = _root(workspace_slug)
    vaults = list(alist.vaults.all())
    roots = wsvc.tree_roots({v.workspace_id for v in vaults})
    return next((v for v in vaults if roots.get(v.workspace_id, v.workspace_id) == root), None)


def vaults_of(alist: RunnerAccountList) -> list:
    return list(alist.vaults.order_by("created_at"))


def attach_member(alist: RunnerAccountList, runner: Runner, *, by):
    """Serve `runner` from the list's vault for its tree: attach it to that vault, or —
    the list's first runner in the tree — make that vault (or adopt the runner's own,
    whose key it may already hold). The runner is then served by that vault ONLY: a
    second vault would hold values for names the list no longer has, and would be
    where a pasted value went first (`runners.open_runner_vault`).

    Raises `ZkError` when the vault may not serve it (another isolation boundary in
    the same tree: an agent's runner beside a tree's runner, a sensitive-data box beside one
    that is not); nothing is attached then."""
    from apps.agents.credentials import workspace_vaults  # noqa: PLC0415 — it imports harness.runners
    from apps.agents.models import VaultAttachment  # noqa: PLC0415 — with it

    with transaction.atomic():
        RunnerAccountList.objects.select_for_update().filter(pk=alist.pk).first()
        vault = vault_in_tree(alist, runner.workspace_id)
        if vault is None:
            own = workspace_vaults.runner_vaults(runner)
            vault = _adopt(alist, runner, own[0]) if own else _new_vault(alist, runner, by=by)
            alist.vaults.add(vault)
        else:
            workspace_vaults.attach(vault, runner=runner, by=by)
        VaultAttachment.objects.filter(runner=runner).exclude(vault=vault).delete()
    return vault


def _adopt(alist: RunnerAccountList, runner: Runner, vault):
    """The runner's own vault, adopted as the list's for its tree: it now serves every
    runner on the list, so it takes the list's name in place of its default one
    ("<runner> Claude credentials"). A name a person gave it, or one its workspace
    already uses, stays."""
    from apps.agents.credentials import workspace_vaults  # noqa: PLC0415 — it imports harness.runners
    from apps.agents.credentials.zk import ZkError  # noqa: PLC0415 — with it

    if vault.name == workspace_vaults.runner_vault_name(runner):
        try:
            workspace_vaults.rename(vault, alist.name)
        except ZkError:
            pass
    return vault


def _new_vault(alist: RunnerAccountList, runner: Runner, *, by):
    """The list's vault for `runner`'s tree, made attached to it and named for the list
    (unless its workspace already has a vault of that name)."""
    from apps.agents.credentials import workspace_vaults  # noqa: PLC0415 — it imports harness.runners

    return _adopt(alist, runner, workspace_vaults.create_for_runner(runner, by=by))


def share(runner: Runner, *, name: str, by) -> RunnerAccountList:
    """`runner`'s own list becomes a new set, named `name`: its tokens and API keys move
    onto the list in their order, and its vault becomes the list's vault for its tree, so
    nothing it reads changes. Other runners then `join` it. Refused for a runner already
    on a shared list, and while its list holds a full login (a login's refresh token rotates,
    so it cannot be shared — remove it first)."""
    name = (name or "").strip()[:100]
    if not name:
        raise AccountListError(422, "a shared account list needs a name")
    if runner.account_list_id:
        raise AccountListError(409, f"{runner.name} already reads a shared account list")
    if runner.kind != Runner.CLOUD or not runner.owner_id:
        raise AccountListError(422, f"{runner.name} is not a cloud runner with an owner; only those share a list")
    if runner.logins.filter(kind=RunnerLogin.LOGIN).exists():
        raise AccountListError(409, f"{runner.name}'s list holds a full login, which cannot be shared (its refresh "
                              "token rotates): remove it first, or use a token from `claude setup-token`")
    with transaction.atomic():
        Runner.objects.select_for_update().filter(pk=runner.pk).first()
        alist = RunnerAccountList.objects.create(name=name, workspace_id=runner.workspace_id,
                                                  owner_id=runner.owner_id)
        RunnerLogin.objects.filter(runner=runner).update(runner=None, account_list=alist)
        runner.account_list = alist
        runner.save(update_fields=["account_list"])
        attach_member(alist, runner, by=by)
    harness_runners.touch_list(runner, by)
    return alist


def join(runner: Runner, alist: RunnerAccountList, *, by) -> None:
    """`runner` reads `alist`'s list from now on, and its values from the list's vault for
    its tree (made now if it is the list's first runner there; someone then makes its key
    and seals the values on its Credentials tab). Refused for a fleet member (it reads
    its fleet's), a runner of another owner, and one whose own list still has entries —
    a runner on a shared list reads only the list's, so they would silently stop being used."""
    if runner.fleet_id:
        raise AccountListError(409, f"{runner.name} is a fleet member: it reads its fleet's account list")
    if runner.owner_id != alist.owner_id:
        raise AccountListError(422, "a shared account list serves only its owner's runners")
    if runner.kind != Runner.CLOUD:
        raise AccountListError(422, f"{runner.name} is not a cloud runner; only those read a shared account list")
    if runner.account_list_id == alist.pk:
        return
    if runner.logins.exists():
        raise AccountListError(409, f"{runner.name} has accounts of its own: remove them first (a runner on a "
                              "shared account list reads only that list)")
    with transaction.atomic():
        Runner.objects.select_for_update().filter(pk=runner.pk).first()
        runner.account_list = alist
        runner.save(update_fields=["account_list"])
        attach_member(alist, runner, by=by)
    harness_runners.touch_list(runner, by)


def leave(runner: Runner, *, by) -> None:
    """`runner` reads its own (empty) list again, and the list's vault no longer serves
    it — its copy of that vault's key is handed out to nobody from now on
    (`workspace_vaults.device_may_hold`). A fleet member cannot leave its fleet's set."""
    from apps.agents.models import VaultAttachment  # noqa: PLC0415 — agents imports harness

    if runner.fleet_id:
        raise AccountListError(409, f"{runner.name} is a fleet member: it reads its fleet's account list")
    alist = runner.account_list
    if alist is None:
        return
    with transaction.atomic():
        Runner.objects.select_for_update().filter(pk=runner.pk).first()
        runner.account_list = None
        runner.save(update_fields=["account_list"])
        VaultAttachment.objects.filter(runner=runner, vault__in=alist.vaults.all()).delete()
    harness_runners.touch_list(runner, by)


def your_access(vaults: list, user) -> dict:
    """`{vault pk: (can_read, can_write)}`: whether `user` could, by hand in their
    browser, open a value of each vault and seal one into it. It asks the routes' own
    checks: reading a value's ciphertext (`GET /api/vaults/{id}/zk?values=true`) and
    sealing one (`PUT /api/vaults/{id}/zk/values`, plus a passkey step-up there) each
    need someone who manages the vault (`vault_members.manages`). And a browser opens
    or seals a value only with its person's own copy of the vault's current key, so a
    vault with no key yet, or no copy for them, is neither. Display only: the routes
    still check every call."""
    from apps.agents.credentials import vault_members  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import VaultKeyWrap  # noqa: PLC0415 — with it

    if user is None or not getattr(user, "is_authenticated", False):
        return {}
    copies = set(VaultKeyWrap.objects.filter(vault__in=vaults, kind=VaultKeyWrap.MEMBER, user=user)
                 .values_list("vault_id", "kv"))
    out = {}
    for v in vaults:
        keyed = bool(v.kv) and (v.pk, v.kv) in copies
        manages = keyed and vault_members.manages(v, user)
        out[v.pk] = (manages, manages)  # read and write share the vault-admin gate today
    return out


def summary(alist: RunnerAccountList, user=None) -> dict:
    """What a Credentials tab says about the list a runner reads: who else reads it,
    each tree's vault with the names it holds a value for, and whether `user` could
    open that vault's values and seal into it (`your_access`) — what lets them copy a
    value one tree has into a tree that lacks it, or holds an older one of (`stale`),
    in their own browser."""
    from apps.agents.models import VaultSecret  # noqa: PLC0415 — agents imports harness

    vaults = vaults_of(alist)
    access = your_access(vaults, user)
    held: dict = {}  # {vault pk: {name: when its value was set}}
    for vault_id, name, set_at, updated in (VaultSecret.objects.filter(vault__in=vaults)
                                            .values_list("vault_id", "name", "value_set_at", "updated_at")):
        held.setdefault(vault_id, {})[name] = set_at or updated
    newest: dict = {}
    for by_name in held.values():
        for name, at in by_name.items():
            newest[name] = max(at, newest.get(name, at))
    entries = list(alist.entries.order_by("position", "created_at"))
    names = [e.vault_secret_name for e in entries if e.kind in harness_runners.VALUE_KINDS]
    runners = (Runner.objects.filter(account_list=alist).exclude(status=Runner.RETIRED)
               .order_by("name").values("id", "name", "workspace_id"))
    return {
        "id": alist.pk, "name": alist.name, "workspace": alist.workspace_id,
        "entries": [{"name": e.name, "kind": e.kind} for e in entries],
        "runners": [{"id": r["id"], "name": r["name"], "workspace": r["workspace_id"]} for r in runners],
        "candidates": candidates(alist),
        "vaults": [{"vault_id": str(v.pk), "name": v.name, "workspace": v.workspace_id,
                    "root": _root(v.workspace_id), "kv": v.kv,
                    "missing": [n for n in names if n not in held.get(v.pk, {})],
                    # Held here, but another tree's vault was given a newer value since
                    # (a token replaced there): this copy is the old one. A copy keeps its
                    # source's time, so copying never makes the source look old.
                    "stale": [n for n in names if n in held.get(v.pk, {}) and held[v.pk][n] < newest[n]],
                    "can_read": access.get(v.pk, (False, False))[0],
                    "can_write": access.get(v.pk, (False, False))[1]} for v in vaults],
    }


def candidates(alist: RunnerAccountList) -> list[dict]:
    """The owner's other cloud runners, each with why `join` would refuse it (None
    when it may join) and whether it is in a tree the list has no vault for yet — one
    whose values someone then seals there."""
    if not alist.owner_id:
        return []
    rows = list(Runner.objects.filter(owner_id=alist.owner_id, kind=Runner.CLOUD)
                .exclude(status=Runner.RETIRED).exclude(account_list=alist).order_by("name"))
    with_own = set(RunnerLogin.objects.filter(runner__in=rows).values_list("runner_id", flat=True))
    roots = wsvc.tree_roots({r.workspace_id for r in rows} | {v.workspace_id for v in alist.vaults.all()})
    served = {roots.get(v.workspace_id, v.workspace_id) for v in alist.vaults.all()}
    out = []
    for r in rows:
        root = roots.get(r.workspace_id, r.workspace_id)
        refusal = ("a fleet member: it reads its fleet's account list" if r.fleet_id
                   else "reads another shared account list" if r.account_list_id
                   else "has accounts of its own: remove them first" if r.pk in with_own
                   else None)
        out.append({"id": r.pk, "name": r.name, "workspace": r.workspace_id, "root": root,
                    "new_tree": root not in served, "refusal": refusal})
    return out


def owned_by(user) -> list[RunnerAccountList]:
    return list(RunnerAccountList.objects.filter(owner=user).order_by("name"))
