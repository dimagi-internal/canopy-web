"""Workspace apps over REST (and so MCP): the store, installing, the draft → test →
publish life cycle, using an app, and the public pages.

* Managing an app (install, on/off, public, remove) is `integrations` (admin).
* Maintaining it (drafts, changes, checks, publish, rollback, a new version of the
  workspace's own template) is `access.may_maintain`: managers, or a member granted
  the app's `maintainer` role (the head of HR, or an agent's login). A version that
  changes who can see or do what also needs `access.may_widen`: an admin, or a
  maintainer an admin gave the `permissions` level (`…/maintainers`).
* Using it is by the app's own roles (`access.roles_for`). `?draft=<id>` points a
  read or action at that draft's TEST COPY — sample records, nothing sent — and
  needs maintainer rights.
* An app that declares `tasks` reads and acts on canopy tasks of ONE project an
  admin bound (`…/tasks`, `…/tasks/actions/{name}`; rules in `tasks.py`). Live
  work only: a draft's test copy has none.
* The public pages (`/api/public-apps/`) serves only an app that is enabled AND
  public: its public pages, public projections and create-only, rate-limited
  public actions. Anything else is the same 404, so it reveals nothing.

Every route is also an MCP tool: an agent changes an app for a person by reading
`…/guide` and POSTing changes to `…/draft/ops`. Design: docs/architecture/workspace-apps.md.
"""
from __future__ import annotations

import datetime as dt
import json
from datetime import timedelta
from typing import Any, Literal

from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from ninja import Body, File, Form, Router, Status
from ninja.errors import HttpError
from ninja.files import UploadedFile

from apps.agents import app_entries
from apps.agents.credentials.zk import ZkError
from apps.agents.models import Agent, AgentGrant
from apps.agents.route_refusals import zk_problem
from apps.agents.schemas import ZkEnableIn, ZkRotateIn, ZkValuesIn, ZkWrapsIn
from apps.api.auth import session_auth
from apps.api.errors import TYPE_CONFIRM_EMAIL, TYPE_RATE_LIMIT, ProblemError
from apps.api.route_gates import gate
from apps.connections import declarations
from apps.embedding.audit import client_ip
from apps.passkeys import stepup
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces import teams
from apps.workspaces.models import Workspace

from . import access, bundles, encrypted_records, guide, page_health, paging, relative_dates, services
from . import ai as app_ai
from . import manifest as mf
from . import practice as app_practice
from . import tasks as app_tasks
from .app_email import control as email_control
from .app_email import outbox
from .models import LIVE, AppInstallation, AppRoleGrant, AppVersion
from .schemas import (
    ActionIn,
    AiCompleteIn,
    AppAgentOut,
    AppCheckIn,
    AppCheckOut,
    AppResealIn,
    AppResealOut,
    AppToResealOut,
    AppVaultOut,
    BulkActionIn,
    BundleBlobOut,
    BundleBlobsIn,
    CreateManyIn,
    DraftIn,
    DraftInfoOut,
    PracticeIn,
    PracticeOut,
    DraftOut,
    FileOut,
    GrantIn,
    GrantOut,
    GuideOut,
    HelperIn,
    HelperOut,
    InstallationOut,
    InstallationPatch,
    InstallationSummaryOut,
    InstallIn,
    LinkOut,
    LinkPageOut,
    MaintainerIn,
    MaintainerOut,
    PageHealthOut,
    PageOut,
    PageReportIn,
    PageReportOut,
    PublicAppOut,
    ReleaseIn,
    RollbackIn,
    SetupIn,
    SetupOut,
    StoreAppDetailOut,
    StoreAppOut,
    TaskActionIn,
    VersionOut,
)

router = Router(auth=session_auth, tags=["workspace-apps"])
public_router = Router(tags=["workspace-apps"])


# --- shared ---------------------------------------------------------------------------------


def _member_or_404(request: HttpRequest, workspace: str) -> None:
    if not perms.can(request.user, workspace, perms.READ):
        raise HttpError(404, f"workspace '{workspace}' not found")


def _installation(request: HttpRequest, workspace: str, key: str, *, enabled: bool = True,
                  guest_ok: bool = False) -> AppInstallation:
    """The app, for a member of its workspace. A switched-off app is 404 to its
    users; those who manage it still reach it (to switch it back on).

    `guest_ok` (the routes that USE an app: read it, query, act, history, files) also lets in a
    GUEST of the workspace whose scope names this enabled app; to a guest every other app, and
    every other route, is the same 404 a stranger gets."""
    inst = (AppInstallation.objects.select_related("template", "live__template_version")
            .filter(workspace_id=workspace, key=key).first())
    if not perms.can(request.user, workspace, perms.READ):
        if guest_ok and inst is not None and access.may_open(request.user, inst):
            return inst
        raise HttpError(404, f"workspace '{workspace}' not found")
    if inst is None or (enabled and not inst.enabled and not access.may_manage(request.user, workspace)):
        raise HttpError(404, f"no app '{key}' in '{workspace}'")
    return inst


def connection_surface(request: HttpRequest, ref: dict) -> declarations.Surface:
    """The app page a Salesforce call comes from: an enabled app, and a person with its `member`
    surface. Not `_installation`, which lets a manager reach a switched-off app to switch it back on.
    What it may ask is the live manifest's `connections`; a draft's calls nothing."""
    inst = AppInstallation.objects.filter(workspace_id=ref["workspace"], key=ref["key"], enabled=True).first()
    if inst is None or "member" not in access.roles_for(request.user, inst):
        raise HttpError(404, f"no app '{ref['key']}' in '{ref['workspace']}'")
    return declarations.Surface(kind="app", ref=inst.key, workspace=inst.workspace_id, revision=inst.live_id,
                                declared=inst.manifest.get("connections") or [])


def connection_share_target(ref: str) -> declarations.ShareTarget | None:
    """An app, by `<workspace>/<key>`, for sharing an agent's connection with: what its live manifest
    declares. A switched-off app is still there to approve; its pages just answer nobody."""
    workspace, _, key = ref.partition("/")
    inst = AppInstallation.objects.filter(workspace_id=workspace, key=key).first()
    if inst is None:
        return None
    return declarations.ShareTarget(ref=f"{inst.workspace_id}/{inst.key}", title=inst.name,
                                    workspace=inst.workspace_id, declared=inst.manifest.get("connections") or [])


def _require_manage(request: HttpRequest, workspace: str) -> None:
    if not access.may_manage(request.user, workspace):
        raise HttpError(403, "managing apps needs the workspace's integrations permission (admin)")


def _require_maintain(request: HttpRequest, inst: AppInstallation) -> None:
    if not access.may_maintain(request.user, inst):
        raise HttpError(403, "changing this app needs its maintainer role, or the workspace's admin")


def _space(request: HttpRequest, inst: AppInstallation, draft: int | None, practice: int | None = None) -> str:
    """`?draft=<id>` → that draft's test copy, for a maintainer; `?practice=<id>` → the caller's own practice;
    else live."""
    if draft and practice:
        raise HttpError(422, "send `draft` or `practice`, not both")
    if practice:
        return app_practice.find(inst, request.user, practice).space
    if not draft:
        return LIVE
    v = inst.versions.filter(pk=draft, status=AppVersion.DRAFT).first()
    if not (v is not None and access.is_helper(request.user, v)):
        _require_maintain(request, inst)
    if v is None:
        raise HttpError(404, "that draft is no longer open")
    return v.space


def _roles(request: HttpRequest, inst: AppInstallation, space: str, manifest: dict) -> set[str]:
    """The caller's app roles. In a draft's TEST COPY — reached only by a
    maintainer (`_space`), over sample records only — the maintainer holds every
    role of the app, so the person testing a change can try it as a recruiter,
    an interviewer and a member alike before anyone else sees it. In PRACTICE a maintainer
    does too, and everyone else has the roles they have live."""
    if space != LIVE and not (app_practice.is_practice(space) and not access.may_maintain(request.user, inst)):
        return {"public", "member", access.MAINTAINER, *(manifest.get("roles") or {})}
    return access.roles_for(request.user, inst, manifest)


def _refusal(exc: services.Refused) -> HttpError:
    return HttpError(exc.status, str(exc))


def _confirm_email(exc: outbox.NeedsConfirmation, inst: AppInstallation, user, action: str, ids: list,
                   payload: ActionIn | BulkActionIn) -> ProblemError:
    """409: nothing was done yet. canopy (never the app's page) shows the person who this emails and what it says;
    running it again with `confirm_email` set to the token is their yes."""
    if hasattr(user, "agent_identity"):  # it would be told the way to say yes, and nobody would have seen it
        return ProblemError(403, "A person has to confirm this email", detail="a person has to see who this emails and "
                            "what it says before it goes: ask them to run it in the app", type_=TYPE_CONFIRM_EMAIL)
    live = [m for m in exc.messages if m["state"] != "refused"]
    first = live[0]
    return ProblemError(
        409, "Confirm this email", type_=TYPE_CONFIRM_EMAIL,
        detail=f"this writes {len(live)} email{'s' if len(live) != 1 else ''}: confirm who gets "
               f"{'them' if len(live) != 1 else 'it'} and what it says",
        extras={"token": outbox.confirm_token(inst, user, action, ids, payload.input, payload.params),
                "count": len(live), "to": [m["to"] for m in live], "name": first["name"],
                "sample": {"to": first["to"], "subject": first["subject"], "body": first["body"]},
                "held": sum(m["state"] == "held" for m in live)})


def _schema(m: dict) -> dict:
    """What a page needs to draw fields it was not written for."""
    return {name: {"label": c.get("label", name), "title_field": c["title_field"],
                   "fields": {k: {x: f[x] for x in ("type", "label", "help", "required", "hidden", "options",
                                                     "option_labels", "hidden_options", "collection", "accept",
                                                     "max_mb", "origin", "read",
                                                     # the page checks these itself: the server sees no value
                                                     *(("default", "max", "min", "max_kb") if c.get("encrypted") else ()))
                                  if x in f}
                              for k, f in c["fields"].items()},
                   "public_fields": (c.get("public") or {}).get("fields"),
                   **({"encrypted": True} if c.get("encrypted") else {})}
            for name, c in m["collections"].items()} | {
        "_actions": {k: {"input": a["input"], "role": a["role"], "label": a["label"], "enabled": a["enabled"],
                         "collection": a["collection"], "op": a["op"], "params": a.get("params") or {},
                         "bulk": a.get("bulk", False), "when": a.get("when")} for k, a in m["actions"].items()},
        "_links": {k: {"collection": v["collection"], "label": v["label"], "days": v["days"]}
                   for k, v in (m.get("links") or {}).items()},
        "_tasks": app_tasks.declared(m),
    }


def _settings(m: dict) -> dict:
    return {k: s.get("value", s.get("default")) for k, s in (m.get("settings") or {}).items()}


def _summary(inst: AppInstallation) -> dict:
    m = inst.manifest
    up = services.upgrade_available(inst)
    return dict(key=inst.key, name=inst.name, description=m.get("description", ""), workspace=inst.workspace_id,
                template=inst.template.key, template_version=inst.live.template_version.version,
                live_version=inst.live.number, enabled=inst.enabled, public=inst.public,
                has_public_pages=any(p["audience"] == "public" for p in m["pages"]),
                upgrade_available=up.version if up else None,
                has_draft=services.open_draft(inst) is not None,
                installed_at=inst.installed_at, updated_at=inst.updated_at)


def _page_out(m: dict, p: dict) -> PageOut:
    if p.get("kind") == "bundle":
        return PageOut(**p, bundle_url=bundles.url(m["bundle"]["id"], p["entry"]))
    return PageOut(**p)


def _out(request: HttpRequest, inst: AppInstallation, space: str = LIVE) -> InstallationOut:
    m = services.manifest_for(inst, space)
    roles = _roles(request, inst, space, m)
    maintain = access.may_maintain(request.user, inst)
    pages = access.visible_pages(m, roles)
    draft = practice = None
    if app_practice.is_practice(space):
        p = app_practice.find(inst, request.user, int(space.rpartition("-")[2]))
        practice = PracticeOut(id=p.pk, empty=p.empty, ends_at=p.created_at + timedelta(hours=app_practice.HOURS))
    elif space != LIVE:
        v = services.draft_for_space(inst, space)
        draft = DraftInfoOut(id=v.pk, number=v.number, origin=v.origin, template_version=v.template_version.version,
                             space=space)
    sealed = [c for c in sorted(encrypted_records.collections(m)) if services.may_read(m["collections"][c], roles)]
    return InstallationOut(**_summary(inst), my_roles=sorted(roles), may_maintain=maintain,
                           may_manage=access.may_manage(request.user, inst.workspace_id),
                           pages=[_page_out(m, p) for p in pages], shared=m.get("shared", ""), menu=m.get("menu"),
                           data_model=_schema(m), settings=_settings(m),
                           draft=draft, connections=m.get("connections") or [],
                           manifest=m if maintain else None, agents=_offered_agents(inst, maintain),
                           host_events=m.get("host_events") or [],
                           samples=None if space == LIVE else services.samples_for(inst, space, m),
                           practice=practice,
                           may_practice=maintain or bool(m.get("fixtures") or m.get("samples")),
                           # An encrypted collection's made-up records stay in the page of a test copy, as real ones do.
                           page_records=None if space == LIVE else {
                               c: [] if practice and practice.empty else relative_dates.resolve(
                                   (m.get("fixtures") or {}).get(c) or [], services.copy_day(inst, space))
                               for c in sealed},
                           app_member_roles=access.app_member_roles(m) if maintain else [],
                           email_on=space == LIVE and email_control.off(inst) is None,
                           needs_key=space == LIVE and bool(sealed))


def _with_one_pages_code(app: InstallationOut, slug: str) -> InstallationOut:
    """`app` with the code of the page its address opens at `slug` alone, and no manifest. That page is the one
    named, else the first in the menu, else the first; public pages are among them only in a test copy, as
    `WorkspaceAppPage` draws them. A bundle page has no code here to leave out."""
    tabs = [p for p in app.pages if p.audience == "member"] + [p for p in app.pages if app.draft and p.audience == "public"]
    opened = next((p for p in tabs if p.slug == slug), None) or next((p for p in tabs if p.nav), None) or next(iter(tabs), None)
    for p in app.pages:
        if p is not opened and p.kind != "bundle":
            p.code, p.fills, p.code_left_out = "", {}, True
    app.manifest = None
    return app


def _offered_agents(inst: AppInstallation, maintain: bool) -> list[AppAgentOut]:
    """The agents of the app's workspace with an entry bound to this app, and the app roles their own
    `app_role` lines offer that entry to. The access list decides who reaches them; this only shows it."""
    bound = {a: app_entries.entry_for_app(a.interface, inst.key)
             for a in Agent.objects.filter(workspace_id=inst.workspace_id).only("pk", "slug", "name", "interface")}
    bound = {a: e for a, e in bound.items() if e}
    if not bound:
        return []
    lines = AgentGrant.objects.filter(agent__in=list(bound), capability__in=set(bound.values()),
                                      kind__in=(AgentGrant.APP_ROLE, AgentGrant.PERSON))
    to: dict[int, set] = {}
    people: dict[int, int] = {}
    entry_of = {a.pk: e for a, e in bound.items()}
    for ln in lines.only("agent_id", "kind", "capability", "app", "app_role"):
        if ln.capability != entry_of[ln.agent_id]:
            continue
        if ln.kind == AgentGrant.APP_ROLE and ln.app == inst.key:
            to.setdefault(ln.agent_id, set()).add(ln.app_role)
        elif ln.kind == AgentGrant.PERSON:
            people[ln.agent_id] = people.get(ln.agent_id, 0) + 1
    return [AppAgentOut(slug=a.slug, name=a.name, entry=e, to_app_roles=sorted(to.get(a.pk, ())),
                        named_people=people.get(a.pk, 0) if maintain else None)
            for a, e in sorted(bound.items(), key=lambda x: x[0].name.lower())]


def _where(raw: str) -> dict:
    try:
        where = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise HttpError(422, "where must be a JSON object") from exc
    if not isinstance(where, dict):
        raise HttpError(422, "where must be a JSON object")
    return where


def _email(u) -> str | None:
    return u.email if u else None


# --- the store and installing -------------------------------------------------------------


TOO_MANY_UPLOADS = f"At most {services.UPLOADS_PER_HOUR} uploads an hour. Try again later."


@router.get("/workspace-app-store/{workspace}/", response=list[StoreAppOut],
            summary="The app store: apps this workspace can install")
@gate("member")
def list_app_store(request: HttpRequest, workspace: str) -> list[StoreAppOut]:
    """canopy's own apps, and this workspace's own templates."""
    _member_or_404(request, workspace)
    return [StoreAppOut(**a) for a in services.store(workspace)]


@router.get("/workspace-app-store/{workspace}/detail", response=StoreAppDetailOut,
            summary="One store app in full: screenshots, what it does, its roles, records and versions")
@gate("member")
def get_app_store_detail(request: HttpRequest, workspace: str, template: str) -> StoreAppDetailOut:
    """`template` is the store key (`hiring`, or `<workspace>/<key>` for the workspace's own)."""
    _member_or_404(request, workspace)
    try:
        return StoreAppDetailOut(**services.store_detail(workspace, template))
    except LookupError as exc:
        raise HttpError(404, str(exc)) from exc


@router.delete("/workspace-app-store/{workspace}/detail", response={204: None},
               summary="Remove one of the workspace's own apps from its store: only one installed nowhere")
@gate("integrations", setting=True)
def remove_app_store_entry(request: HttpRequest, workspace: str, template: str, confirm: str = ""):
    """For a trial app nobody needs: deletes `template` (`<workspace>/<key>`) and every version of it, for good.
    409 while it is installed (uninstall it first) and for canopy's own apps. `confirm` repeats the key."""
    _member_or_404(request, workspace)
    _require_manage(request, workspace)
    try:
        services.remove_listing(workspace, template, confirm=confirm)
    except LookupError as exc:
        raise HttpError(404, str(exc)) from exc
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    return Status(204, None)


@router.get("/workspace-app-store/{workspace}/screenshot", response={200: None},
            summary="A store app's screenshot, by the file its listing names")
@gate("member")
def get_app_store_screenshot(request: HttpRequest, workspace: str, template: str, file: str):
    _member_or_404(request, workspace)
    try:
        body, kind = services.store_screenshot(workspace, template, file)
    except LookupError as exc:
        raise HttpError(404, str(exc)) from exc
    response = HttpResponse(body, content_type=kind)
    response["Cache-Control"] = "private, max-age=3600"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@router.get("/workspace-apps/{workspace}/", response=list[InstallationSummaryOut],
            summary="The apps installed in a workspace")
@gate("member")
def list_workspace_apps(request: HttpRequest, workspace: str) -> list[InstallationSummaryOut]:
    """Switched-off apps are listed only for those who manage apps here."""
    _member_or_404(request, workspace)
    services.sync_bundled()
    qs = AppInstallation.objects.filter(workspace_id=workspace).select_related("template", "live__template_version")
    if not access.may_manage(request.user, workspace):
        qs = qs.filter(enabled=True)
    return [InstallationSummaryOut(**_summary(i)) for i in qs]


@router.post("/workspace-apps/{workspace}/", response={201: InstallationOut}, summary="Install an app")
@gate("integrations", setting=True)
def install_workspace_app(request: HttpRequest, workspace: str, payload: InstallIn) -> Status:
    """`template` installs one from the store (`list_app_store`); `manifest`
    installs one you wrote. Either way it starts NOT public, and enabled unless `enabled` is false.

    `files` carries a manifest's bundle pages (`"kind": "bundle"`, `"entry": "<file>.html"`): a list
    of `{path, content_base64 | text | sha256}`, at most 10 MB in all. Files over one request's size
    go first to `upload_workspace_app_bundle_blobs` and are named here by `sha256`."""
    _member_or_404(request, workspace)
    _require_manage(request, workspace)
    files = [f.model_dump(exclude_none=True) for f in payload.files] if payload.files else None
    try:
        inst = services.install(workspace_id=workspace, user=request.user, template=payload.template,
                                manifest=payload.manifest, files=files, enabled=payload.enabled)
    except LookupError as exc:
        raise HttpError(404, str(exc)) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    out = _out(request, inst)
    out.warnings = mf.page_warnings(inst.manifest) if payload.manifest else []
    return Status(201, out)


@router.post("/workspace-app-bundles/{workspace}/blobs", response={201: list[BundleBlobOut]},
             summary="Upload files for an app's bundle pages, to name by hash when releasing a version")
@gate("member", kind="content", viewer_write="an app's maintainer may be a viewer granted the role by name")
def upload_workspace_app_bundle_blobs(request: HttpRequest, workspace: str, payload: BundleBlobsIn) -> Status:
    """Each `{path, content_base64 | text}` is stored by its sha256 and answered `{path, sha256, size}`.
    Send a bundle too large for one request in batches here, then the whole list by `sha256` with the
    version (`install_workspace_app` `files`). It grants nothing: a file no version names is removed
    after a day."""
    _member_or_404(request, workspace)
    if not (access.may_manage(request.user, workspace)
            or any(access.may_maintain(request.user, i) for i in AppInstallation.objects.filter(workspace_id=workspace))):
        raise HttpError(403, "uploading an app's files needs the workspace's integrations permission or an app's maintainer role")
    try:
        out = bundles.store_blobs([f.model_dump(exclude_none=True) for f in payload.files])
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    return Status(201, [BundleBlobOut(**b) for b in out])


@router.post("/workspace-app-checks/{workspace}", response=AppCheckOut,
             summary="Check an app's manifest as publishing it would, keeping nothing")
@gate("member", kind="request", viewer_write="an app's maintainer may be a viewer granted the role by name")
def check_workspace_app_version(request: HttpRequest, workspace: str, payload: AppCheckIn) -> AppCheckOut:
    """Runs the whole release of `manifest` (validation, what it changes about who sees and does what, its
    scenarios) and undoes it. `ok: false` carries the refusal in `problem`. For whoever could publish it: the
    app's maintainers, and for an app not installed yet, those who manage the workspace's apps."""
    _member_or_404(request, workspace)
    key = payload.manifest.get("key")
    inst = AppInstallation.objects.filter(workspace_id=workspace, key=key if isinstance(key, str) else "").first()
    if inst is not None:
        _require_maintain(request, inst)
    else:
        _require_manage(request, workspace)
    files = [f.model_dump(exclude_none=True) for f in payload.files] if payload.files is not None else None
    return AppCheckOut(**services.check_version(workspace_id=workspace, user=request.user,
                                                manifest=payload.manifest, files=files))


@router.get("/workspace-apps/{workspace}/{key}", response=InstallationOut,
            summary="One installed app: its pages for you, your roles, its fields and settings")
@gate("member", "app-guest")
def get_workspace_app(request: HttpRequest, workspace: str, key: str, draft: int | None = None,
                      practice: int | None = None, code: str | None = None) -> InstallationOut:
    """`draft=<id>` describes that draft's test copy instead (maintainers). `code=<page slug>` sends
    only that page's code (the app's first page's, when it names none of yours) and leaves the
    manifest out: every other page is listed with `code_left_out`. Without it, everything is sent; a tool's
    answer too long to arrive leaves every page's code and the manifest out, and says so."""
    inst = _installation(request, workspace, key, guest_ok=True)
    try:
        app = _out(request, inst, _space(request, inst, draft, practice))
        return app if code is None else _with_one_pages_code(app, code)
    except services.Refused as exc:
        raise _refusal(exc) from exc


@router.patch("/workspace-apps/{workspace}/{key}", response=InstallationOut,
              summary="Switch an app on or off, or its public pages")
@gate("integrations", setting=True)
def update_workspace_app(request: HttpRequest, workspace: str, key: str, payload: InstallationPatch) -> InstallationOut:
    inst = _installation(request, workspace, key, enabled=False)
    _require_manage(request, workspace)
    if payload.enabled is not None:
        inst.enabled = payload.enabled
    if payload.public is not None:
        inst.public = payload.public
    inst.save()
    return _out(request, inst)


@router.delete("/workspace-apps/{workspace}/{key}", response={204: None},
               summary="Remove an app AND every record it holds")
@gate("integrations", setting=True)
def uninstall_workspace_app(request: HttpRequest, workspace: str, key: str):
    inst = _installation(request, workspace, key, enabled=False)
    _require_manage(request, workspace)
    # Its app members and outstanding app-member invites lose it first: a later app under the same
    # key must not open to anyone who was in this one.
    wsvc.forget_app(workspace=inst.workspace, app_key=inst.key, by=request.user)
    services.uninstall(inst)
    return Status(204, None)


# --- the life cycle: drafts, changes, checks, publish, rollback -----------------------------


def _draft_out(v: AppVersion) -> DraftOut:
    return DraftOut(id=v.pk, number=v.number, origin=v.origin, template_version=v.template_version.version,
                    note=v.note, space=v.space, created_by=_email(v.created_by), created_at=v.created_at,
                    review=services.review(v), digest=services.digest(v))


def _open_draft(request: HttpRequest, workspace: str, key: str, *,
                helper_ok: bool = False) -> tuple[AppInstallation, AppVersion]:
    """The open draft, for a maintainer — or, with `helper_ok`, for an agent a
    maintainer asked to work on it (`AppVersion.helpers`): reading, changing,
    testing and checking it, never publishing or throwing it away."""
    inst = _installation(request, workspace, key, enabled=False)
    v = services.open_draft(inst)
    if not (helper_ok and v is not None and access.is_helper(request.user, v)):
        _require_maintain(request, inst)
    if v is None:
        raise HttpError(404, "this app has no open draft — start one first")
    return inst, v


@router.get("/workspace-apps/{workspace}/{key}/guide", response=GuideOut,
            summary="How to change this app for a person: the operations, and the app as it is now")
@gate("member")
def get_workspace_app_guide(request: HttpRequest, workspace: str, key: str, brief: bool = False,
                            page: str = "", topic: str = "") -> GuideOut:
    """Read this before adding changes. Start with `brief=true`: the rules every change needs and the
    app without its pages' code. Then `page=<slug>` for the one page you will change, and
    `topic=<name>` for a part `topics` lists. With none of them you get every rule and every page's
    code, up to 400,000 characters. `manifest` is the open draft's composed manifest if there is one,
    else the live one."""
    inst = _installation(request, workspace, key, enabled=False)
    v = services.open_draft(inst)
    if not (v is not None and access.is_helper(request.user, v)):
        _require_maintain(request, inst)
    m = services.effective(v)[0] if v else inst.manifest
    draft, parts = v.pk if v else None, guide.topics()
    if page or topic:
        one, beside = guide.one_page(m, page)
        if page and one is None:
            raise HttpError(404, f"no page '{page}'; this app has: {', '.join(p['slug'] for p in m['pages'])}")
        if topic and topic.upper() not in parts:
            raise HttpError(404, f"no topic '{topic}'; there are: {', '.join(parts)}")
        return GuideOut(contract=parts[topic.upper()] if topic else "", manifest=guide.summary(m) if brief else beside,
                        draft=draft, left_out="Only what you named. " + guide.LEFT_OUT, topics=list(parts), page=one)
    if brief:
        return GuideOut(contract=guide.brief_contract(), manifest=guide.summary(m), draft=draft,
                        left_out=guide.LEFT_OUT, topics=list(parts))
    return GuideOut(contract=guide.CONTRACT, manifest=m, draft=draft, topics=list(parts))


@router.get("/workspace-apps/{workspace}/{key}/versions", response=list[VersionOut],
            summary="Every version of an app, newest first")
@gate("member")
def list_workspace_app_versions(request: HttpRequest, workspace: str, key: str) -> list[VersionOut]:
    inst = _installation(request, workspace, key, enabled=False)
    _require_maintain(request, inst)
    return [_version_out(v) for v in inst.versions.select_related("template_version", "created_by", "published_by")]


def _version_out(v: AppVersion) -> VersionOut:
    return VersionOut(number=v.number, status=v.status, origin=v.origin, template_version=v.template_version.version,
                      note=v.note, changes=len(v.overlay), created_by=_email(v.created_by), created_at=v.created_at,
                      published_by=_email(v.published_by), published_at=v.published_at,
                      reach_changes=v.reach_changes or [], published_under=v.published_under)


@router.get("/workspace-apps/{workspace}/{key}/draft", response=DraftOut,
            summary="The app's open draft, with a plain-language review of what it changes")
@gate("member")
def get_workspace_app_draft(request: HttpRequest, workspace: str, key: str) -> DraftOut:
    return _draft_out(_open_draft(request, workspace, key, helper_ok=True)[1])


@router.post("/workspace-apps/{workspace}/{key}/draft", response={201: DraftOut},
             summary="Start a draft (a change, the template's update, or a whole new version) with its own test copy")
@gate("member", kind="content", viewer_write="an app's maintainer may be a viewer granted the role by name")
def start_workspace_app_draft(request: HttpRequest, workspace: str, key: str, payload: DraftIn) -> Status:
    """The draft starts as the live app. Its test copy holds the template's sample
    records — never live data — and sends nothing. `upgrade=true` puts the same
    changes over the newest template version.

    `manifest` (with `files` for its bundle pages) opens a whole new version of your workspace's own
    app, in the shape installing takes: try it on its test copy, then publish it exactly as tried
    (`publish_workspace_app_draft` with the draft's `digest`). Sent again, it replaces that draft with a
    new one. 409 while a draft of the app's own changes is open or the version string is taken; 422 for a
    manifest that does not validate."""
    inst = _installation(request, workspace, key, enabled=False)
    _require_maintain(request, inst)
    if payload.manifest is not None and payload.upgrade:
        raise HttpError(422, "send `upgrade` or `manifest`, not both")
    if payload.files is not None and payload.manifest is None:
        raise HttpError(422, "`files` come with a `manifest`")
    try:
        if payload.manifest is not None:
            files = [f.model_dump(exclude_none=True) for f in payload.files] if payload.files is not None else None
            v = services.start_release_draft(inst, manifest=payload.manifest, user=request.user, note=payload.note,
                                             files=files)
        else:
            v = services.start_draft(inst, user=request.user, upgrade=payload.upgrade, note=payload.note)
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    return Status(201, _draft_out(v))


@router.delete("/workspace-apps/{workspace}/{key}/draft", response={204: None},
               summary="Throw a draft away, with its test copy")
@gate("member", kind="content", viewer_write="an app's maintainer may be a viewer granted the role by name")
def discard_workspace_app_draft(request: HttpRequest, workspace: str, key: str):
    services.discard_draft(_open_draft(request, workspace, key)[1])
    return Status(204, None)


@router.post("/workspace-apps/{workspace}/{key}/draft/ops", response={201: DraftOut},
             summary="Add one change to the app's draft (see the guide for the operations)")
@gate("member", kind="content", viewer_write="an app's maintainer may be a viewer granted the role by name")
def add_workspace_app_change(request: HttpRequest, workspace: str, key: str,
                             payload: Body[dict[str, Any]]) -> Status:
    """One change, as a JSON object: `op` names it, `intent` is the person's own
    words, the rest are the op's fields (see the guide). Validated against the
    draft as it stands: a change that cannot apply is refused with the reason
    (422) and the draft is unchanged."""
    _, v = _open_draft(request, workspace, key, helper_ok=True)
    try:
        services.add_op(v, payload, by=request.user.email)
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    v.refresh_from_db()
    return Status(201, _draft_out(v))


@router.delete("/workspace-apps/{workspace}/{key}/draft/ops/{op_id}", response=DraftOut,
               summary="Take one change out of the app's draft")
@gate("member", kind="content", viewer_write="an app's maintainer may be a viewer granted the role by name")
def remove_workspace_app_change(request: HttpRequest, workspace: str, key: str, op_id: str) -> DraftOut:
    _, v = _open_draft(request, workspace, key, helper_ok=True)
    try:
        services.remove_op(v, op_id)
    except services.Refused as exc:
        raise _refusal(exc) from exc
    v.refresh_from_db()
    return _draft_out(v)


@router.post("/workspace-apps/{workspace}/{key}/draft/checks", response=DraftOut,
             summary="Run the app's checks (its scenarios) against the draft")
@gate("member", kind="action", viewer_write="an app's maintainer may be a viewer granted the role by name")
def check_workspace_app_draft(request: HttpRequest, workspace: str, key: str) -> DraftOut:
    _, v = _open_draft(request, workspace, key, helper_ok=True)
    services.run_checks(v)
    return _draft_out(v)


@router.get("/workspace-apps/{workspace}/{key}/setup", response=SetupOut,
            summary="The app's first-run steps, and which are done")
@gate("member")
def get_workspace_app_setup(request: HttpRequest, workspace: str, key: str) -> SetupOut:
    inst = _installation(request, workspace, key, enabled=False)
    _require_maintain(request, inst)
    return SetupOut(**services.setup_status(inst))


@router.post("/workspace-apps/{workspace}/{key}/setup", response=SetupOut,
             summary="Tick a first-run step done by hand, or put the list away")
@gate("member", kind="content", viewer_write="an app's maintainer may be a viewer granted the role by name")
def update_workspace_app_setup(request: HttpRequest, workspace: str, key: str, payload: SetupIn) -> SetupOut:
    inst = _installation(request, workspace, key, enabled=False)
    _require_maintain(request, inst)
    if payload.step is not None:
        step = next((s for s in inst.manifest.get("setup") or [] if s["id"] == payload.step), None)
        if step is None or "manual" not in step["check"]:
            raise HttpError(422, "only a step the app cannot check for itself is ticked by hand")
        done = [s for s in inst.setup_done or [] if s != payload.step] + ([payload.step] if payload.done else [])
        inst.setup_done = done
    if payload.hidden is not None:
        inst.setup_hidden = payload.hidden
    inst.save(update_fields=["setup_done", "setup_hidden", "updated_at"])
    return SetupOut(**services.setup_status(inst))


def _helpers(request: HttpRequest, inst: AppInstallation) -> list[HelperOut]:
    draft = services.open_draft(inst)
    helping = set(draft.helpers.values_list("pk", flat=True)) if draft else set()
    agents = (Agent.objects.filter(workspace_id__in=perms.slugs_with(request.user, perms.READ), user__isnull=False)
              .select_related("user").order_by("name"))
    out = [HelperOut(slug=a.slug, name=a.name, home=a.workspace_id, login=a.user.email,
                     reachable=access.may_help(a.user, inst.workspace_id), helping=a.user_id in helping)
           for a in agents]
    return sorted(out, key=lambda h: (not h.reachable, h.home != inst.workspace_id, h.name.lower()))


@router.get("/workspace-apps/{workspace}/{key}/helpers", response=list[HelperOut],
            summary="Agents you could ask to change this app, and whether each can reach it")
@gate("member")
def list_workspace_app_helpers(request: HttpRequest, workspace: str, key: str) -> list[HelperOut]:
    """Every agent you can see whose login is an agent's own. `reachable` means its
    login is a member of this workspace; an agent that is not cannot touch the app
    until a workspace admin adds that login as a member."""
    inst = _installation(request, workspace, key, enabled=False)
    _require_maintain(request, inst)
    return _helpers(request, inst)


@router.post("/workspace-apps/{workspace}/{key}/draft/helpers", response=list[HelperOut],
             summary="Let an agent work on the open draft (change, test, check — never publish)")
@gate("member", kind="content", viewer_write="an app's maintainer may be a viewer granted the role by name")
def add_workspace_app_helper(request: HttpRequest, workspace: str, key: str, payload: HelperIn) -> list[HelperOut]:
    """For as long as the draft is open: published or thrown away, the access ends
    with it. The agent's login must already be a member of the workspace."""
    inst, v = _open_draft(request, workspace, key)
    agent = Agent.objects.filter(slug=payload.agent, user__isnull=False).select_related("user").first()
    if agent is None or not perms.can(request.user, agent.workspace_id, perms.READ):
        raise HttpError(404, f"agent '{payload.agent}' not found")
    if not access.may_help(agent.user, inst.workspace_id):
        raise HttpError(422, f"{agent.name} is not a member of this workspace: a workspace admin adds "
                             f"{agent.user.email} as a member first")
    v.helpers.add(agent.user)
    return _helpers(request, inst)


@router.post("/workspace-apps/{workspace}/{key}/draft/publish", response=InstallationOut,
             summary="Publish the draft: it becomes the live app")
@gate("member", kind="content", viewer_write="an app's maintainer may be a viewer granted the role by name")
def publish_workspace_app_draft(request: HttpRequest, workspace: str, key: str,
                                digest: str = "") -> InstallationOut:
    """Refused while a change is set aside or a check fails. A change to what the
    public sees or who can do what needs a workspace admin, or a maintainer an admin
    allowed to change this app's permissions. `digest` (from the draft) says which draft you
    tried: 409 if it was changed or replaced since. Required for a whole new version."""
    inst, v = _open_draft(request, workspace, key)
    try:
        services.publish(v, user=request.user, may_approve_risk=access.may_widen(request.user, inst),
                         authority=access.authority(request.user, inst), tried=digest)
    except services.Refused as exc:
        raise _refusal(exc) from exc
    inst.refresh_from_db()
    return _out(request, inst)


@router.post("/workspace-apps/{workspace}/{key}/rollback", response=InstallationOut,
             summary="Make an earlier version live again (as a new version)")
@gate("member", kind="content", viewer_write="an app's maintainer may be a viewer granted the role by name")
def rollback_workspace_app(request: HttpRequest, workspace: str, key: str, payload: RollbackIn) -> InstallationOut:
    """Going back is judged like going forward: a version that would change who can see
    or do what needs a workspace admin, or a maintainer allowed to change permissions."""
    inst = _installation(request, workspace, key, enabled=False)
    _require_maintain(request, inst)
    try:
        services.rollback(inst, number=payload.number, user=request.user,
                          may_widen=access.may_widen(request.user, inst),
                          authority=access.authority(request.user, inst))
    except services.Refused as exc:
        raise _refusal(exc) from exc
    inst.refresh_from_db()
    return _out(request, inst)


@router.post("/workspace-apps/{workspace}/{key}/versions", response={201: VersionOut},
             summary="Publish a new version of your workspace's own app from its whole manifest (a repo's build)")
@gate("member", kind="content", viewer_write="an app's maintainer may be a viewer granted the role by name")
def publish_workspace_app_version(request: HttpRequest, workspace: str, key: str, payload: ReleaseIn) -> Status:
    """`manifest` is the app's whole manifest, pages included, in the shape installing
    your own app takes; it is validated the same way (connections and `browser` too) and
    goes live over the workspace's changes as a new version, so every earlier version
    can be restored. Only for an app whose template this workspace owns. For its
    maintainers and admins. A version that changes who can see or do what (403 names
    each change) needs a workspace admin, or a maintainer at the `permissions` level;
    409 while a draft is open, a check fails or the version string is taken; 422 for
    a manifest that does not validate. It goes live at once: to look at it first, send the
    same manifest to `start_workspace_app_draft`."""
    inst = _installation(request, workspace, key, enabled=False)
    _require_maintain(request, inst)
    try:
        files = [f.model_dump(exclude_none=True) for f in payload.files] if payload.files is not None else None
        v = services.release(inst, manifest=payload.manifest, user=request.user,
                             note=services.checked_note(payload.note), files=files,
                             may_widen=access.may_widen(request.user, inst),
                             authority=access.authority(request.user, inst))
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    out = _version_out(v)
    out.warnings = mf.page_warnings(v.template_version.manifest)
    return Status(201, out)


# --- maintainers: who may publish new versions of one app --------------------------------------


def _maintainer_out(g: AppRoleGrant) -> MaintainerOut:
    agent = getattr(g.user, "agent_identity", None)
    return MaintainerOut(id=g.pk, email=g.user.email, agent=agent.slug if agent else None,
                         name=agent.name if agent else (g.user.get_full_name() or g.user.email), level=g.level,
                         granted_by=_email(g.granted_by), granted_at=g.granted_at)


def _maintainers(inst: AppInstallation) -> list[MaintainerOut]:
    qs = (inst.grants.filter(role=access.MAINTAINER)
          .select_related("user", "user__agent_identity", "granted_by").order_by("granted_at", "id"))
    return [_maintainer_out(g) for g in qs]


@router.get("/workspace-apps/{workspace}/{key}/maintainers", response=list[MaintainerOut],
            summary="Who may publish new versions of this app, and at which level")
@gate("integrations")
def list_workspace_app_maintainers(request: HttpRequest, workspace: str, key: str) -> list[MaintainerOut]:
    """`content`: versions that change nothing about who can see or do what.
    `permissions`: those too (connections, browser, roles, readers, public pages)."""
    inst = _installation(request, workspace, key, enabled=False)
    _require_manage(request, workspace)
    return _maintainers(inst)


@router.post("/workspace-apps/{workspace}/{key}/maintainers", response={201: MaintainerOut},
             summary="Let a person or an agent publish new versions of this app, or change their level")
@gate("integrations", setting=True)
def set_workspace_app_maintainer(request: HttpRequest, workspace: str, key: str, payload: MaintainerIn) -> Status:
    """Name a workspace member by `email`, or an agent by `agent` (its slug; its login must
    already be a member here). `level` is `content` (versions that leave who can see or do
    what unchanged) or `permissions` (any version: you approve widening this app ahead of
    time). Naming someone who already maintains it changes their level."""
    inst = _installation(request, workspace, key, enabled=False)
    _require_manage(request, workspace)
    if bool(payload.email.strip()) == bool(payload.agent.strip()):
        raise HttpError(422, "name the maintainer by `email` or by `agent`, not both")
    if payload.agent.strip():
        agent = Agent.objects.filter(slug=payload.agent.strip(), user__isnull=False).select_related("user").first()
        if agent is None or not perms.can(request.user, agent.workspace_id, perms.READ):
            raise HttpError(404, f"agent '{payload.agent}' not found")
        if not access.may_help(agent.user, workspace):
            raise HttpError(422, f"{agent.name} is not a member of this workspace: add {agent.user.email} "
                                 "as a member first")
        user = agent.user
    else:
        user = User.objects.filter(email__iexact=payload.email.strip()).first()
        if user is None or not perms.can(user, workspace, perms.READ):
            raise HttpError(422, "maintainers must be members of the workspace")
    grant, made = AppRoleGrant.objects.get_or_create(installation=inst, user=user, role=access.MAINTAINER,
                                                     defaults={"granted_by": request.user, "level": payload.level})
    if not made and grant.level != payload.level:
        grant.level, grant.granted_by = payload.level, request.user
        grant.save(update_fields=["level", "granted_by"])
    grant = AppRoleGrant.objects.select_related("user", "granted_by").get(pk=grant.pk)
    return Status(201, _maintainer_out(grant))


@router.delete("/workspace-apps/{workspace}/{key}/maintainers/{grant_id}", response={204: None},
               summary="Stop someone publishing new versions of this app")
@gate("integrations", setting=True)
def remove_workspace_app_maintainer(request: HttpRequest, workspace: str, key: str, grant_id: int):
    inst = _installation(request, workspace, key, enabled=False)
    _require_manage(request, workspace)
    if not inst.grants.filter(pk=grant_id, role=access.MAINTAINER).delete()[0]:
        raise HttpError(404, f"no maintainer {grant_id} on this app")
    return Status(204, None)


# --- using an app -----------------------------------------------------------------------------


@router.get("/workspace-apps/{workspace}/{key}/query", response=list[dict],
            summary="Read records of one of an app's collections")
@gate("member", "app-guest")
def query_workspace_app(request: HttpRequest, response: HttpResponse, workspace: str, key: str, collection: str,
                        where: str = "", order: str = "-created_at", limit: int = 100, draft: int | None = None,
                        practice: int | None = None,
                        as_public: bool = False, after: str = "", count: bool = False) -> list[dict]:
    """At most `limit` records (2,000 at most), saying beside them whether more match: `more`, and
    `next`, which as `after` (same `where` and `order`) reads the next page. `count=true` adds the total as
    `count`. (Over REST: the headers `X-Canopy-More`, `X-Canopy-Next`, `X-Canopy-Count`.)

    `where` is a JSON object: a field or `id` to a value, a list (any of; at most 200 values for a field;
    an empty one matches nothing), or a range on a number, a date, `created_at` or `updated_at`:
    `{"due": {"gte": "<date>", "lt": "<date>"}}`, each date as YYYY-MM-DD.
    An encrypted collection matches only on `id` and its own times. Needs the
    collection's `read` role. `as_public` reads as a visitor would (a maintainer
    previewing a public page in a draft)."""
    inst = _installation(request, workspace, key, guest_ok=True)
    try:
        space = _space(request, inst, draft, practice)
        m = services.manifest_for(inst, space)
        app_practice.refuse_encrypted(space, m, collection)
        page = services.read_page(inst, roles=_roles(request, inst, space, m), collection=collection,
                                  where=_where(where), order=order, limit=limit, space=space, manifest=m,
                                  public=as_public, user=request.user, after=after, count=count)
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    paging.answer_headers(response, page)
    return page.rows


@router.post("/workspace-apps/{workspace}/{key}/actions/{action}", response=dict,
             summary="Run one of an app's actions (its only way to write)")
@gate("member", "app-guest", kind="content",
      viewer_write="an app action declares its own role; services.act refuses a caller without it")
def act_workspace_app(request: HttpRequest, workspace: str, key: str, action: str, payload: ActionIn,
                      draft: int | None = None,
                      practice: int | None = None, as_public: bool = False) -> dict:
    inst = _installation(request, workspace, key, guest_ok=True)
    try:
        space = _space(request, inst, draft, practice)
        m = services.manifest_for(inst, space)
        app_practice.refuse_encrypted(space, m, (m["actions"].get(action) or {}).get("collection") or "")
        roles = {"public"} if as_public else _roles(request, inst, space, m)
        if as_public and space == LIVE:
            raise HttpError(422, "as_public is for previewing a draft; use the public page for the live app")
        ids = [payload.record]
        asks = outbox.Asks(outbox.confirmed(payload.confirm_email, inst, request.user, action, ids, payload.input,
                                            payload.params))
        try:
            with transaction.atomic():
                out = services.act(inst, roles=roles, action=action, record_id=payload.record, input=payload.input,
                                   user=request.user, client_ip=client_ip(request), space=space, manifest=m,
                                   public=as_public, params=payload.params, asks=asks)
                asks.settle()
                return out
        except outbox.NeedsConfirmation as exc:
            raise _confirm_email(exc, inst, request.user, action, ids, payload) from exc
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc


@router.post("/workspace-apps/{workspace}/{key}/practice", response={201: PracticeOut},
             summary="Practise on the app: its live version on made-up records of your own")
@gate("member", "app-guest", kind="content",
      viewer_write="made-up records only the caller reads, deleted when they leave; nothing live is touched")
def start_workspace_app_practice(request: HttpRequest, workspace: str, key: str, payload: PracticeIn) -> Status:
    """Pass its `id` as `?practice=` to read, act and upload there. It sends no email, asks no connected account, AI
    model or task (the manifest's `samples` answer), and only you see it. `empty` starts with no made-up records.
    Starting again ends the one you had; it ends by itself after 12 hours. Encrypted collections are not here: a
    page keeps their practice records in the browser."""
    inst = _installation(request, workspace, key, guest_ok=True)
    p = app_practice.start(inst, request.user, empty=payload.empty)
    return Status(201, PracticeOut(id=p.pk, empty=p.empty, ends_at=p.created_at + timedelta(hours=app_practice.HOURS)))


@router.delete("/workspace-apps/{workspace}/{key}/practice/{practice_id}", response={204: None},
               summary="Leave a practice: everything in it is deleted")
@gate("member", "app-guest", kind="content",
      viewer_write="deletes only the caller's own made-up records")
def end_workspace_app_practice(request: HttpRequest, workspace: str, key: str, practice_id: int):
    inst = _installation(request, workspace, key, guest_ok=True)
    try:
        app_practice.end(app_practice.find(inst, request.user, practice_id))
    except services.Refused as exc:
        raise _refusal(exc) from exc
    return Status(204, None)


def _live_only(draft: int | None, practice: int | None) -> None:
    if draft or practice:
        raise HttpError(409, "a draft's test copy has no tasks: the app's tasks are live work, never sample records")


@router.get("/workspace-apps/{workspace}/{key}/tasks", response=list[dict],
            summary="Read the tasks of the one project an app declares")
@gate("member", "app-guest")
def query_workspace_app_tasks(request: HttpRequest, response: HttpResponse, workspace: str, key: str,
                              status: str = "", category: str = "", due_after: dt.date | None = None,
                              due_before: dt.date | None = None, template: str = "",
                              recurring: Literal["", "true", "false"] = "", q: str = "", limit: int = 100,
                              after: str = "", draft: int | None = None,
                              practice: int | None = None) -> list[dict]:
    """The tasks of the project the app is bound to, that you may read, for a holder of the
    app's task `read` role. `status`, `category`: comma lists. `recurring=true` keeps the
    recurring templates; `template` (a key) keeps one template's instances. At most `limit` tasks (200 at
    most), by due date with undated ones last, saying beside them whether `more` match, and `next`, which as
    `after` (same filters) reads the next page (over REST: the headers `X-Canopy-More`, `X-Canopy-Next`). 404 when the app
    declares no tasks or its project is not there; 409 in a draft."""
    inst = _installation(request, workspace, key, guest_ok=True)
    _live_only(draft, practice)
    try:
        page = app_tasks.query(inst, request.user, status=status, category=category, due_after=due_after,
                               due_before=due_before, template=template, recurring=recurring, q=q, limit=limit,
                               after=after)
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    paging.answer_headers(response, page)
    return page.rows


@router.post("/workspace-apps/{workspace}/{key}/tasks/actions/{name}", response={200: dict, 201: dict},
             summary="Run one of an app's declared task actions, as yourself")
@gate("member", "app-guest", kind="content",
      viewer_write="the app's task declaration names the role; holding it is the admin's consent for that project")
def act_workspace_app_task(request: HttpRequest, workspace: str, key: str, name: str, payload: TaskActionIn,
                           draft: int | None = None,
                           practice: int | None = None) -> Status:
    """Create, finish, reopen, comment on, make this period's instance of, or change the
    declared fields of a task in the app's project, as the declaration allows. Never starts an
    agent's turn. 201 when a task was made. 404 for a task outside the project or an action
    not declared; 403 without the action's role; 409 in a draft or on a task in the wrong state."""
    inst = _installation(request, workspace, key, guest_ok=True)
    _live_only(draft, practice)
    try:
        out, made = app_tasks.act_task(inst, request.user, name, payload.key, payload.input)
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    return Status(201 if made else 200, out)


@router.post("/workspace-apps/{workspace}/{key}/ai/complete", response=dict,
             summary="Ask canopy's AI model, from a page of an app that declares AI use")
@gate("member", kind="action",
      viewer_write="a model call writes nothing; it is the app's declared use, logged per viewer and rate-limited")
def ai_complete_workspace_app(request: HttpRequest, workspace: str, key: str, payload: AiCompleteIn,
                              draft: int | None = None,
                              practice: int | None = None) -> dict:
    """`canopy.ai.complete` from a member page: the app's manifest must declare `ai`. `model` is
    an alias (`fast`, `smart`), never a model id. Answers `{text, content, stop_reason, model,
    usage}` (plus `json` when `json_schema` was asked). 403 without the declaration, 429 over
    the per-viewer limit, 502/503 when the model fails or AI is off. In a draft's test copy the answer
    is the app's own made-up one (its manifest's `samples.ai`), never the model's: 409 when none fits."""
    inst = _installation(request, workspace, key)
    try:
        space = _space(request, inst, draft, practice)
        m = services.manifest_for(inst, space)
        if space != LIVE:
            return app_ai.test_copy_answer(payload.model_dump(by_alias=True), manifest=m,
                                           made_up=services.samples_for(inst, space, m))
        return app_ai.complete(inst, request.user, payload.model_dump(by_alias=True), space=space, manifest=m)
    except app_ai.Refused as exc:
        raise HttpError(exc.status, str(exc)) from exc
    except app_ai.RateLimited as exc:
        raise ProblemError(429, "Too many requests", type_=TYPE_RATE_LIMIT, detail=str(exc)) from exc
    except services.Refused as exc:
        raise _refusal(exc) from exc


@router.get("/workspace-apps/{workspace}/{key}/records/{record_id}/history", response=list[dict],
            summary="Every action that wrote one record, newest first")
@gate("member", "app-guest")
def workspace_app_record_history(request: HttpRequest, workspace: str, key: str, record_id: int,
                                 draft: int | None = None,
                                 practice: int | None = None) -> list[dict]:
    inst = _installation(request, workspace, key, guest_ok=True)
    try:
        space = _space(request, inst, draft, practice)
        return services.history(inst, roles=_roles(request, inst, space, services.manifest_for(inst, space)),
                                record_id=record_id, space=space, user=request.user)
    except services.Refused as exc:
        raise _refusal(exc) from exc


def _file_field(m: dict, collection: str, field: str, *, public: bool) -> dict:
    spec = (m["collections"].get(collection) or {}).get("fields", {}).get(field)
    if not spec or spec["type"] != "file":
        raise HttpError(422, f"'{collection}.{field}' is not a file field")
    if public and not any(a["role"] == "public" and a["collection"] == collection and field in a["input"]
                          and a.get("enabled", True) for a in m["actions"].values()):
        raise HttpError(404, "not found")
    return spec


@router.post("/workspace-apps/{workspace}/{key}/files", response={201: FileOut},
             summary="Upload a file for a file field (then pass its id to an action)")
@gate("member", "app-guest", kind="content", viewer_write="the action that uses the file checks the role; an unused upload is swept")
def upload_workspace_app_file(request: HttpRequest, workspace: str, key: str, collection: Form[str],
                              field: Form[str], file: File[UploadedFile], draft: int | None = None,
                              practice: int | None = None) -> Status:
    inst = _installation(request, workspace, key, guest_ok=True)
    try:
        space = _space(request, inst, draft, practice)
        spec = _file_field(services.manifest_for(inst, space), collection, field, public=False)
        f = services.upload(inst, space=space, name=file.name, content_type=file.content_type, body=file.read(),
                            label=request.user.email, client_ip=client_ip(request), accept=spec["accept"],
                            max_mb=spec["max_mb"])
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except services.TooManyRequests as exc:
        raise ProblemError(429, "Too many requests", type_=TYPE_RATE_LIMIT, detail=TOO_MANY_UPLOADS) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    return Status(201, FileOut(id=f.pk, name=f.name, size=f.size, content_type=f.content_type))


@router.get("/workspace-apps/{workspace}/{key}/files/{file_id}", response={200: None},
            summary="Download a file a record you can read points at")
@gate("member", "app-guest")
def download_workspace_app_file(request: HttpRequest, workspace: str, key: str, file_id: int,
                                draft: int | None = None,
                                practice: int | None = None):
    inst = _installation(request, workspace, key, guest_ok=True)
    try:
        space = _space(request, inst, draft, practice)
        f = services.readable_file(inst, roles=_roles(request, inst, space, services.manifest_for(inst, space)),
                                   file_id=file_id, space=space, user=request.user)
    except services.Refused as exc:
        raise _refusal(exc) from exc
    response = HttpResponse(services.file_bytes(f), content_type=f.content_type)
    response["Content-Disposition"] = f'attachment; filename="{f.name}"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


# --- the key of an app's encrypted collections (encrypted_records.py) ------------------------------------


def _keyed_app(request: HttpRequest, workspace: str, key: str) -> AppInstallation:
    """An app with encrypted collections, for someone who may hold its key: 404 when it has none, 403 without a
    role that reads them. A write to the key also needs a passkey confirmation in the browser, never a token."""
    inst = _installation(request, workspace, key, guest_ok=True)
    if inst.vault_id is None or not encrypted_records.collections(inst.manifest):
        raise HttpError(404, "this app has no encrypted data")
    if not encrypted_records.is_eligible(inst, request.user):
        raise HttpError(403, "you have no role here that opens this app's encrypted data")
    return inst


def _keyed(fn, inst: AppInstallation, **kwargs):
    try:
        return fn(inst, **kwargs)
    except ZkError as exc:
        raise zk_problem(exc) from exc
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc


def _vault_state(inst: AppInstallation, user) -> AppVaultOut:
    inst = AppInstallation.objects.select_related("vault__workspace", "live__published_by").get(pk=inst.pk)
    return AppVaultOut(**encrypted_records.state(inst, user))


@router.get("/workspace-apps/{workspace}/{key}/vault", response=AppVaultOut,
            summary="The key of an app's encrypted data: who holds it, who waits, and its ciphertext")
@gate("member", "app-guest", step_up="ciphertext and public keys only, which canopy-web cannot open")
def get_workspace_app_vault(request: HttpRequest, workspace: str, key: str) -> AppVaultOut:
    """For someone holding an app role that reads an encrypted collection. The values open only in the browser of a
    person who holds a copy of the key."""
    return _vault_state(_keyed_app(request, workspace, key), request.user)


@router.post("/workspace-apps/{workspace}/{key}/vault/enable", response=AppVaultOut,
             summary="Set up an app's encryption: its first key, made in your browser")
@gate("member", "app-guest", setting=True, step_up=True,
      viewer_write="the app role that reads the encrypted data decides who may hold its key, not the workspace role")
def enable_workspace_app_vault(request: HttpRequest, workspace: str, key: str, payload: ZkEnableIn) -> AppVaultOut:
    inst = _keyed_app(request, workspace, key)
    stepup.require_recent_step_up(request)
    _keyed(encrypted_records.enable, inst, kv=payload.kv, wraps=payload.wraps, values=payload.values, user=request.user)
    return _vault_state(inst, request.user)


@router.post("/workspace-apps/{workspace}/{key}/vault/wraps", response=AppVaultOut,
             summary="Let people waiting for an app's key in, from your own copy")
@gate("member", "app-guest", setting=True, step_up=True,
      viewer_write="only someone who already holds the app's key can pass it on, to someone the app's roles admit")
def add_workspace_app_vault_wraps(request: HttpRequest, workspace: str, key: str, payload: ZkWrapsIn) -> AppVaultOut:
    inst = _keyed_app(request, workspace, key)
    stepup.require_recent_step_up(request)
    _keyed(encrypted_records.let_in, inst, kv=payload.kv, wraps=payload.wraps, user=request.user)
    return _vault_state(inst, request.user)


@router.post("/workspace-apps/{workspace}/{key}/vault/rotate", response=AppVaultOut,
             summary="Change an app's key: a new vault key and data key for those who still qualify")
@gate("member", "app-guest", setting=True, step_up=True,
      viewer_write="only someone who already holds the app's key can replace it")
def rotate_workspace_app_vault(request: HttpRequest, workspace: str, key: str, payload: ZkRotateIn) -> AppVaultOut:
    inst = _keyed_app(request, workspace, key)
    stepup.require_recent_step_up(request)
    _keyed(encrypted_records.rotate, inst, new_kv=payload.new_kv, wraps=payload.wraps, values=payload.values, user=request.user)
    return _vault_state(inst, request.user)


@router.put("/workspace-apps/{workspace}/{key}/vault/approved-version", response=AppVaultOut,
            summary="Record, under the app's key, the live version allowed to open its data")
@gate("member", "app-guest", setting=True, step_up=True,
      viewer_write="only someone who already holds the app's key can write this value")
def approve_workspace_app_version(request: HttpRequest, workspace: str, key: str, payload: ZkValuesIn) -> AppVaultOut:
    inst = _keyed_app(request, workspace, key)
    stepup.require_recent_step_up(request)
    _keyed(encrypted_records.approve_version, inst, kv=payload.kv, values=payload.values, user=request.user)
    return _vault_state(inst, request.user)


@router.get("/workspace-apps/{workspace}/{key}/vault/reseal", response=list[AppToResealOut],
            summary="Records still to be sealed under the app's current key")
@gate("member", "app-guest")
def list_workspace_app_reseal(request: HttpRequest, workspace: str, key: str, after: int = 0) -> list[AppToResealOut]:
    """A page of them, by id, past `after`."""
    inst = _keyed_app(request, workspace, key)
    return [AppToResealOut(**r) for r in _keyed(encrypted_records.to_reseal, inst, user=request.user, after=after)]


@router.post("/workspace-apps/{workspace}/{key}/vault/reseal", response=AppResealOut,
             summary="Replace records with the same ones sealed under the app's current key")
@gate("member", "app-guest", kind="content",
      viewer_write="needs a copy of the app's key; it replaces a record only with a sealed one, as it was read")
def reseal_workspace_app_records(request: HttpRequest, workspace: str, key: str, payload: AppResealIn) -> AppResealOut:
    inst = _keyed_app(request, workspace, key)
    return AppResealOut(**_keyed(encrypted_records.reseal, inst, records=payload.records, user=request.user))


# --- role grants ------------------------------------------------------------------------------


def _grant_roles(inst: AppInstallation) -> set[str]:
    return set(inst.manifest.get("roles") or {}) | {access.MAINTAINER}


def _grant_out(g: AppRoleGrant, mine: set[str]) -> GrantOut:
    """One grant as a viewer in `mine` may read it: a team they are not in is "a team elsewhere"."""
    if g.team_id is None:
        return GrantOut(id=g.pk, email=g.user.email, role=g.role, granted_at=g.granted_at)
    if g.team_id not in mine:
        return GrantOut(id=g.pk, kind="team", team=teams.ELSEWHERE, name=f"a team {teams.ELSEWHERE}", role=g.role,
                        granted_at=g.granted_at)
    return GrantOut(id=g.pk, kind="team", team=g.team_id, name=g.team.display_name or g.team_id, role=g.role,
                    granted_at=g.granted_at)


@router.get("/workspace-apps/{workspace}/{key}/grants", response=list[GrantOut],
            summary="App roles given to members or teams by name")
@gate("members.manage")
def list_workspace_app_grants(request: HttpRequest, workspace: str, key: str) -> list[GrantOut]:
    """Each grant names a person or a team (`kind`). A team's grant is held by each of its people who is a
    member of this workspace; to someone not in the team it reads "a team elsewhere"."""
    inst = _installation(request, workspace, key, enabled=False)
    if not access.may_grant(request.user, workspace):
        raise HttpError(403, "granting app roles needs the members permission (admin)")
    mine = wsvc.user_workspace_slugs(request.user)
    return [_grant_out(g, mine) for g in inst.grants.select_related("user", "team")]


@router.post("/workspace-apps/{workspace}/{key}/grants", response={201: GrantOut},
             summary="Give a workspace member or a team one of an app's roles (or a member `maintainer`)")
@gate("members.manage", setting=True)
def add_workspace_app_grant(request: HttpRequest, workspace: str, key: str, payload: GrantIn) -> Status:
    """Name a member by `email`, or a `team` of this workspace's organisation you are in (a team you are not
    in is the same 422 as none): each of the team's people who is a member of this workspace holds the role,
    and someone who leaves the team stops holding it. A team is given the app's own roles, not `maintainer`."""
    inst = _installation(request, workspace, key, enabled=False)
    if not access.may_grant(request.user, workspace):
        raise HttpError(403, "granting app roles needs the members permission (admin)")
    if payload.role not in _grant_roles(inst):
        raise HttpError(422, f"'{payload.role}' is not a role of this app")
    if bool(payload.email.strip()) == bool(payload.team.strip()):
        raise HttpError(422, "name a member (`email`) or a `team`, not both")
    if payload.team.strip():
        return Status(201, _grant_to_team(request, inst, payload.team.strip(), payload.role))
    user = User.objects.filter(email__iexact=payload.email.strip()).first()
    if user is None or not perms.can(user, workspace, perms.READ):
        raise HttpError(422, "app roles go only to members of the workspace")
    grant, _ = AppRoleGrant.objects.get_or_create(installation=inst, user=user, role=payload.role,
                                                  defaults={"granted_by": request.user})
    return Status(201, GrantOut(id=grant.pk, email=user.email, role=grant.role, granted_at=grant.granted_at))


def _grant_to_team(request: HttpRequest, inst: AppInstallation, slug: str, role: str) -> GrantOut:
    team = Workspace.objects.filter(slug=slug, kind=Workspace.TEAM).first()
    roots = wsvc.tree_roots({slug, inst.workspace_id})
    if team is None or not wsvc.is_member(request.user, slug) or roots[slug] != roots[inst.workspace_id]:
        # one answer for a team that is not there and one the caller is not in
        raise HttpError(422, f"no team '{slug}' of this organisation that you are in")
    if role == access.MAINTAINER:
        raise HttpError(422, "a team is given the app's own roles; name a person to publish new versions")
    grant, _ = AppRoleGrant.objects.get_or_create(installation=inst, team=team, role=role,
                                                  defaults={"granted_by": request.user})
    grant.team = team
    return _grant_out(grant, {slug})


@router.delete("/workspace-apps/{workspace}/{key}/grants/{grant_id}", response={204: None},
               summary="Take back an app role given by name")
@gate("members.manage", setting=True)
def delete_workspace_app_grant(request: HttpRequest, workspace: str, key: str, grant_id: int):
    inst = _installation(request, workspace, key, enabled=False)
    if not access.may_grant(request.user, workspace):
        raise HttpError(403, "granting app roles needs the members permission (admin)")
    inst.grants.filter(pk=grant_id).delete()
    return Status(204, None)


@router.post("/workspace-apps/{workspace}/{key}/actions/{action}/bulk", response=dict,
             summary="Run one of an app's bulk actions over many records (bulk reject)")
@gate("member", "app-guest", kind="content",
      viewer_write="an app action declares its own role; services.act refuses a caller without it")
def bulk_act_workspace_app(request: HttpRequest, workspace: str, key: str, action: str, payload: BulkActionIn,
                           draft: int | None = None,
                           practice: int | None = None) -> dict:
    inst = _installation(request, workspace, key, guest_ok=True)
    try:
        space = _space(request, inst, draft, practice)
        m = services.manifest_for(inst, space)
        app_practice.refuse_encrypted(space, m, (m["actions"].get(action) or {}).get("collection") or "")
        ids = list(payload.records)
        return services.act_bulk(inst, roles=_roles(request, inst, space, m), action=action,
                                 record_ids=ids, input=payload.input, params=payload.params,
                                 user=request.user, space=space, manifest=m,
                                 confirmed=outbox.confirmed(payload.confirm_email, inst, request.user, action, ids,
                                                            payload.input, payload.params))
    except outbox.NeedsConfirmation as exc:
        raise _confirm_email(exc, inst, request.user, action, list(payload.records), payload) from exc
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc


@router.post("/workspace-apps/{workspace}/{key}/actions/{action}/create-many", response=list[dict],
             summary="Create up to 200 records with one of an app's create actions, all or none")
@gate("member", "app-guest", kind="content",
      viewer_write="an app action declares its own role; services.act refuses a caller without it")
def create_many_workspace_app(request: HttpRequest, workspace: str, key: str, action: str, payload: CreateManyIn,
                              draft: int | None = None,
                              practice: int | None = None) -> list[dict]:
    """`inputs` holds one action input per record (1 to 200). Each is checked and recorded in the history as if created
    alone; if one is refused none is saved, and the error names its row, counted from 1. An action that sends email or
    starts a job is refused: call it once per record. Answers the new records in the order given."""
    inst = _installation(request, workspace, key, guest_ok=True)
    try:
        space = _space(request, inst, draft, practice)
        m = services.manifest_for(inst, space)
        app_practice.refuse_encrypted(space, m, (m["actions"].get(action) or {}).get("collection") or "")
        return services.create_many(inst, roles=_roles(request, inst, space, m), action=action, inputs=payload.inputs,
                                    params=payload.params, user=request.user, space=space, manifest=m)
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc


@router.post("/workspace-apps/{workspace}/{key}/opened", response=PageReportOut,
             summary="Count one opening of an app's page, or one error in it (the page's own canopy screen sends this)")
@gate("member", "app-guest", kind="telemetry",
      viewer_write="adds one to a total with nobody's name on it; changes nothing the app holds")
def report_workspace_app_page(request: HttpRequest, workspace: str, key: str, payload: PageReportIn) -> dict:
    inst = _installation(request, workspace, key, guest_ok=True)
    return {"recorded": page_health.record(inst, **payload.dict(), who=str(request.user.pk))}


@router.get("/workspace-apps/{workspace}/{key}/page-health", response=PageHealthOut,
            summary="How an app's live pages are doing: openings and errors, as totals (maintainers)")
@gate("member")
def get_workspace_app_page_health(request: HttpRequest, workspace: str, key: str) -> dict:
    """The last 30 days: how often each page was opened, and each error by type, line in the page's code and version,
    with the number of openings it happened in. For maintainers and admins. Never who, what the error said, or any
    record. An app with encrypted collections has no lines."""
    inst = _installation(request, workspace, key, enabled=False)
    _require_maintain(request, inst)
    return page_health.summary(inst)


@router.post("/workspace-apps/{workspace}/{key}/links/{link}/{record_id}", response=LinkOut,
             summary="Make a record's private link (to send a candidate by hand)")
@gate("member", kind="content", viewer_write="needs the app role that reads the link's collection",
      step_up="the link opens only the fields the link declares on one record the caller can already read, "
              "and its actions are the link's own — it grants nothing the caller's session doesn't")
def make_workspace_app_link(request: HttpRequest, workspace: str, key: str, link: str, record_id: int,
                            draft: int | None = None,
                            practice: int | None = None) -> LinkOut:
    inst = _installation(request, workspace, key)
    if practice:
        raise HttpError(409, "a private link opens a real record, so practice makes none")
    space = _space(request, inst, draft)
    m = services.manifest_for(inst, space)
    spec = (m.get("links") or {}).get(link)
    if spec is None:
        raise HttpError(404, f"no link '{link}'")
    roles = _roles(request, inst, space, m)
    if not services.may_read(m["collections"][spec["collection"]], roles):
        raise HttpError(403, f"making this link needs the role that reads '{spec['collection']}'")
    rec = inst.records.filter(space=space, collection=spec["collection"], pk=record_id).first()
    sc = services.scope_for(inst, m, space, request.user, roles)
    if rec is None or (sc and not sc.sees(rec.collection, rec.pk)):
        raise HttpError(404, f"no {spec['collection']} {record_id}")
    token = services.mint_link(inst, link, rec)
    return LinkOut(url=services.link_url(inst, token), token=token, days=spec["days"])


@router.get("/workspace-apps/{workspace}/{key}/retention", response=list[dict],
            summary="What the app's retention rules would anonymize or delete now")
@gate("member")
def preview_workspace_app_retention(request: HttpRequest, workspace: str, key: str) -> list[dict]:
    inst = _installation(request, workspace, key)
    _require_maintain(request, inst)
    return services.retention_preview(inst)


@router.post("/workspace-apps/{workspace}/{key}/retention", response=dict,
             summary="Run the app's retention rules now (the clock also runs them daily)")
@gate("integrations", setting=True)
def apply_workspace_app_retention(request: HttpRequest, workspace: str, key: str) -> dict:
    inst = _installation(request, workspace, key)
    _require_manage(request, workspace)
    return services.retention_apply(inst)


@router.get("/workspace-apps/{workspace}/{key}/subject-export", response=dict,
            summary="Everything the app holds about one person, by email (a data-subject access request)")
@gate("integrations")
def export_workspace_app_subject(request: HttpRequest, workspace: str, key: str, email: str) -> dict:
    inst = _installation(request, workspace, key)
    _require_manage(request, workspace)
    try:
        return services.subject_export(inst, email=email)
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc


# --- the public pages ----------------------------------------------------------------------
# `auth=None`, and `/api/public-apps/` is allowlisted in apps/common/middleware.py.
# Every route answers 404 alike for "no such workspace", "no such app", "switched
# off" and "not public", so the public pages reveal nothing a visitor was not shown.


def _public(workspace: str, key: str) -> AppInstallation:
    inst = (AppInstallation.objects.select_related("workspace")
            .filter(workspace_id=workspace, key=key, enabled=True, public=True).first())
    if inst is None or not any(p["audience"] == "public" for p in inst.manifest["pages"]):
        raise HttpError(404, "not found")
    return inst


def _public_schema(m: dict) -> dict:
    """Only what a visitor's pages need: the public fields, and the public forms' inputs."""
    full = _schema(m)
    out = {}
    for name, c in m["collections"].items():
        visible = set((c.get("public") or {}).get("fields") or [])
        visible |= {f for a in m["actions"].values() if a["role"] == "public" and a["collection"] == name
                    and a.get("enabled", True) for f in a["input"]}
        if visible:
            out[name] = {**full[name], "fields": {k: v for k, v in full[name]["fields"].items() if k in visible}}
    out["_actions"] = {k: v for k, v in full["_actions"].items() if v["role"] == "public" and v["enabled"]}
    out["_feeds"] = {name: c["public"]["feed"]["page"] for name, c in m["collections"].items()
                     if (c.get("public") or {}).get("feed")}
    return out


@public_router.get("/public-apps/{workspace}/{key}", response=PublicAppOut, auth=None,
                   summary="An app's public pages (anonymous)")
@gate("anonymous")
def get_public_app(request: HttpRequest, workspace: str, key: str) -> PublicAppOut:
    inst = _public(workspace, key)
    ws: Workspace = inst.workspace
    m = inst.manifest
    return PublicAppOut(key=inst.key, name=inst.name, workspace=ws.slug, workspace_name=ws.display_name,
                        pages=[PageOut(**p) for p in m["pages"] if p["audience"] == "public"],
                        shared=m.get("shared", ""), data_model=_public_schema(m), settings=_settings(m))


@public_router.get("/public-apps/{workspace}/{key}/query", response=list[dict], auth=None,
                   summary="Read an app collection's public projection (anonymous)")
@gate("anonymous")
def query_public_app(request: HttpRequest, response: HttpResponse, workspace: str, key: str, collection: str,
                     where: str = "", order: str = "-created_at", limit: int = 100, after: str = "",
                     count: bool = False) -> list[dict]:
    """Paged and matched as `query_workspace_app` is, within the public projection."""
    inst = _public(workspace, key)
    try:
        page = services.read_page(inst, roles={"public"}, collection=collection, where=_where(where), order=order,
                                  limit=limit, public=True, after=after, count=count)
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    paging.answer_headers(response, page)
    return page.rows


@public_router.post("/public-apps/{workspace}/{key}/actions/{action}", response=dict, auth=None,
                    summary="Submit one of an app's public forms (anonymous, rate-limited)")
@gate("anonymous", kind="request")  # a form a visitor submits for the workspace to decide on; grants nothing
def act_public_app(request: HttpRequest, workspace: str, key: str, action: str, payload: ActionIn) -> dict:
    inst = _public(workspace, key)
    if payload.input.pop("website", None):  # the honeypot: a bot filled the hidden field
        return {"id": 0}
    try:
        return services.act(inst, roles={"public"}, action=action, record_id=None, input=payload.input,
                            user=request.user, client_ip=client_ip(request), public=True)
    except services.TooManyRequests as exc:
        raise ProblemError(429, "Too many requests", type_=TYPE_RATE_LIMIT,
                           detail="Too many submissions from this address. Try again later.") from exc
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc


@public_router.post("/public-apps/{workspace}/{key}/files", response={201: FileOut}, auth=None,
                    summary="Upload a file for a public form's file field (anonymous, rate-limited)")
@gate("anonymous", kind="request")  # bytes for a public form's file field; unread until a form claims them
def upload_public_app_file(request: HttpRequest, workspace: str, key: str, collection: Form[str],
                           field: Form[str], file: File[UploadedFile]) -> Status:
    inst = _public(workspace, key)
    spec = _file_field(inst.manifest, collection, field, public=True)
    try:
        f = services.upload(inst, space=LIVE, name=file.name, content_type=file.content_type, body=file.read(),
                            label="", client_ip=client_ip(request), accept=spec["accept"], max_mb=spec["max_mb"])
    except services.TooManyRequests as exc:
        raise ProblemError(429, "Too many requests", type_=TYPE_RATE_LIMIT, detail=TOO_MANY_UPLOADS) from exc
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    return Status(201, FileOut(id=f.pk, name=f.name, size=f.size, content_type=f.content_type))


@public_router.post("/public-apps/{workspace}/{key}/opened", response=PageReportOut, auth=None,
                    summary="Count one opening of a public page, or one error in it (anonymous, rate-limited)")
@gate("anonymous", kind="telemetry")
def report_public_app_page(request: HttpRequest, workspace: str, key: str, payload: PageReportIn) -> dict:
    inst = _public(workspace, key)
    return {"recorded": page_health.record(inst, **{**payload.dict(), "version": None}, who=client_ip(request) or "",
                                           public=True)}


@public_router.get("/public-apps/{workspace}/{key}/feed/{collection}.json", response=list[dict], auth=None,
                   summary="A public collection's schema.org JobPosting feed (anonymous)")
@gate("anonymous")
def feed_public_app(request: HttpRequest, workspace: str, key: str, collection: str) -> list[dict]:
    inst = _public(workspace, key)
    try:
        return services.feed(inst, collection)
    except services.Refused as exc:
        raise _refusal(exc) from exc


@public_router.get("/public-apps/{workspace}/{key}/feed/{collection}.xml", response={200: None}, auth=None,
                   summary="The same feed as XML, for job boards that pull one (anonymous)")
@gate("anonymous")
def feed_xml_public_app(request: HttpRequest, workspace: str, key: str, collection: str):
    inst = _public(workspace, key)
    try:
        return HttpResponse(services.feed_xml(inst, collection), content_type="application/xml; charset=utf-8")
    except services.Refused as exc:
        raise _refusal(exc) from exc


# --- the private link ------------------------------------------------------------------------
# A private link names ONE record (services.mint_link). Its holder needs no
# account: the signed token is the credential. It works while the app is
# switched on, public pages or not — a candidate answers an offer whether or not
# the careers page is live. Every failure is the same 404.


def _link(workspace: str, key: str, token: str) -> tuple[AppInstallation, dict]:
    inst = (AppInstallation.objects.select_related("workspace")
            .filter(workspace_id=workspace, key=key, enabled=True).first())
    if inst is None:
        raise HttpError(404, "this link is not valid")
    try:
        return inst, services.verify_link(inst, token)
    except services.Refused as exc:
        raise _refusal(exc) from exc


@public_router.get("/public-apps/{workspace}/{key}/link/{token}", response=LinkPageOut, auth=None,
                   summary="The page behind a private link (anonymous; the token is the credential)")
@gate("anonymous")
def get_link_page(request: HttpRequest, workspace: str, key: str, token: str) -> LinkPageOut:
    inst, link = _link(workspace, key, token)
    view = services.link_view(inst, link)
    ws: Workspace = inst.workspace
    return LinkPageOut(key=inst.key, name=inst.name, workspace=ws.slug, workspace_name=ws.display_name,
                       link=view["link"], label=view["label"], record=view["record"], page=PageOut(**view["page"]),
                       shared=link["manifest"].get("shared", ""),
                       actions=view["actions"], data_model=view["data_model"], settings=_settings(link["manifest"]),
                       draft=view["draft"])


@public_router.post("/public-apps/{workspace}/{key}/link/{token}/actions/{action}", response=dict, auth=None,
                    summary="Run a link action on the link's own record (anonymous, rate-limited)")
@gate("anonymous", kind="request")  # changes only the one record the signed link names, through declared fields
def act_link_page(request: HttpRequest, workspace: str, key: str, token: str, action: str,
                  payload: ActionIn) -> dict:
    inst, link = _link(workspace, key, token)
    try:
        return services.act(inst, roles={"link"}, action=action, record_id=link["record"], input=payload.input,
                            user=request.user, client_ip=client_ip(request), space=link["space"],
                            manifest=link["manifest"], link=link)
    except services.TooManyRequests as exc:
        raise ProblemError(429, "Too many requests", type_=TYPE_RATE_LIMIT, detail="Too many requests.") from exc
    except services.Refused as exc:
        raise _refusal(exc) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
