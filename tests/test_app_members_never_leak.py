"""An app member reaches exactly the app their scope names, at its role, and nothing else of the workspace.

An app member (role `app_member` to people and agents, stored as `WorkspaceMembership.GUEST`,
docs/architecture/access.md § App members; called "guest" below, as the code does) is listed in the
workspace and invited and removed like any member, but every membership reader answers None
for them unless its caller opts in. This walks the real OpenAPI schema as a guest of the
personal-project guard's workspace (`tests/test_personal_project_never_leaks.py`, whose world
writes a sentinel into every text field it holds), with two apps installed there: the guest's
own (`household`, at `assistant`) and one they are not in (`secretapp`). Every GET must come
back with no sentinel, no member's address, no agent's name, and no record of the other app.

Beside the walk: the decisions that are not routes (access-list lines, mail routes, MCP caller
resolution, the permission table) treat the guest as outside, and the controls — the guest
reads and acts in their app at exactly their role, and a member reads what the walk kept out.
"""
from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.core import mail

from apps.agents import grants
from apps.agents.models import AgentGrant
from apps.workspace_apps import access as app_access
from apps.workspace_apps.models import AppInstallation
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceInvite, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.personal_project_world import (
    MARK,
    _body,
    _client,
    _get_routes,
    _make_world,
    _query_variants,
    get_urls,
    path_values,
)

pytestmark = [pytest.mark.guard, pytest.mark.django_db]

J = "application/json"
HOUSE = "hsldok"          # the guest's own app's records: these they may read
SECRET = "scrtapp"        # the other app's records: these they may not


def _manifest(key: str, name: str, role: str, collection: str) -> dict:
    return {
        "key": key, "name": name,
        "roles": {role: {"description": f"{name} {role}"}, "parent": {"capability": "content.write"}},
        "collections": {collection: {"read": role, "fields": {"title": {"type": "text", "required": True}}}},
        "actions": {
            "add": {"role": role, "op": "create", "collection": collection, "input": ["title"]},
            "plan": {"role": "parent", "op": "create", "collection": collection, "input": ["title"]},
        },
        "pages": [{"slug": "list", "role": role, "code": "function View({data}){return <Table rows={data.v} columns={[]}/>}",
                   "sources": [{"alias": "v", "collection": collection}]}],
    }


@built_once
def world() -> dict:
    w = _make_world()
    ws, admin = w["ws"], w["wsadmin"]
    owner = User.objects.create_user("gowner", "gowner@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    c = _client(owner)
    for key, name, role, coll, mark in (("household", "Household", "assistant", "chore", HOUSE),
                                        ("secretapp", "Secret", "keeper", "secret", SECRET)):
        r = c.post(f"/api/workspace-apps/{ws.slug}/", {"manifest": _manifest(key, name, role, coll)}, content_type=J)
        assert r.status_code == 201, r.content
        r = c.post(f"/api/workspace-apps/{ws.slug}/{key}/actions/plan", {"input": {"title": f"{mark}-record"}},
                   content_type=J)
        assert r.status_code == 200, r.content
    # The guest arrives the way a guest does: an invite with a scope, accepted.
    r = c.post(f"/api/workspaces/{ws.slug}/invites/",
               {"email": "addy@jacksonhome.org", "role": "app_member", "scope": {"apps": {"household": "assistant"}}},
               content_type=J)
    assert r.status_code == 201, r.content
    guest = User.objects.create_user("addy", "addy@jacksonhome.org", "pw")
    token = WorkspaceInvite.objects.get(email="addy@jacksonhome.org").token
    assert _client(guest).post(f"/api/workspaces/invites/{token}/accept").status_code == 200
    return {**w, "owner": owner, "admin": admin, "guest": guest,
            "household": AppInstallation.objects.get(workspace=ws, key="household"),
            "secretapp": AppInstallation.objects.get(workspace=ws, key="secretapp")}


# ---- what the guest is ------------------------------------------------------------------


def test_accepting_a_guest_invite_makes_exactly_a_scoped_guest(world):
    row = WorkspaceMembership.objects.get(user=world["guest"], workspace=world["ws"])  # authz-exempt: the test's own check
    assert (row.role, row.scope) == ("guest", {"apps": {"household": "assistant"}})


def test_every_membership_reader_treats_a_guest_as_outside(world):
    guest, ws = world["guest"], world["ws"]
    assert wsvc.member_role(guest, ws) is None and not wsvc.is_member(guest, ws.slug)
    assert wsvc.membership(guest, ws) is None
    assert wsvc.member_role(guest, ws, include_guests=True) == "guest"
    assert ws.slug not in wsvc.member_roles(guest) and ws.slug not in wsvc.member_roles_of([guest])[guest.pk]
    assert ws.slug not in wsvc.user_workspace_slugs(guest)
    assert guest.pk not in wsvc.member_user_ids(ws) and guest.pk not in wsvc.workspace_member_ids(ws)
    assert wsvc.user_default_workspace(guest) is None
    assert not wsvc.has_role_at_least(guest, ws, WorkspaceMembership.VIEWER)
    assert all(not perms.can(guest, ws, p) for p in perms.MINIMUM_ROLE)
    assert perms.slugs_with(guest, perms.READ) == set()
    assert wsvc.workspace_slugs_for_user_id(guest.pk, ws.slug) == set()
    # The permission table never reaches a guest, and no access-list line can name one.
    assert WorkspaceMembership.GUEST not in perms.MINIMUM_ROLE.values()
    assert not perms.is_role("guest") and not perms.role_meets("guest", "")
    assert perms.ROLES.permissions_of("guest") == frozenset()
    from apps.workspaces import login_gate

    assert not login_gate.can_create_workspace(guest)


def test_access_list_lines_for_everyone_in_the_workspace_do_not_match_a_guest(world):
    ws, agent, guest = world["ws"], world["lead_agent"], world["guest"]
    for at_least in ("", WorkspaceMembership.VIEWER):
        AgentGrant.objects.filter(agent=agent).delete()
        line = AgentGrant.objects.create(agent=agent, kind=AgentGrant.WORKSPACE, subject_workspace=ws,
                                         at_least=at_least, role="read_only")
        asker = grants.Identity(user=guest, email=guest.email, verified=True)
        assert not grants.matches(line, asker)
        assert grants.resolve(agent, asker).role is None
        bulk = grants.Identity(user=guest, email=guest.email, verified=True,
                               workspace_roles=wsvc.member_roles_of([guest])[guest.pk])
        assert not grants.matches(line, bulk)
        # The control: a viewer of the same workspace matches the same line.
        assert grants.matches(line, grants.Identity(user=world["editor"], email="editor@dimagi.com", verified=True))


def test_an_app_role_line_opens_the_one_app_entry_to_an_app_member_and_nothing_more(world):
    """The second (and only other) line that names an app member: everyone holding an app role in one app,
    opening only the agent's entry for that app. It matches them while they hold the role, and no longer."""
    from apps.agents import app_entries, profile_settings, roles, turn_context  # noqa: PLC0415 — this case only

    agent, guest = world["lead_agent"], world["guest"]
    AgentGrant.objects.filter(agent=agent).delete()
    profile_settings.set_app_entry(agent, "household", {}, by=world["owner"])
    profile_settings.set_app_entry(agent, "secretapp", {}, by=world["owner"])
    agent.refresh_from_db()
    entry = app_entries.entry_for_app(agent.interface, "household")
    r = _client(world["owner"]).post(f"/api/agents/{agent.slug}/access-list", {
        "kind": "app_role", "app": "household", "app_role": "assistant", "host_site": entry}, content_type=J)
    assert r.status_code == 201, r.content
    ctx = turn_context.for_asker(agent, guest, verified=True)
    assert (ctx.access, ctx.stamped, ctx.held_permissions) == ("confined", entry, [roles.use(entry)])
    for other in ("ask", app_entries.entry_for_app(agent.interface, "secretapp")):
        assert turn_context.for_asker(agent, guest, verified=True, requested=other).refused
    WorkspaceMembership.objects.filter(user=guest, workspace=world["ws"]).update(scope={"apps": {"secretapp": "keeper"}})  # authz-exempt: the test moves her
    assert turn_context.for_asker(agent, guest, verified=True).refused


def test_mail_routes_treat_a_guest_as_a_non_member(world):
    from apps.mail import domains
    from apps.mail.models import MailDomain

    d = MailDomain.objects.create(workspace=world["ws"], name="guard.test", status="verified")
    with pytest.raises(domains.DomainError):
        domains.save_route(d, local_part="addy", kind="forward", forward_to_user_id=world["guest"].pk)
    assert domains.save_route(d, local_part="ed", kind="forward", forward_to_user_id=world["editor"].pk)


def test_mcp_caller_resolution_treats_a_guest_as_a_non_member(world):
    from apps.mcp.tools.caller import TurnNotFound, _envelope_sync

    turn = world["turn"]
    with pytest.raises(TurnNotFound):
        _envelope_sync(world["guest"].pk, str(turn.pk))


# ---- the walk ---------------------------------------------------------------------------


def _values(w: dict) -> dict:
    v = path_values(w)
    return {**v, "key": [*v["key"], "household", "secretapp"], "collection": ["chore", "secret"],
            "user_id": [str(w["editor"].pk), str(w["guest"].pk)]}


#: What a guest must never read, beyond the guard world's sentinels: the other app's records,
#: the workspace's people and agents.
FORBIDDEN = [SECRET, "lead@dimagi.com", "wsadmin@dimagi.com", "gowner@dimagi.com", "Guard Lead", "Guard Outsider"]


def test_every_get_as_a_guest_shows_nothing_of_the_workspace_but_their_app(world):
    client = _client(world["guest"])
    values, queries = _values(world), _query_variants(world)
    leaks, broken, statuses, total, house_reads = [], [], {}, 0, 0
    for path, op in _get_routes():
        for url, query, echoed in get_urls(path, op, values, queries):
            resp = client.get(url, query)
            total += 1
            statuses[resp.status_code] = statuses.get(resp.status_code, 0) + 1
            if resp.status_code >= 500 and resp.status_code != 503:
                broken.append(url)
            text = _body(resp)
            for value in sorted(echoed + list(query.values()), key=len, reverse=True):
                if value:
                    text = text.replace(value, "")
            found = re.findall(MARK + r"[\w.-]*", text, re.I) + [f for f in FORBIDDEN if f in text]
            if found:
                leaks.append(f"{url} {query} [{resp.status_code}]: {sorted(set(found))[:4]}")
            house_reads += f"{HOUSE}-record" in text
    assert not leaks, "a guest read workspace data through:\n" + "\n".join(leaks)
    assert not broken, f"a route that errors cannot be shown not to leak: {sorted(set(broken))}"
    assert total > 500, f"only {total} requests: the walk is not walking"
    assert house_reads > 0, "the walk never reached the guest's own app: it proves nothing"


def test_a_member_reads_what_the_guest_walk_kept_out(world):
    """The control: the same routes answer a member with what the guest did not see."""
    from apps.workspace_apps.models import AppRoleGrant

    AppRoleGrant.objects.create(installation=world["secretapp"], user=world["owner"], role="keeper",
                                granted_by=world["owner"])
    owner = _client(world["owner"])
    assert SECRET in _body(owner.get("/api/workspace-apps/guardws/secretapp/query", {"collection": "secret"}))
    assert "lead@dimagi.com" in _body(owner.get("/api/workspaces/guardws/members/"))
    assert "Guard Lead" in _body(owner.get("/api/agents/", {"workspace": "guardws"}))


# ---- exactly their app, at exactly their role ---------------------------------------------


def test_a_guest_uses_exactly_their_app_at_exactly_their_role(world):
    guest, ws = _client(world["guest"]), "guardws"
    assert app_access.roles_for(world["guest"], world["household"]) == {"public", "assistant"}
    assert app_access.roles_for(world["guest"], world["secretapp"]) == {"public"}
    app = guest.get(f"/api/workspace-apps/{ws}/household")
    assert app.status_code == 200, app.content
    assert app.json()["my_roles"] == ["assistant", "public"] and not app.json()["may_maintain"]
    assert [p["slug"] for p in app.json()["pages"]] == ["list"]
    rows = guest.get(f"/api/workspace-apps/{ws}/household/query", {"collection": "chore"})
    assert rows.status_code == 200 and HOUSE in _body(rows)
    assert guest.post(f"/api/workspace-apps/{ws}/household/actions/add", {"input": {"title": "trash"}},
                      content_type=J).status_code == 200
    # Not the app's other role, not its maintenance, not the other app, not the app list.
    assert guest.post(f"/api/workspace-apps/{ws}/household/actions/plan", {"input": {"title": "x"}},
                      content_type=J).status_code == 403
    assert guest.get(f"/api/workspace-apps/{ws}/household/draft").status_code == 404
    assert guest.get(f"/api/workspace-apps/{ws}/household/guide").status_code == 404
    for url in (f"/api/workspace-apps/{ws}/secretapp", f"/api/workspace-apps/{ws}/", f"/api/workspaces/{ws}/"):
        assert guest.get(url).status_code == 404, url
    assert guest.get(f"/api/workspace-apps/{ws}/secretapp/query", {"collection": "secret"}).status_code == 404
    assert guest.post(f"/api/workspace-apps/{ws}/secretapp/actions/add", {"input": {"title": "x"}},
                      content_type=J).status_code == 404
    # The pinned tenant prefix is a member's door, and stays shut.
    assert guest.get(f"/api/w/{ws}/agents/").status_code == 404
    # Switched off, the app is gone for the guest too.
    world["household"].enabled = False
    world["household"].save(update_fields=["enabled"])
    assert guest.get(f"/api/workspace-apps/{ws}/household").status_code == 404


def test_the_shell_and_the_members_list_name_the_guest_for_what_they_are(world):
    guest_of = _client(world["guest"]).get("/api/workspaces/guest-of").json()
    assert guest_of == [{"slug": "guardws", "display_name": "Guard", "scope": {"apps": {"household": "assistant"}}}]
    assert _client(world["guest"]).get("/api/workspaces/").json() == []
    members = _client(world["owner"]).get("/api/workspaces/guardws/members/").json()
    row = next(m for m in members if m["email"] == "addy@jacksonhome.org")
    assert (row["role"], row["label"]) == ("app_member", "App member: Household (assistant)")
    # Stored as "guest": the rename is what people and agents see, never the permission it carries.
    assert WorkspaceMembership.objects.get(user=world["guest"]).role == WorkspaceMembership.GUEST  # authz-exempt: the test's own check
    # A full member is never listed as a guest of the same workspace.
    assert _client(world["owner"]).get("/api/workspaces/guest-of").json() == []


# ---- inviting and removing ----------------------------------------------------------------


def test_a_guest_invite_needs_a_scope_the_app_declares_and_an_inviter_who_runs_the_app(world):
    owner, admin = _client(world["owner"]), _client(world["admin"])
    url = "/api/workspaces/guardws/invites/"

    def invite(c, scope, role="app_member", email="g2@jacksonhome.org"):
        return c.post(url, {"email": email, "role": role, "scope": scope}, content_type=J)

    assert invite(owner, None).status_code == 422
    assert invite(owner, {"apps": {}}).status_code == 422
    assert invite(owner, {"apps": {"nope": "assistant"}}).status_code == 422
    assert invite(owner, {"apps": {"household": "keeper"}}).status_code == 422      # a role of another app
    for role in ("maintainer", "member", "public"):
        assert invite(owner, {"apps": {"household": role}}).status_code == 422
    assert invite(owner, {"projects": {"x": "y"}}).status_code == 422
    assert invite(owner, {"apps": {"household": "assistant"}}, role="viewer").status_code == 422
    # Managing members is not enough: the inviter must be able to run the app (an admin can).
    editor = _client(world["editor"])
    assert invite(editor, {"apps": {"household": "assistant"}}).status_code == 403
    r = invite(admin, {"apps": {"household": "assistant"}})
    assert r.status_code == 201 and r.json()["role"] == "app_member"
    # The email says what they are invited to: the app and its role, never "as guest".
    sent = next(m for m in reversed(mail.outbox) if m.to == ["g2@jacksonhome.org"])
    assert "invited you to use Household (assistant) on Canopy, in the Guard workspace." in sent.body
    assert "nothing else of the workspace" in sent.body and "guest" not in sent.body
    assert sent.subject.endswith("invited you to use Household (assistant) on Canopy")
    # The page the link opens says the same before sign-in, and names the app to land in.
    token = WorkspaceInvite.objects.get(email="g2@jacksonhome.org").token
    preview = _client(world["guest"]).get(f"/api/workspaces/invites/{token}/preview").json()
    assert preview["role"] == "app_member"
    assert preview["apps"] == [{"key": "household", "label": "Household (assistant)"}]
    # `guest` stays an input alias of `app_member`, and makes the same stored row.
    r = invite(admin, {"apps": {"household": "assistant"}}, role="guest", email="g3@jacksonhome.org")
    assert r.status_code == 201 and r.json()["role"] == "app_member"
    assert WorkspaceInvite.objects.get(email="g3@jacksonhome.org").role == WorkspaceMembership.GUEST


def test_a_guest_is_removed_or_promoted_like_any_member(world):
    owner, guest = _client(world["owner"]), world["guest"]
    pk = guest.pk
    # A role change never makes a guest; promoting one drops the scope.
    for role in ("guest", "app_member"):
        assert owner.patch(f"/api/workspaces/guardws/members/{world['editor'].pk}/", {"role": role},
                           content_type=J).status_code == 422
    r = owner.patch(f"/api/workspaces/guardws/members/{pk}/", {"role": "viewer"}, content_type=J)
    assert r.status_code == 200, r.content
    row = WorkspaceMembership.objects.get(user=guest, workspace=world["ws"])  # authz-exempt: the test's own check
    assert (row.role, row.scope) == ("viewer", {})
    assert wsvc.is_member(guest, "guardws")
    assert owner.delete(f"/api/workspaces/guardws/members/{pk}/").status_code == 204
    assert not WorkspaceMembership.objects.filter(user=guest).exists()


def test_removing_a_guest_shuts_their_app(world):
    owner, guest = _client(world["owner"]), _client(world["guest"])
    assert guest.get("/api/workspace-apps/guardws/household").status_code == 200
    assert owner.delete(f"/api/workspaces/guardws/members/{world['guest'].pk}/").status_code == 204
    assert guest.get("/api/workspace-apps/guardws/household").status_code == 404


# ---- one app at a time ----------------------------------------------------------------------


def _apps_url(world, key="household", user=None):
    return f"/api/workspaces/guardws/members/{(user or world['guest']).pk}/apps/{key}"


def _scope(world):
    return WorkspaceMembership.objects.get(user=world["guest"], workspace=world["ws"]).scope  # authz-exempt: the test's own check


def test_an_app_member_is_put_in_another_app_or_given_another_app_role_one_app_at_a_time(world):
    owner = _client(world["owner"])
    r = owner.put(_apps_url(world, "secretapp"), {"app_role": "keeper"}, content_type=J)
    assert r.status_code == 200, r.content
    assert r.json()["scope"] == {"apps": {"household": "assistant", "secretapp": "keeper"}}
    assert r.json()["label"] == "App member: Household (assistant), Secret (keeper)"
    # The new app opens at once: read live from the scope.
    assert app_access.guest_roles_for(world["guest"], world["secretapp"]) == {"keeper"}
    # A role the app does not declare, or one nobody is given by name, is refused; nothing changes.
    for bad in ("assistant", "maintainer", "member", "public"):
        assert owner.put(_apps_url(world, "secretapp"), {"app_role": bad}, content_type=J).status_code == 422
    assert owner.put(_apps_url(world, "nope"), {"app_role": "keeper"}, content_type=J).status_code == 422
    assert _scope(world) == {"apps": {"household": "assistant", "secretapp": "keeper"}}


def test_an_app_member_holds_several_roles_in_one_app_each_given_as_one_is_and_gone_at_once(world):
    owner, guest, inst = _client(world["owner"]), _client(world["guest"]), world["household"]
    act = lambda name: guest.post(f"/api/workspace-apps/guardws/household/actions/{name}",  # noqa: E731
                                  {"input": {"title": "x"}}, content_type=J).status_code
    assert (act("add"), act("plan")) == (200, 403)
    r = owner.put(_apps_url(world), {"app_roles": ["parent", "assistant"]}, content_type=J)
    assert r.status_code == 200 and r.json()["scope"] == {"apps": {"household": ["assistant", "parent"]}}, r.content
    assert r.json()["label"] == "App member: Household (assistant, parent)"
    assert app_access.roles_for(world["guest"], inst) == {"public", "assistant", "parent"}
    assert (act("add"), act("plan")) == (200, 200)
    # Still outside the workspace, and still nothing in the other app.
    assert not wsvc.is_member(world["guest"], "guardws") and guest.get("/api/workspace-apps/guardws/secretapp").status_code == 404

    # Every role is asked of the same rule: one refused refuses the lot, and an editor may give neither.
    for bad in (["assistant", "maintainer"], ["parent", "keeper"], ["assistant", "public"], ["member"], [], ["assistant", ""]):
        assert owner.put(_apps_url(world), {"app_roles": bad}, content_type=J).status_code == 422, bad
    assert owner.put(_apps_url(world), {"app_roles": ["parent"], "app_role": "assistant"}, content_type=J).status_code == 422
    assert _client(world["editor"]).put(_apps_url(world), {"app_roles": ["assistant", "parent"]}, content_type=J).status_code == 403
    assert _scope(world) == {"apps": {"household": ["assistant", "parent"]}}

    # A role the app stops declaring opens nothing; the other goes on.
    only_parent = {**inst.manifest, "roles": {"parent": inst.manifest["roles"]["parent"]}}
    assert app_access.guest_roles_for(world["guest"], inst, only_parent) == {"parent"}

    # One taken away is gone at the next request; one role is stored as it always was.
    assert owner.put(_apps_url(world), {"app_roles": ["parent"]}, content_type=J).json()["scope"] == {"apps": {"household": "parent"}}
    assert (act("add"), act("plan")) == (403, 200)


def test_an_invite_may_name_several_roles_and_sets_exactly_those(world):
    owner = _client(world["owner"])
    invite = lambda roles: owner.post("/api/workspaces/guardws/invites/", {  # noqa: E731
        "email": "addy@jacksonhome.org", "role": "app_member", "scope": {"apps": {"household": roles}}}, content_type=J)
    assert invite(["assistant", "maintainer"]).status_code == 422
    r = invite(["parent", "assistant"])
    assert r.status_code == 201 and r.json()["scope"] == {"apps": {"household": ["assistant", "parent"]}}, r.content
    token = WorkspaceInvite.objects.get(email="addy@jacksonhome.org", accepted_at__isnull=True).token
    assert _client(world["guest"]).post(f"/api/workspaces/invites/{token}/accept").status_code == 200
    assert _scope(world) == {"apps": {"household": ["assistant", "parent"]}}


def test_putting_an_app_member_in_an_app_needs_the_right_to_run_it_and_never_touches_a_full_member(world):
    # An editor manages nothing here; an admin can; a full member has no scope to change.
    assert _client(world["editor"]).put(_apps_url(world), {"app_role": "assistant"},
                                        content_type=J).status_code == 403
    assert _client(world["admin"]).put(_apps_url(world), {"app_role": "assistant"},
                                       content_type=J).status_code == 200
    r = _client(world["owner"]).put(_apps_url(world, user=world["editor"]), {"app_role": "assistant"},
                                    content_type=J)
    assert r.status_code == 422
    assert WorkspaceMembership.objects.get(user=world["editor"], workspace=world["ws"]).scope == {}  # authz-exempt: the test's own check
    assert _client(world["owner"]).delete(_apps_url(world, user=world["editor"])).status_code == 422
    assert wsvc.is_member(world["editor"], "guardws")


def test_taking_an_app_member_out_of_one_app_keeps_the_others_and_out_of_the_last_removes_them(world):
    owner, guest = _client(world["owner"]), _client(world["guest"])
    assert owner.put(_apps_url(world, "secretapp"), {"app_role": "keeper"}, content_type=J).status_code == 200
    r = owner.delete(_apps_url(world, "household"))
    assert r.status_code == 200 and r.json()["scope"] == {"apps": {"secretapp": "keeper"}}
    assert guest.get("/api/workspace-apps/guardws/household").status_code == 404
    assert guest.get("/api/workspace-apps/guardws/secretapp").status_code == 200
    # Out of the last one: no longer in the workspace at all, swept like any removal.
    assert owner.delete(_apps_url(world, "secretapp")).status_code == 204
    assert not WorkspaceMembership.objects.filter(user=world["guest"]).exists()
    assert guest.get("/api/workspace-apps/guardws/secretapp").status_code == 404
    assert owner.delete(_apps_url(world, "secretapp")).status_code == 404


def test_uninstalling_an_app_takes_it_from_its_app_members_and_invites_so_a_reinstall_opens_to_nobody(world):
    owner = _client(world["owner"])
    # One app member in two apps, one in only the app going away, and two outstanding invites.
    assert owner.put(_apps_url(world, "secretapp"), {"app_role": "keeper"}, content_type=J).status_code == 200
    only = User.objects.create_user("only", "only@jacksonhome.org", "pw")
    WorkspaceMembership.objects.create(user=only, workspace=world["ws"], role=WorkspaceMembership.GUEST,
                                       scope={"apps": {"household": "assistant"}})
    for email, scope in (("inv1@jacksonhome.org", {"household": "assistant"}),
                         ("inv2@jacksonhome.org", {"household": "assistant", "secretapp": "keeper"})):
        assert owner.post("/api/workspaces/guardws/invites/", {"email": email, "role": "app_member",
                          "scope": {"apps": scope}}, content_type=J).status_code == 201

    assert owner.patch("/api/workspace-apps/guardws/household", {"enabled": False}, content_type=J).status_code == 200
    assert owner.delete("/api/workspace-apps/guardws/household").status_code == 204

    assert _scope(world) == {"apps": {"secretapp": "keeper"}}
    assert not WorkspaceMembership.objects.filter(user=only).exists()
    assert WorkspaceInvite.objects.get(email="inv1@jacksonhome.org").revoked_at is not None
    inv2 = WorkspaceInvite.objects.get(email="inv2@jacksonhome.org")
    assert inv2.revoked_at is None and inv2.scope == {"apps": {"secretapp": "keeper"}}

    # The same key installed again opens to none of them.
    r = owner.post("/api/workspace-apps/guardws/", {"template": "guardws/household"}, content_type=J)
    assert r.status_code == 201, r.content
    assert _client(world["guest"]).get("/api/workspace-apps/guardws/household").status_code == 404
    assert _client(only).get("/api/workspace-apps/guardws/household").status_code == 404


def test_a_full_member_is_not_invited_as_an_app_member(world):
    r = _client(world["owner"]).post("/api/workspaces/guardws/invites/",
                                     {"email": "EDITOR@dimagi.com", "role": "app_member",
                                      "scope": {"apps": {"household": "assistant"}}}, content_type=J)
    assert r.status_code == 409 and "already a member" in r.json()["detail"]
    assert not WorkspaceInvite.objects.filter(email__iexact="editor@dimagi.com").exists()
