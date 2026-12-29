"""A stored agent's definition, changed: create, convert, draft, publish, discard, roll
back, export, detach.

Every revision is a commit in the agent's canopy-hosted git repository
(`apps.agents.definition_git`): a draft is the commit on its own branch, and there may be
several; publishing writes the generated files into a commit on the live one (first
bringing a draft made on an earlier revision onto it, file by file), moves
`refs/heads/main` to it and tags it `r<N>`. A draft is made through the API or by
`git push` to its branch. Editing a stored definition changes what runs with the agent's
vault and credentials, so:

* every write goes through the file policy (`canopy_sdk.agent_definition.check_tree`): a
  tree holds any file a repository may (code, hooks, MCP servers, binaries), never a
  symlink, a path outside it, a settings file that switches off canopy's rails, or a
  secret-shaped string;
* the files canopy writes itself or completes (`definition_store.generated_files`) are
  written again on every revision;
* a draft goes live only by a PERSON who administers the agent, or by ANOTHER agent that
  administers it, or by the agent ITSELF on a turn whose asker may change it (the turns a
  repo agent may merge its own pull request on, `harness.acting_person.own_publisher`):
  `publish` and `rollback` are refused to the agent's own login on every other turn, to every
  turn token and to an agent that is not its admin (the routes ask
  `harness.acting_person.person_act_as_or_admin_agent`); `convert`, `export` and `detach`
  are a person's only (`person_or_act_as`). A draft no admin agent can publish (one an
  agent wrote of itself, or one a non-admin agent wrote) files an approval request
  (`agent.definition.publish`) its owner and admins decide. The person's act may be done by
  an agent acting AS them under an act-as-you permission they approved with their passkey;
  the revision then names that agent and permission (`acting_agent`, `act_as_grant`). An
  admin agent's publish names that agent (`published_by_agent`);
* revisions are append-only: nothing here deletes or edits a published tree;
* once an agent's definition moved to GitHub (`export`, `detach`), its canopy repository
  is a read-only archive: every further write is 409 `exported`.

Doc: `docs/architecture/stored-agents.md`.
"""
from __future__ import annotations

import contextlib
import difflib
import io
import logging
import re

from canopy_agent_factory import AgentSpec
from canopy_sdk import agent_definition as policy
from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from dulwich.refs import check_ref_format

from apps.agents import definition_git as git
from apps.agents import definition_store as store
from apps.agents import skill_history
from apps.agents.creation import render
from apps.agents.credentials.delegations import repo_full_name
from apps.agents.models import Agent, AgentDefinitionRevision, AgentGitRef
from apps.approvals import services as approvals

from . import checks

logger = logging.getLogger(__name__)

DRAFT, PUBLISHED, SUPERSEDED, DISCARDED = (AgentDefinitionRevision.DRAFT, AgentDefinitionRevision.PUBLISHED,
                                           AgentDefinitionRevision.SUPERSEDED, AgentDefinitionRevision.DISCARDED)
#: The diff of one file is cut here; a reviewer is told it was.
MAX_DIFF_LINES_PER_FILE = 2000
#: A file larger than this (before and after together) is not compared: difflib's time
#: grows with the square of the length.
MAX_DIFF_BYTES_PER_FILE = 1024 * 1024
#: The most a convert may carry, files and history together, in raw bytes: what fits
#: in one request body (`DATA_UPLOAD_MAX_MEMORY_SIZE`) once base64'd.
MAX_CONVERT_BYTES = 1_800_000
#: Where an export pushes: `<base><owner>/<name>.git`.
GITHUB_GIT_BASE = "https://github.com/"


class Refused(Exception):
    """A change canopy will not make. `code` is stable for a client; `problems` lists the
    policy's reasons (`Problem.as_dict()`), when the policy refused."""

    def __init__(self, message: str, status: int = 409, *, code: str = "", problems: list | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.problems = problems or []


def _policy_refusal(problems) -> Refused:
    first = problems[0]
    more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
    where = f"{first.path}: " if first.path else ""
    return Refused(f"the definition breaks the file policy — {where}{first.message}{more}", 422,
                   code="policy", problems=[p.as_dict() for p in problems])


def _editable_only(files: dict[str, tuple[bytes, bool]], slug: str) -> dict[str, tuple[bytes, bool]]:
    return {p: f for p, f in files.items() if p not in policy.generated_paths(slug)}


def _rows(files: dict[str, tuple[bytes, bool]]) -> list[dict]:
    return [{"path": p, "content": data, "executable": ex} for p, (data, ex) in files.items()]


def _full_tree(agent: Agent, number: int, editable: dict[str, tuple[bytes, bool]],
               base: AgentDefinitionRevision | None = None) -> tuple[dict[str, tuple[bytes, bool]], dict, str]:
    """The whole tree of revision `number`: the agent's files (checked) plus the ones canopy
    writes or completes, checked again as one tree for the caps. A file `base` holds with
    the same bytes was scanned for secrets when `base` was written. Returns the files,
    their manifest (`tree`) and its root."""
    held = {(p, e["sha256"]) for p, e in ((base.tree if base is not None else None) or {}).items()}
    known = {p for p, (data, _) in editable.items() if (p, policy.sha256_hex(data)) in held}
    problems = policy.check_tree(_rows(editable), slug=agent.slug, scanned=known)
    if problems:
        raise _policy_refusal(problems)
    written = store.generated_files(agent, number, editable)
    full = {**editable, **written}
    problems = policy.check_tree(_rows(full), slug=agent.slug, allow_generated=True,
                                 scanned=editable.keys() - written.keys())
    if problems:
        raise _policy_refusal(problems)
    tree = store.tree_of(full)
    return dict(sorted(full.items())), tree, store.root_of(tree)


def _author(agent: Agent, by, by_agent: bool) -> bytes:
    """The commit's author: the person, or for an agent's write the agent whose login `by`
    is (another agent administering this one), else this agent."""
    if by_agent or not getattr(by, "pk", None):
        writer = Agent.objects.filter(user_id=getattr(by, "pk", None)).only("slug").first() \
            if getattr(by, "pk", None) else None
        return git.agent_author((writer or agent).slug)
    return git.person_author(by)


def _commit(agent: Agent, files: dict[str, tuple[bytes, bool]], *, parents: list[str], author: bytes,
            message: str, objects: git.AgentObjectStore | None = None) -> str:
    """Write `files` as a commit on `parent` into the agent's repository; return its sha.
    Moves no ref."""
    objects = objects or store.object_store(agent)
    sha = git.make_commit(objects, tree=git.write_tree(objects, files), parents=parents,
                          author=author, message=message)
    _flush(objects)
    return sha


def _flush(objects) -> None:
    try:
        objects.flush()
    except git.GitError as exc:
        raise Refused(str(exc), exc.status, code=exc.code) from None


def _refuse_exported(agent: Agent) -> None:
    if agent.definition_exported_to:
        raise Refused(f"{agent.slug}'s definition moved to github.com/{agent.definition_exported_to}; its "
                      "canopy repository is a read-only archive", 409, code="exported")


def _locked(agent: Agent) -> Agent:
    """The agent row, locked: numbering and the one-draft rule are decided under it."""
    return Agent.objects.select_for_update().get(pk=agent.pk)


def _next_number(agent: Agent) -> int:
    top = AgentDefinitionRevision.objects.filter(agent=agent).aggregate(n=Max("number"))["n"]
    return (top or 0) + 1


def live(agent: Agent) -> AgentDefinitionRevision | None:
    return agent.live_revision


def drafts(agent: Agent):
    """The agent's open drafts, newest first: at most one per branch."""
    return AgentDefinitionRevision.objects.filter(agent=agent, status=DRAFT).order_by("-number")


def draft(agent: Agent, branch: str = "") -> AgentDefinitionRevision | None:
    """The open draft on `branch`, or the newest one."""
    rows = drafts(agent)
    return (rows.filter(branch=branch) if branch else rows).first()


#: The branch a draft is on when nobody names one.
DEFAULT_BRANCH = "draft"
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")


def _writable_branch(agent: Agent, branch: str) -> str:
    """`branch`, when a draft may be on it; else Refused."""
    ref = git.BRANCH_PREFIX + branch
    if ref == git.MAIN:
        raise Refused("main is the live definition: put the change on another branch, then publish it with "
                      "`canopy agent definition publish`", 409, code="protected_branch")
    if ref == git.IMPORTED:
        raise Refused("imported is the history that came from GitHub and never moves", 409, code="protected_branch")
    if not _BRANCH.fullmatch(branch) or not check_ref_format(ref.encode("utf-8")):
        raise Refused(f"{branch!r} is not a branch name", 422, code="bad_branch")
    clash = next((n for n in git.refs_of(agent.pk) if n.startswith(f"{ref}/") or ref.startswith(f"{n}/")), None)
    if clash is not None:  # git keeps a branch as a file: `a` and `a/b` cannot both be fetched
        raise Refused(f"{branch} cannot exist beside the branch {clash.removeprefix(git.BRANCH_PREFIX)}", 409,
                      code="bad_branch")
    return branch


def revision(agent: Agent, number: int) -> AgentDefinitionRevision | None:
    return AgentDefinitionRevision.objects.filter(agent=agent, number=number).first()


def _publish_now(agent: Agent, rev: AgentDefinitionRevision, by, act_as=None,
                 admin_agent: Agent | None = None, *, by_approval: bool = False) -> AgentDefinitionRevision:
    """Make `rev` live: `refs/heads/main` and `refs/tags/r<N>` name its commit, and a
    draft's branch goes. `act_as`: the act-as-you permission an agent did it under, as `by`;
    `admin_agent`: the agent whose own login `by` is, publishing as itself (both recorded
    on the revision). An approval the draft still waits on is closed as superseded, unless
    that approval is what is publishing it (`by_approval`). The caller holds the agent's
    lock."""
    previous = agent.live_revision
    if rev.status == DRAFT:
        git.delete_ref(agent.pk, git.BRANCH_PREFIX + rev.branch)
    if previous is not None and previous.pk != rev.pk:
        previous.status = SUPERSEDED
        previous.save(update_fields=["status"])
    rev.status = PUBLISHED
    rev.published_by = by if getattr(by, "pk", None) else None
    rev.published_at = timezone.now()
    rev.act_as_grant = act_as
    rev.acting_agent = act_as.agent if act_as is not None else None
    rev.published_by_agent = admin_agent
    rev.save(update_fields=["status", "published_by", "published_at", "tree", "root_sha256", "commit",
                            "act_as_grant", "acting_agent", "published_by_agent", "number", "parent", "publish_check"])
    if rev.approval_id and not by_approval:
        who = f"{admin_agent.slug} (agent)" if admin_agent is not None else getattr(by, "email", "") or "canopy"
        approvals.supersede(rev.approval_id, by, why=f"Published directly by {who}; no decision is needed.")
    git.set_ref(agent.pk, git.MAIN, rev.commit)
    git.set_ref(agent.pk, git.tag_ref(rev.number), rev.commit)
    agent.live_revision = rev
    agent.save(update_fields=["live_revision", "updated_at"])
    store.refresh_skill_catalog(agent)
    transaction.on_commit(lambda: _after_publish(agent.pk))
    return rev


def _after_publish(agent_pk: int) -> None:
    agent = Agent.objects.filter(pk=agent_pk).first()
    if agent is None:
        return
    try:
        skill_history.sync(agent, force=True)
    except Exception:  # noqa: BLE001 — a history refresh must not undo a publish
        logger.exception("skill history for stored agent %s failed", agent.slug)


def _new_revision(agent: Agent, *, editable: dict[str, tuple[bytes, bool]], message: str, status: str,
                  parent: AgentDefinitionRevision | None, by, by_agent: bool = False,
                  turn=None, parent_commit: str = "", act_as=None,
                  admin_agent: Agent | None = None, branch: str = DEFAULT_BRANCH) -> AgentDefinitionRevision:
    """A new revision, committed on `parent`'s commit (or `parent_commit`, for a first
    revision with history behind it): live at once when `status` is published, else the
    draft on `branch`."""
    number = _next_number(agent)
    files, tree, root = _full_tree(agent, number, editable, parent)
    message = (message or "").strip()[:4000]
    behind = parent.commit if parent is not None else parent_commit
    commit = _commit(agent, files, parents=[behind] if behind else [],
                     author=_author(agent, by, by_agent), message=message or f"Revision {number}")
    rev = AgentDefinitionRevision.objects.create(
        agent=agent, number=number, parent=parent, tree=tree, root_sha256=root, commit=commit,
        message=message, author_user=by if getattr(by, "pk", None) else None,
        author_agent_turn=turn, by_agent=by_agent, status=status, branch=branch)
    if status == PUBLISHED:
        _publish_now(agent, rev, by, act_as, admin_agent)
    else:
        git.set_ref(agent.pk, git.BRANCH_PREFIX + branch, commit)
    return rev


# --- creating a stored agent, and converting a repo agent -----------------


#: What the factory writes for GitHub alone: its workflows, and the version bump canopy
#: does itself on every publish.
_GITHUB_ONLY = (".github/", "scripts/bump-plugin-version.py")


def factory_files(agent: Agent, *, mandate: str, stakeholders: str = "", author) -> dict[str, tuple[bytes, bool]]:
    """The agent factory's scaffold, less what only GitHub uses (`_GITHUB_ONLY`) and what
    canopy generates itself."""
    with contextlib.redirect_stderr(io.StringIO()):  # the factory warns when there is no mailbox
        rendered = render(AgentSpec(
            slug=agent.slug, display_name=agent.name, mandate=mandate, mailbox=agent.email or "",
            google_account=agent.google_account or "", canopy_hosted=True,
            stakeholders=stakeholders, author_name=(author.get_full_name() or author.email) if author else "canopy",
            author_email=(author.email if author else store.CANOPY_EMAIL)))
    return {path: (content.encode("utf-8"), path.endswith(".py") or path.startswith("bin/"))
            for path, (content, _) in rendered.items()
            if path not in policy.generated_paths(agent.slug) and not path.startswith(_GITHUB_ONLY)}


def _without_refused(files: dict[str, tuple[bytes, bool]], slug: str
                     ) -> tuple[dict[str, tuple[bytes, bool]], list[str]]:
    """`files` less each one the file policy refuses, and the paths left out. A refusal
    of the tree as a whole (a cap) still refuses: dropping files one by one cannot be
    the answer to it."""
    problems = policy.check_tree(_rows(files), slug=slug)
    if any(not p.path for p in problems):
        raise _policy_refusal([p for p in problems if not p.path])
    refused = sorted({p.path for p in problems})
    return {p: f for p, f in files.items() if p not in refused}, refused


def create_stored_agent(*, slug: str, name: str, mandate: str, stakeholders: str, workspace, owner,
                        by, act_as=None, files: dict[str, tuple[bytes, bool]] | None = None,
                        bundle: bytes | None = None, message: str = "",
                        drop_refused: bool = False, email: str = "",
                        google_account: str = "") -> tuple[Agent, list[str]]:
    """A new agent whose definition is the factory's scaffold, as revision 1, published;
    returns it and the paths of `files` it left out.

    `files` are laid over the scaffold (one of theirs replaces the scaffold's at that
    path). Generated paths among them are ignored — canopy writes those itself. A file the
    policy refuses refuses the whole create (422 `policy`), or with `drop_refused` is left
    out (the scaffold's file at that path stays) and named. `bundle` (a `git bundle` of a
    branch) keeps that history as `convert` does: every blob secret-scanned, kept under
    `refs/heads/imported`, and revision 1 a commit on its tip. Files and history together are held to one request (413).
    `act_as`: the act-as-you permission an agent created it under, as `by`. `email` and
    `google_account` are the agent's own settings, and what the scaffold is written with."""
    files = files or {}
    size = sum(len(d) for d, _ in files.values()) + len(bundle or b"")
    if size > MAX_CONVERT_BYTES:
        raise Refused(f"the definition is {size // 1024} KB, more than the {MAX_CONVERT_BYTES // 1024} KB one "
                      "request carries" + (" — its history is too large to import: send its files only"
                                            if bundle else ""), 413, code="too_large")
    history = _read_history(bundle)
    dropped: list[str] = []
    with transaction.atomic():
        agent = Agent.objects.create(slug=slug, name=name, description=mandate[:2000], workspace=workspace,
                                     owner=owner, source=Agent.STORED, repo_url="", repo_ref="",
                                     email=email, google_account=google_account)
        scaffold = factory_files(agent, mandate=mandate, stakeholders=stakeholders, author=owner or by)
        editable = {**scaffold, **_editable_only(files, slug)}
        if drop_refused:
            # A refused file that would have replaced one of the scaffold's leaves the scaffold's.
            editable, dropped = _without_refused(editable, slug)
            editable.update({p: scaffold[p] for p in dropped if p in scaffold})
        agent = _locked(agent)
        _new_revision(agent, editable=editable,
                      message=message or ("Created from the canopy agent factory and its files" if files
                                          else "Created from the canopy agent factory"),
                      status=PUBLISHED, parent=None, by=by, parent_commit=_import_history(agent, history),
                      act_as=act_as)
        agent.refresh_from_db()
    return agent, dropped


def _read_history(bundle: bytes | None):
    if not bundle:
        return None
    try:
        return git.read_bundle(bundle)
    except git.GitError as exc:
        raise Refused(str(exc), exc.status, code=exc.code, problems=exc.problems) from None


def _import_history(agent: Agent, history) -> str:
    """Write a read bundle's objects into the agent's repository under
    `refs/heads/imported`; return its tip (or "" without one)."""
    if history is None:
        return ""
    objects = store.object_store(agent)
    for obj in history.objects:
        objects.add_object(obj)
    _flush(objects)
    git.set_ref(agent.pk, git.IMPORTED, history.tip)
    return history.tip


def convert(agent: Agent, *, files: dict[str, tuple[bytes, bool]], message: str, by,
            bundle: bytes | None = None, act_as=None) -> AgentDefinitionRevision:
    """Turn a repo agent into a stored one: `files` (the repo's tracked files) become
    revision 1, published. Generated paths in the upload are ignored — canopy rewrites
    them — and anything else outside the policy refuses the whole conversion.

    `bundle` (a `git bundle` of the repo's branch) keeps its history: every object goes
    into the agent's repository under `refs/heads/imported` — after every blob in it,
    in every commit, passed the secret scan — and revision 1 is a commit on its tip."""
    size = sum(len(d) for d, _ in files.values()) + len(bundle or b"")
    if size > MAX_CONVERT_BYTES:
        raise Refused(f"the conversion is {size // 1024} KB, more than the {MAX_CONVERT_BYTES // 1024} KB one "
                      "request carries" + (" — its history is too large to import: convert its files only, "
                                            "without --with-history" if bundle else ""), 413, code="too_large")
    history = _read_history(bundle)
    with transaction.atomic():
        agent = _locked(agent)
        if agent.is_stored:
            raise Refused(f"{agent.slug} is already a stored agent", 409, code="already_stored")
        _refuse_exported(agent)
        if AgentGitRef.objects.filter(agent=agent).exists():
            raise Refused(f"canopy already keeps a repository for {agent.slug}", 409, code="exported")
        rev = _new_revision(agent, editable=_editable_only(files, agent.slug),
                            message=message or "Converted from its repository", status=PUBLISHED,
                            parent=None, by=by, parent_commit=_import_history(agent, history), act_as=act_as)
        agent.source = Agent.STORED
        agent.repo_url = ""
        agent.repo_ref = ""
        agent.save(update_fields=["source", "repo_url", "repo_ref", "updated_at"])
    return rev


# --- drafts ---------------------------------------------------------------


def _apply(base: AgentDefinitionRevision, changes: list[dict]) -> dict[str, tuple[bytes, bool]]:
    files = _editable_only(store.files_of(base), base.agent.slug)
    seen = set()
    for change in changes:
        path = change["path"]
        if path in seen:
            raise Refused(f"{path} is changed twice in one draft", 422, code="duplicate")
        seen.add(path)
        if change.get("content") is None:
            if path not in files:
                raise Refused(f"{path} is not in revision {base.number}, so it cannot be deleted", 422,
                              code="not_found")
            files.pop(path)
            continue
        current = files.get(path)
        executable = change.get("executable")
        if executable is None:
            executable = current[1] if current else False
        files[path] = (change["content"], bool(executable))
    return files


def _withdraw(rev: AgentDefinitionRevision, by) -> None:
    """Close the approval a draft asked for — called while the draft is still a draft, so
    the kind can still say who may withdraw it. Withdrawn when whoever is acting may;
    otherwise (an admin agent replacing or rolling past another agent's draft) closed as
    superseded, since the route already let them replace the draft it names."""
    if not rev.approval_id:
        return
    try:
        approvals.cancel(rev.approval_id, by)
    except approvals.ApprovalError:
        approvals.supersede(rev.approval_id, by, why=f"Revision {rev.number} was replaced or discarded.")


def _refuse_unseen(old: AgentDefinitionRevision | None, *, branch: str, replaces: int | None, turn) -> None:
    """Refuse to replace a draft its writer has not seen: `old`, the open draft on `branch`,
    must be the one named (`replaces`), or one the same turn saved. A draft's changes are
    applied to the live revision, so a second writer's would silently lose the first's."""
    if old is None:
        if replaces is not None:
            raise Refused(f"draft {replaces} is no longer open on branch {branch}: it was published, replaced or "
                          "discarded. Read the definition again, then save without `replaces`.", 409,
                          code="draft_moved")
        return
    if replaces == old.number or (replaces is None and turn is not None and old.author_agent_turn_id == turn.pk):
        return
    who = getattr(old.author_user, "email", "") or "somebody"
    if old.author_agent_turn_id:
        who += f" (turn {old.author_agent_turn_id})"
    raise Refused(
        f"draft {old.number} is already open on branch {branch}, saved by {who} at "
        f"{old.created_at:%Y-%m-%d %H:%M} UTC. Saving yours would drop its changes: read them (revision "
        f"{old.number}'s diff), then send them with yours and `replaces`: {old.number}, or save yours on another "
        "`branch`.", 409, code="draft_moved")


def create_draft(agent: Agent, *, base: int, changes: list[dict], message: str, by, by_agent: bool,
                 turn=None, asks_approval: bool | None = None,
                 branch: str = DEFAULT_BRANCH, replaces: int | None = None) -> AgentDefinitionRevision:
    """Create the draft on `branch`, or replace it: `changes` applied to the LIVE revision
    `base`. Drafts on other branches stay. A base that is not live is `stale_base` (409), and
    an open draft on `branch` other than `replaces` is `draft_moved` (`_refuse_unseen`). A draft that `asks_approval`
    (default: an agent's draft, `by_agent`) files an approval request to the agent's owner
    and admins; an admin agent that may publish the draft itself asks for none."""
    if not changes:
        raise Refused("a draft needs at least one change", 422, code="empty")
    with transaction.atomic():
        agent = _locked(agent)
        _refuse_exported(agent)
        if not agent.is_stored or agent.live_revision is None:
            raise Refused(f"{agent.slug} is not a stored agent", 409, code="not_stored")
        live_rev = agent.live_revision
        if base != live_rev.number:
            raise Refused(f"revision {base} is not live; the live revision is {live_rev.number}", 409,
                          code="stale_base")
        old = draft(agent, _writable_branch(agent, branch))
        _refuse_unseen(old, branch=branch, replaces=replaces, turn=turn)
        if old is not None:
            _discard(old, by)
        editable = _apply(live_rev, changes)
        if editable == _editable_only(store.files_of(live_rev), agent.slug):
            # The transaction is undone, and the draft this one would have replaced stays.
            raise Refused("these changes leave the definition exactly as it is live", 422, code="no_change")
        rev = _new_revision(agent, editable=editable, message=message, status=DRAFT,
                            parent=live_rev, by=by, by_agent=by_agent, turn=turn, branch=branch)
        if by_agent if asks_approval is None else asks_approval:
            _ask_approval(agent, rev, by, message)
    return rev


def _ask_approval(agent: Agent, rev: AgentDefinitionRevision, by, message: str) -> None:
    from . import publish_kind  # noqa: PLC0415 — publish_kind imports this module

    rev.approval = publish_kind.request(agent, rev, by=by, reason=message)
    rev.save(update_fields=["approval"])


def push_branch(agent: Agent, branch: str, *, old: str, new: str, pack, by, by_agent: bool, turn=None,
                asks_approval: bool = False) -> AgentDefinitionRevision:
    """A `git push` of commit `new` to `branch`: that branch's draft, replacing any earlier
    one. `pack` is the push's objects (`definition_git.read_pack`); `old` is what the pusher
    believes the branch names ("" for a new one), and anything else is `fetch_first`. The
    commit is kept as pushed. It must build on a published revision, which becomes the
    draft's parent; every new commit is held to the secret scan, and the tip to the whole
    file policy."""
    with transaction.atomic():
        agent = _locked(agent)
        _movable(agent)
        _writable_branch(agent, branch)
        ref = git.BRANCH_PREFIX + branch
        if git.ref(agent.pk, ref) != old:
            raise Refused(f"{branch} changed since you fetched it; fetch first", 409, code="fetch_first")
        objects = store.object_store(agent)
        try:
            git.take_push(objects, pack, new)
        except git.GitError as exc:
            raise Refused(str(exc), exc.status, code=exc.code, problems=exc.problems) from None
        published = {r.commit: r for r in AgentDefinitionRevision.objects.filter(
            agent=agent, status__in=(PUBLISHED, SUPERSEDED))}
        number = git.newest_ancestor(objects, new, {c: r.number for c, r in published.items() if c})
        if number is None:
            raise Refused("the branch does not build on a published revision: start it from main", 422,
                          code="unrelated_history")
        parent = next(r for r in published.values() if r.number == number)
        files = git.files_at(objects, new)
        editable = _editable_only(files, agent.slug)
        # Every blob was scanned when it arrived, with this push or before it.
        problems = policy.check_tree(_rows(editable), slug=agent.slug, scanned=editable.keys())
        if problems:
            raise _policy_refusal(problems)
        if editable == _editable_only(store.files_of(parent, objects), agent.slug):
            raise Refused(f"the branch holds the same files as revision {number}", 422, code="no_change")
        _flush(objects)
        previous = draft(agent, branch)
        if previous is not None:
            _discard(previous, by)
        tree = store.tree_of(files)
        message = objects[new.encode("ascii")].message.decode("utf-8", errors="replace").strip()[:4000]
        rev = AgentDefinitionRevision.objects.create(
            agent=agent, number=_next_number(agent), parent=parent, tree=tree, root_sha256=policy.manifest_root(tree),
            commit=new, message=message, author_user=by, author_agent_turn=turn, by_agent=by_agent, status=DRAFT,
            branch=branch, pushed=True)
        git.set_ref(agent.pk, ref, new)
        if asks_approval:
            _ask_approval(agent, rev, by, message)
    return rev


def delete_branch(agent: Agent, branch: str, *, old: str, by) -> AgentDefinitionRevision:
    """`git push --delete`: discard the draft on `branch`."""
    with transaction.atomic():
        agent = _locked(agent)
        _movable(agent)
        _writable_branch(agent, branch)
        rev = draft(agent, branch)
        if rev is None or rev.commit != old:
            raise Refused(f"{branch} changed since you fetched it; fetch first", 409, code="fetch_first")
        _discard(rev, by)
    return rev


def _merged(agent: Agent, base: AgentDefinitionRevision, live_rev: AgentDefinitionRevision,
            mine: dict[str, tuple[bytes, bool]], objects) -> dict[str, tuple[bytes, bool]]:
    """`mine` (a draft made on `base`) brought onto `live_rev`, file by file: a file only one
    side changed is taken from that side. One both changed differently is a `conflict`."""
    def comparable(files: dict[str, tuple[bytes, bool]]) -> dict[str, tuple[bytes, bool]]:
        # canopy's own keys (the version line) written alike, so they are never the difference.
        files = _editable_only(files, agent.slug)
        written = store.generated_files(agent, 0, files)
        return {**files, **{p: written[p] for p in policy.merged_paths()}}

    old, theirs, mine = (comparable(store.files_of(base, objects)), comparable(store.files_of(live_rev, objects)),
                         comparable(mine))
    out, conflicts = {}, []
    for path in sorted(old.keys() | theirs.keys() | mine.keys()):
        was, live_file, my_file = old.get(path), theirs.get(path), mine.get(path)
        if my_file != was and live_file not in (was, my_file):
            conflicts.append(path)
            continue
        chosen = live_file if my_file == was else my_file
        if chosen is not None:
            out[path] = chosen
    if conflicts:
        raise Refused(f"revision {live_rev.number} went live since this was drafted and changed the same files: "
                      f"{', '.join(conflicts[:10])}. Draft them again on it, or merge main into the branch with git "
                      "and push", 409, code="conflict",
                      problems=[{"path": p, "code": "conflict", "message": "changed here and in the live revision"}
                                for p in conflicts])
    if out == theirs:
        raise Refused("everything in this draft is already live: discard it", 409, code="no_change")
    return out


def publish(agent: Agent, number: int, *, by, expect_root: str = "", act_as=None, skip_checks: bool = False, tested: str = "",
            own_turn=None,
            admin_agent: Agent | None = None, by_approval: bool = False) -> AgentDefinitionRevision:
    """Draft `number` goes live; the old live revision is superseded. A draft made on an
    earlier revision is first brought onto the live one (`_merged`), and takes the next
    number when a later one is already live, so numbers only go up. `admin_agent`: the
    agent whose own login `by` is, publishing as an admin of `agent`. `by_approval`: the
    draft's own approval request is publishing it, and closes itself."""
    with transaction.atomic():
        agent = _locked(agent)
        _refuse_exported(agent)
        rev = AgentDefinitionRevision.objects.select_for_update().filter(agent=agent, number=number).first()
        if rev is None:
            raise Refused(f"there is no revision {number}", 404, code="not_found")
        if rev.status != DRAFT:
            raise Refused(f"revision {number} is {rev.status}, not a draft", 409, code="not_draft")
        if expect_root and rev.root_sha256 != expect_root:
            raise Refused(f"revision {number} changed since it was asked for", 409, code="changed")
        live_rev = agent.live_revision
        behind = live_rev is not None and rev.parent_id != live_rev.pk
        if behind and rev.parent is None:
            raise Refused(f"revision {number} was drafted on a revision that is no longer live", 409,
                          code="stale_base")
        drafted_root = rev.root_sha256
        # The generated files say who the agent is NOW (its name, its description) and
        # which revision this is: written again at the moment it goes live, into the
        # commit `main` and `r<N>` name. Its parent is the live commit, its author the
        # draft's; a pushed branch's own commits stay behind it, as merging it would.
        objects = store.object_store(agent)
        editable = _editable_only(store.files_of(rev, objects), agent.slug)
        if behind:
            editable = _merged(agent, rev.parent, live_rev, editable, objects)
            rev.parent = live_rev
        if live_rev is not None and rev.number < live_rev.number:
            rev.number = _next_number(agent)
        files, tree, root = _full_tree(agent, rev.number, editable, rev)
        if behind or root != rev.root_sha256 or not rev.commit:
            drafted = objects[rev.commit.encode("ascii")] if rev.commit else None
            onto = [live_rev.commit] if live_rev is not None and (behind or not rev.pushed) else []
            rev.commit = _commit(agent, files, parents=onto + ([rev.commit] if rev.pushed else []), objects=objects,
                                 author=drafted.author if drafted is not None else _author(agent, by, False),
                                 message=rev.message or f"Revision {rev.number}")
        if checks.needed(editable):
            content = checks.content_of(editable)
            ran = bool(tested) and tested == drafted_root
            if not skip_checks and not checks.passed(rev, content):
                try:
                    with transaction.atomic():
                        return checks.start(agent, rev, content=content, commit=rev.commit, by=by, act_as=act_as,
                                            admin_agent=admin_agent, by_approval=by_approval, own_turn=own_turn)
                except Refused as exc:
                    if exc.code != "no_checker" or not ran:
                        raise
            if skip_checks or not checks.passed(rev, content):
                checks.stop(rev)
                rev.publish_check = checks.untested(by, admin_agent, ran=ran and not skip_checks)
        rev.tree, rev.root_sha256 = tree, root
        return _publish_now(agent, rev, by, act_as, admin_agent, by_approval=by_approval)


def discard(agent: Agent, number: int, *, by) -> AgentDefinitionRevision:
    with transaction.atomic():
        agent = _locked(agent)
        _refuse_exported(agent)
        rev = AgentDefinitionRevision.objects.filter(agent=agent, number=number).first()
        if rev is None:
            raise Refused(f"there is no revision {number}", 404, code="not_found")
        if rev.status != DRAFT:
            raise Refused(f"revision {number} is {rev.status}, not a draft", 409, code="not_draft")
        _discard(rev, by)
    return rev


def _discard(rev: AgentDefinitionRevision, by) -> None:
    """The draft is kept, marked discarded; its approval is withdrawn and its ref goes."""
    _withdraw(rev, by)
    checks.stop(rev)
    rev.status = DISCARDED
    rev.save(update_fields=["status"])
    git.delete_ref(rev.agent_id, git.BRANCH_PREFIX + rev.branch)


def rollback(agent: Agent, number: int, *, by, message: str = "", act_as=None,
             admin_agent: Agent | None = None) -> AgentDefinitionRevision:
    """A NEW revision whose files are revision `number`'s, published. History is kept, and
    so are open drafts.
    `admin_agent`: the agent whose own login `by` is, rolling back as an admin of `agent`."""
    with transaction.atomic():
        agent = _locked(agent)
        _refuse_exported(agent)
        if not agent.is_stored or agent.live_revision is None:
            raise Refused(f"{agent.slug} is not a stored agent", 409, code="not_stored")
        old = AgentDefinitionRevision.objects.filter(agent=agent, number=number).first()
        if old is None or old.status not in (PUBLISHED, SUPERSEDED):
            raise Refused(f"revision {number} was never published", 409, code="not_published")
        return _new_revision(agent, editable=_editable_only(store.files_of(old), agent.slug),
                             message=message or f"Roll back to revision {number}", status=PUBLISHED,
                             parent=agent.live_revision, by=by, act_as=act_as,
                             by_agent=admin_agent is not None, admin_agent=admin_agent)


# --- keeping the addresses true ---------------------------------------------


def correct_addresses() -> list[str]:
    """Publish a new revision of each stored agent whose live `config/agent.json` says another
    address than canopy has: its address changed since, or it was published before canopy wrote
    them. Nothing else of the agent's changes. Returns the slugs."""
    done = []
    for pk in Agent.objects.filter(source=Agent.STORED, live_revision__isnull=False).values_list("pk", flat=True):
        try:
            with transaction.atomic():
                agent = _locked(Agent.objects.get(pk=pk))
                live = agent.live_revision
                if not agent.is_stored or live is None or store.addresses_true(agent, live):
                    continue
                _new_revision(agent, editable=_editable_only(store.files_of(live), agent.slug),
                              message="canopy corrected the agent's addresses in config/agent.json",
                              status=PUBLISHED, parent=live, by=None)
            done.append(agent.slug)
        except Exception:  # noqa: BLE001 — one agent canopy cannot correct must not stop the rest
            logger.exception("correcting the addresses of stored agent %s failed", pk)
    return done


# --- moving to GitHub ---------------------------------------------------------


def _moved(agent: Agent, repo: str, ref: str, by) -> None:
    """The agent now runs from github.com/`repo` @ `ref`; canopy's repository stays as a
    read-only archive. The caller holds the agent's lock."""
    for pending in drafts(agent):
        _discard(pending, by)
    agent.source = Agent.REPO
    agent.repo_url = f"https://github.com/{repo}"
    agent.repo_ref = ref
    agent.live_revision = None
    agent.definition_exported_to = repo
    agent.save(update_fields=["source", "repo_url", "repo_ref", "live_revision", "definition_exported_to",
                              "updated_at"])


def _movable(agent: Agent) -> None:
    _refuse_exported(agent)
    if not agent.is_stored or agent.live_revision is None:
        raise Refused(f"{agent.slug} is not a stored agent", 409, code="not_stored")


def _redacted(text: str, secret: str) -> str:
    """`text` (an error from git) with the token, and anything token-shaped, blanked."""
    from apps.common import redact  # noqa: PLC0415 — only a failed export pays for it

    if secret:
        text = text.replace(secret, "***")
    return redact.redact_text(text)[0]


def export(agent: Agent, *, repo: str, github_token: str, by, ref: str = "main") -> dict:
    """Push the agent's repository — `main`, all its history, and every `r<N>` tag — to
    the EMPTY GitHub repository `repo` (`owner/name`) with `github_token`, then switch the
    agent to `source=repo` there. The token is used for this push only: it is not kept,
    logged or returned. 409 `not_empty` when the repository has any ref; 502 when GitHub
    cannot be reached or refuses the push."""
    full = repo_full_name(f"https://github.com/{(repo or '').strip().strip('/')}")
    if not full:
        raise Refused(f"{repo!r} is not a GitHub repository (owner/name)", 422, code="bad_repo")
    ref = (ref or "main").strip()
    if not ref or "/" in ref or ref.startswith("-"):
        raise Refused(f"{ref!r} is not a branch name", 422, code="bad_ref")
    token = (github_token or "").strip()
    if not token:
        raise Refused("export needs `github_token`: a GitHub token of yours that may push to the repository, used "
                      "for this push only. canopy cannot open the agent's delegated GitHub token, which is sealed to "
                      "the machines that run it. Or push it yourself (`--push-myself`) and detach.", 422,
                      code="no_token")
    base = getattr(settings, "CANOPY_GITHUB_GIT_BASE", "") or GITHUB_GIT_BASE
    url = f"{base}{full}.git"
    auth = {"username": "x-access-token", "password": token} if url.startswith("http") else {}
    with transaction.atomic():
        agent = _locked(agent)
        _movable(agent)
        refs = git.refs_of(agent.pk)
        objects = store.object_store(agent)
        try:
            remote = git.remote_refs(url, **auth)
        except Exception as exc:  # noqa: BLE001 — dulwich raises a kind per transport
            raise Refused(f"github.com/{full} could not be read ({_redacted(str(exc), token)[:300]}); it must "
                          "exist, be empty, and the token must reach it", 502, code="unreachable") from None
        if remote:
            raise Refused(f"github.com/{full} is not empty; export needs an empty repository", 409,
                          code="not_empty")
        updates = {f"refs/heads/{ref}": refs[git.MAIN],
                   **{name: sha for name, sha in refs.items() if name.startswith(git.TAG_PREFIX)}}
        try:
            git.push(objects, url, updates, **auth)
        except git.GitError as exc:
            raise Refused(_redacted(str(exc), token), exc.status, code=exc.code) from None
        except Exception as exc:  # noqa: BLE001
            raise Refused(f"the push to github.com/{full} failed ({_redacted(str(exc), token)[:300]})", 502,
                          code="push_failed") from None
        live = agent.live_revision
        _moved(agent, full, ref, by)
    return {"repo": full, "repo_url": agent.repo_url, "repo_ref": ref, "commit": updates[f"refs/heads/{ref}"],
            "revision": live.number, "tags": sorted(n for n in updates if n.startswith(git.TAG_PREFIX))}


def detach(agent: Agent, *, repo_url: str, by, ref: str = "main") -> dict:
    """The agent's definition moved to GitHub by a person's own push (`canopy agent
    definition export --push-myself`): the same switch as `export`, with nothing pushed."""
    full = repo_full_name(repo_url or "")
    if not full:
        raise Refused(f"{repo_url!r} is not a GitHub repository URL", 422, code="bad_repo")
    ref = (ref or "main").strip()
    if not ref or "/" in ref or ref.startswith("-"):
        raise Refused(f"{ref!r} is not a branch name", 422, code="bad_ref")
    with transaction.atomic():
        agent = _locked(agent)
        _movable(agent)
        live = agent.live_revision
        _moved(agent, full, ref, by)
    return {"repo": full, "repo_url": agent.repo_url, "repo_ref": ref, "commit": live.commit,
            "revision": live.number, "tags": []}


# --- reading ----------------------------------------------------------------


def diff(a: AgentDefinitionRevision, b: AgentDefinitionRevision) -> list[dict]:
    """One entry per path that differs from `b` to `a` (b is the "before"): its status
    (`added`, `deleted`, `modified`, `mode`) and a unified diff of its text."""
    before, after = b.tree or {}, a.tree or {}
    objects = store.object_store(a.agent_id)
    changed = [p for p in sorted(set(before) | set(after)) if before.get(p) != after.get(p)]
    old_files = git.read_paths(objects, b.commit, [p for p in changed if p in before]) if b.commit else {}
    new_files = git.read_paths(objects, a.commit, [p for p in changed if p in after]) if a.commit else {}
    out = []
    for path in changed:
        old, new = before.get(path), after.get(path)
        status = "added" if old is None else "deleted" if new is None else (
            "modified" if old["sha256"] != new["sha256"] else "mode")
        old_data, new_data = old_files.get(path, b""), new_files.get(path, b"")
        if b"\0" in old_data or b"\0" in new_data:
            out.append({"path": path, "status": status, "truncated": False,
                        "diff": f"Binary file {path}: {len(old_data)} bytes before, {len(new_data)} after\n"})
            continue
        if len(old_data) + len(new_data) > MAX_DIFF_BYTES_PER_FILE:
            out.append({"path": path, "status": status, "truncated": True,
                        "diff": f"{path} is too large to compare here: {len(old_data)} bytes before, "
                                f"{len(new_data)} after\n"})
            continue
        old_text = old_data.decode("utf-8", errors="replace")
        new_text = new_data.decode("utf-8", errors="replace")
        lines = list(difflib.unified_diff(
            old_text.splitlines(keepends=True), new_text.splitlines(keepends=True),
            fromfile=f"a/{path}" if old else "/dev/null", tofile=f"b/{path}" if new else "/dev/null"))
        truncated = len(lines) > MAX_DIFF_LINES_PER_FILE
        out.append({"path": path, "status": status, "diff": "".join(lines[:MAX_DIFF_LINES_PER_FILE]),
                    "truncated": truncated})
    return out
