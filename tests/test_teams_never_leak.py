"""A team shows nothing of itself to anyone it does not name: not to the owner, admin or superuser of
the workspace it is in, nor to canopy's own operators.

The personal-project guard's world (a sentinel in every text field) is made a TEAM inside an
organisation, with a chat, mail, an alert and a failed turn added, and every GET in the OpenAPI schema
is walked as each person above it. Beside the walk: the decisions that are not routes, the writes that
would tie the team to something outside, and the controls (its own member reads it all).
docs/architecture/teams.md.
"""
from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents import grants, member_access, turn_context
from apps.agents import services as agent_services
from apps.agents.models import Agent, AgentGrant, AgentProject, ProjectShare
from apps.attention.models import Alert
from apps.canopy_sessions.models import Message, RunnerBinding, Session
from apps.connections import sharing
from apps.connections.models import Connection, ConnectionGrant, ConnectionTeamShare
from apps.contacts.models import Contact
from apps.harness.models import FailureInvestigation, Runner, RunnerAdmin, Turn
from apps.mail.models import MailDomain, MailDomainShare, MailInboundLog, MailMessage, MailRoute, MailThread
from apps.workspace_apps.models import AppInstallation, AppRoleGrant
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.connections import sf_app
from tests.fixtures.personal_project_world import (
    MARK,
    S,
    _body,
    _client,
    _get_routes,
    _make_world,
    _query_variants,
    get_urls,
    path_values,
)
from tests.fixtures.repair_agent import looks_into_failures

pytestmark = [pytest.mark.guard, pytest.mark.slow_guard, pytest.mark.django_db]

J = "application/json"
R = WorkspaceMembership
OUTSIDERS = ["owner", "admin", "superuser", "editor", "operator"]


@built_once
def world() -> dict:
    w = _make_world()
    team = w["ws"]
    people = {name: User.objects.create_user(f"org{name}", f"org{name}@dimagi.com", "pw",
                                             is_superuser=name == "operator") for name in OUTSIDERS}
    org = Workspace.objects.create(slug="guardorg", display_name="Org", created_by=people["owner"])
    for name, role in (("owner", R.OWNER), ("admin", R.ADMIN), ("superuser", R.SUPERUSER), ("editor", R.EDITOR),
                       ("operator", R.EDITOR)):
        R.objects.create(user=people[name], workspace=org, role=role)
    captain = User.objects.create_user("captain", "captain@dimagi.com", "pw")
    R.objects.create(user=captain, workspace=team, role=R.OWNER)
    R.objects.create(user=captain, workspace=org, role=R.VIEWER)
    # A team holds no workspace; the world's one moves up, keeping the share that points at it.
    Workspace.objects.filter(slug="guardws-sub").update(parent=org)
    Workspace.objects.filter(pk=team.pk).update(parent=org, kind=Workspace.TEAM, display_name=S("team.name"))
    team.refresh_from_db()
    ProjectShare.objects.all().delete()
    member_access.open_to_team(team, captain)

    agent, now = w["lead_agent"], timezone.now()
    # The team's work runs on a box of one of its own people; the organisation's owner and admin administer that box.
    box = Runner.objects.create(name="org-box", owner=captain, workspace=org, host="orgbox")
    for name in ("owner", "admin"):
        RunnerAdmin.objects.create(runner=box, user=people[name], granted_by=captain)
    chat = Session.objects.create(workspace=team, agent=agent, created_by=w["lead"], title=S("chat.title"))
    found = Session.objects.create(workspace=team, agent=agent, title=S("found.title"), origin=Session.ORIGIN_RUNNER)
    RunnerBinding.objects.create(session=found, runner=box, host="orgbox", session_key=S("found.key"))
    for s in (chat, found):
        Message.objects.create(session=s, role="user", content=[{"type": "text", "text": S("message.text")}], turn_index=0)
    failed = Turn.objects.create(agent=agent, origin=Turn.ORIGIN_API, prompt=S("failed.prompt"), idempotency_key="guard-failed",
                                 status=Turn.FAILED, result_note=S("failed.note"), claimed_by=box, finished_at=now)
    inv = FailureInvestigation.objects.create(workspace=team, fingerprint="f" * 64, sample_note=S("inv.note"), first_seen=now,
                                              last_seen=now, turn_ids=[str(failed.pk)], agents=[agent.slug], runners=["org-box"])
    Alert.objects.create(kind="turn_failure", subject_key=f"investigation:{inv.pk}", workspace=team, severity=Alert.BLOCKING,
                         title=S("alert.title"), body=S("alert.body"), first_seen_at=now, last_seen_at=now,
                         scopes=[f"workspace:{team.slug}", f"agent:{agent.slug}"])
    domain = MailDomain.objects.create(workspace=org, name="guard.test", status="verified", agent_addresses=True)
    MailDomainShare.objects.create(domain=domain, workspace=org)
    route = MailRoute.objects.create(domain=domain, workspace=team, local_part=f"{MARK}-box", kind="agent", agent=agent)
    # The team's own address, and the ledger row of mail it took (apps/mail/team_mail.py).
    MailRoute.objects.create(domain=domain, workspace=team, local_part=f"{MARK}-board", kind="team")
    MailInboundLog.objects.create(domain=domain, workspace=team, recipient=f"{MARK}-board@guard.test",
                                  message_id="<guard-board@x>", original_from="lead@dimagi.com",
                                  subject=S("mail.subject"), outcome="team:agent=1")
    thread = MailThread.objects.create(workspace=team, route=route, subject=S("mail.subject"), agent_slug=agent.slug,
                                       address=f"{MARK}-box@guard.test", message_count=1, last_message_at=now)
    MailMessage.objects.create(thread=thread, workspace=team, direction="in", mailbox=f"{MARK}-box@guard.test",
                               message_id="<guard@x>", from_addr="lead@dimagi.com", subject=S("mail.subject"),
                               text=S("mail.text"))
    contact = Contact.objects.create(workspace=team, email=f"{MARK}@else.test", display_name=S("contact.name"))
    # A project of the organisation shared with the team: read by everyone above, it says nothing of the team.
    orgproj = AgentProject.objects.create(workspace=org, handle="orgproj", name="Org project", owner_user=people["owner"])
    ProjectShare.objects.create(project=orgproj, workspace=team, added_by=captain)
    # An app of the organisation with one of its roles given to the team: its grants list says nothing of the team.
    r = _client(people["owner"]).post("/api/workspace-apps/guardorg/", {"template": "hiring"}, content_type=J)
    assert r.status_code == 201, r.content
    AppRoleGrant.objects.create(installation=AppInstallation.objects.get(workspace=org, key="hiring"), team=team,
                                role="interviewer", granted_by=captain)
    return {**w, "team": team, "org": org, "captain": captain, "people": people, "chat": chat, "found": found, "box": box,
            "inv": inv, "domain": domain, "route": route, "thread": thread, "contact": contact, "orgproj": orgproj}


def _values(w: dict) -> dict:
    v = path_values(w)
    return {**v, "slug": [*v["slug"], "guardws", "guardorg"], "handle": [*v["handle"], "orgproj"],
            "key": [*v["key"], "hiring"], "workspace": ["guardws", "guardorg"], "ws": ["guardws", "guardorg"],
            "session_id": [str(w["chat"].pk), str(w["found"].pk)], "runner_id": [str(w["box"].pk)],
            "domain_id": [str(w["domain"].pk)], "thread_id": [str(w["thread"].uuid)], "uuid": [str(w["thread"].uuid)], "contact_id": [str(w["contact"].pk)],
            "investigation_id": [str(w["inv"].pk)], "user_id": [str(w["editor"].pk)]}


def _queries(w: dict) -> dict:
    q = _query_variants(w)
    return {**q, "workspace": ["guardws", "guardorg"], "ws": ["guardws", "guardorg"], "tree": ["true"],
            "session_id": [str(w["chat"].pk)], "include_descendants": ["true"]}


#: Beyond the sentinels: the team's slug, its agents, and people who are in the organisation only through it.
FORBIDDEN = ["lead@dimagi.com", "wsadmin@dimagi.com", "Guard Lead", "Guard Outsider", "guard-lead", "guard-outsider"]


def _walk(w: dict, user) -> tuple[list[str], list[str], int]:
    client, leaks, broken, total = _client(user), [], [], 0
    values, queries = _values(w), _queries(w)
    for path, op in _get_routes():
        for url, query, echoed in get_urls(path, op, values, queries):
            resp = client.get(url, query)
            total += 1
            if resp.status_code >= 500 and resp.status_code != 503:
                broken.append(url)
            text = _body(resp)
            # What was asked for comes back in a refusal; it tells the asker nothing.
            for value in sorted({*echoed, *query.values()}, key=len, reverse=True):
                if value:
                    text = text.replace(value, "")
            bad = re.findall(MARK + r"[\w.-]*|guardws(?!-sub)", text, re.I) + [f for f in FORBIDDEN if f in text]
            if bad:
                leaks.append(f"{url} {query} [{resp.status_code}]: {sorted(set(bad))[:4]}")
    return leaks, broken, total


@pytest.mark.parametrize("who", OUTSIDERS)
def test_every_get_as_someone_above_the_team_shows_nothing_of_it(world, who):
    leaks, broken, total = _walk(world, world["people"][who])
    assert not leaks, f"the organisation's {who} read a team through:\n" + "\n".join(leaks)
    assert not broken, f"a route that errors cannot be shown not to leak: {sorted(set(broken))}"
    assert total > 500, f"only {total} requests: the walk is not walking"


def test_the_teams_own_member_reads_it(world):
    """The control: what the walk kept out is there for someone in the team, through the team and the organisation."""
    c = _client(world["captain"])
    assert "Guard Lead" in _body(c.get("/api/agents/", {"workspace": "guardws"}))
    assert "Guard Lead" in _body(c.get("/api/w/guardorg/agents/"))
    assert "lead@dimagi.com" in _body(c.get("/api/workspaces/guardws/members/"))
    assert S("mail.subject") in _body(c.get("/api/mail/threads/guardws"))
    assert f"{MARK}-board@guard.test" in _body(c.get("/api/mail/domains/guardws"))
    reached = {line.split(" ")[0] for line in _walk(world, world["captain"])[0]}
    assert len(reached) > 60, f"only {len(reached)} routes show a member anything: the walk above proves little"
    assert [t["slug"] for t in c.get("/api/workspaces/guardorg/teams").json()] == ["guardws"]
    assert [w["kind"] for w in c.get("/api/workspaces/").json() if w["slug"] == "guardws"] == ["team"]
    assert [s["workspace"] for s in c.get("/api/workspace-projects/guardorg/orgproj/shares/").json()] == ["guardws"]


@pytest.mark.parametrize("who", OUTSIDERS)
def test_every_membership_reader_puts_the_organisation_outside_the_team(world, who):
    user, team = world["people"][who], world["team"]
    assert wsvc.member_role(user, team) is None and wsvc.membership(user, team) is None
    assert team.slug not in wsvc.member_roles(user) and team.slug not in wsvc.member_roles_of([user])[user.pk]
    assert team.slug not in wsvc.user_workspace_slugs(user) and team.slug not in wsvc.inherited_roles(user)
    assert team.slug not in wsvc.pinned_read_scope(user, "guardorg")
    assert user.pk not in wsvc.member_user_ids(team) and user.pk not in wsvc.owner_user_ids(team)
    assert not any(perms.can(user, team, p) for p in perms.MINIMUM_ROLE)
    assert not world["lead_agent"].is_admin(user)


@pytest.mark.parametrize("who", OUTSIDERS)
def test_no_access_line_opens_a_teams_agent_to_someone_outside(world, who):
    """Not the organisation's defaults, and not even a line on the agent itself."""
    agent, org, user = world["lead_agent"], world["org"], world["people"][who]
    AgentGrant.objects.create(workspace=org, kind=AgentGrant.WORKSPACE, subject_workspace=org, include_below=True, role="read_write")
    assert all(ln.workspace_id != org.slug for ln in grants.lines_for(agent) + grants.lines_for_many([agent])[agent.pk])
    for kind, extra in ((AgentGrant.PERSON, {"user": user}), (AgentGrant.WORKSPACE, {"subject_workspace": org}),
                        (AgentGrant.DOMAIN, {"domain": "dimagi.com"}), (AgentGrant.CONTACT, {"domain": "dimagi.com"})):
        AgentGrant.objects.create(agent=agent, kind=kind, role="read_only", **extra)
    asker = grants.Identity(user=user, email=user.email, verified=True, contact=True)
    assert grants.resolve(agent, asker).role is None
    assert turn_context.for_asker(agent, user, verified=True).refused
    # The control: the team's own people, by the team's own default line.
    assert grants.resolve(agent, grants.Identity(user=world["captain"], email="captain@dimagi.com", verified=True)).role
    with pytest.raises(grants.LineError):
        member_access.turn_on(agent, world["captain"])


def test_writes_from_outside_answer_as_if_the_team_were_not_there(world):
    agent = world["lead_agent"].slug
    for who in OUTSIDERS:
        c = _client(world["people"][who])
        for method, url, body in (
            ("post", "/api/workspaces/guardws/members/", {"user_id": world["people"][who].pk, "role": "owner"}),
            ("post", "/api/workspaces/guardws/invites/", {"email": "x@dimagi.com", "role": "viewer"}),
            ("post", "/api/workspaces/guardws/access-requests", {}),
            ("put", "/api/workspaces/guardws/parent", {"parent": None}),
            ("delete", "/api/workspaces/guardws/", None),
            ("post", "/api/workspaces/guardws/hold", {}),
            ("post", f"/api/agents/{agent}/move", {"workspace": "guardorg"}),
            ("post", f"/api/agents/{agent}/access-list", {"kind": "person", "email": "x@dimagi.com", "role": "read_write"}),
            ("delete", f"/api/agents/{agent}/", None),
            ("post", f"/api/canopy-sessions/{world['chat'].pk}/participants", {"email": world["people"][who].email, "role": "viewer"}),
        ):
            r = getattr(c, method)(url, body, content_type=J) if body is not None else getattr(c, method)(url)
            assert r.status_code in (403, 404), f"{who} {method} {url}: {r.status_code} {r.content[:200]}"
            assert r.status_code == 404 or "guardws" not in _body(r), f"{who} {url}"
    assert R.objects.filter(workspace=world["team"]).count() == 5


def test_taking_a_team_or_its_agent_off_a_connection_answers_outsiders_as_if_it_were_not_there(world):
    """The organisation's agent lends its connection into the team (a team share, and a grant through it). Its
    admins outside the team can see the connection, but taking the team or its agent off answers as for a
    team it was never shared with, and changes nothing (apps/connections/sharing.py::remove_team)."""
    team, org, owner = world["team"], world["org"], world["people"]["owner"]
    app = sf_app(org)
    app.shared_with_children = True
    app.save()
    bot = Agent.objects.create(slug="guard-orgbot", name="Org bot", workspace=org, owner=owner)
    conn = Connection.objects.create(agent=bot, app=app, provider=app.provider, account_id="00D/005",
                                     account_label="bot@dimagi.com", state=Connection.ACTIVE,
                                     statement={"agents": sorted([str(bot.pk), str(world["lead_agent"].pk)])})
    ConnectionTeamShare.objects.create(connection=conn, team=team, added_by=world["captain"])
    ConnectionGrant.objects.create(connection=conn, agent=world["lead_agent"], via_team=team)
    assert sharing.visible(conn, owner)  # the bot's admin reaches the removal itself, not only a 404 for an unseen row
    for who in OUTSIDERS:
        c = _client(world["people"][who])
        for url in (f"/api/connections/{conn.pk}/teams/{team.slug}", f"/api/connections/{conn.pk}/teams/nowhere",
                    f"/api/connections/{conn.pk}/grants/{world['lead_agent'].slug}"):
            r = c.delete(url)
            assert r.status_code == 404, f"{who} {url}: {r.status_code} {r.content[:200]}"
            assert "guardws" not in _body(r).replace(url, ""), f"{who} {url}"
    assert ConnectionTeamShare.objects.filter(connection=conn).exists()
    assert ConnectionGrant.objects.filter(connection=conn, agent=world["lead_agent"]).exists()


def test_nothing_ties_a_team_to_the_workspaces_around_it(world):
    team, org, captain = world["team"], world["org"], world["captain"]
    twin = world["twin"]
    with pytest.raises(agent_services.ProjectScopeError):
        agent_services.share_project(twin, org.slug, by=captain)
    outside = AgentProject.objects.create(workspace=org, handle="openproj", name="Open", owner_user=world["people"]["owner"])
    with pytest.raises(agent_services.ProjectScopeError) as e:
        agent_services.share_project(outside, team.slug, by=world["people"]["owner"])
    assert e.value.args[0] == "no workspace 'guardws'"
    eva = Agent.objects.create(slug="guard-eva", name="Eva", workspace=org, owner=world["people"]["owner"])
    assert not agent_services.may_join_workspace_project(eva, twin)
    assert not agent_services.may_hold_workspace_project(eva, team.slug)
    assert not agent_services.may_join_workspace_project(world["lead_agent"], outside)
    assert not wsvc.same_space(team.slug, org.slug) and wsvc.same_space(team.slug, team.slug)


def test_only_a_machine_of_someone_in_the_team_runs_its_work(world):
    """A box serves the organisation and the teams below it, cut to what its owner may work on."""
    from apps.harness import routing

    theirs = Runner.objects.create(name="owners-box", owner=world["people"]["owner"], workspace=world["org"], host="ob")
    assert "guardorg" in routing.runner_tenant_slugs(theirs) and "guardws" not in routing.runner_tenant_slugs(theirs)
    assert "guardws" in routing.runner_tenant_slugs(
        Runner.objects.create(name="leads-box", owner=world["captain"], workspace=world["team"], host="lb"))


def test_a_hold_on_the_organisation_still_stops_the_team(world):
    assert wsvc.held_by("guardws") is None
    Workspace.objects.filter(slug="guardorg").update(held=True)
    assert wsvc.held_by("guardws").slug == "guardorg" and "guardws" in wsvc.held_slugs()


def test_a_failed_turn_in_a_team_is_not_handed_to_the_organisations_debugger(world, settings):
    from apps.harness import auto_debug

    looks_into_failures(Agent.objects.create(slug="guard-ada", name="Ada", workspace=world["org"], owner=world["people"]["owner"]))
    settings.CANOPY_AUTO_DEBUG = True
    before = Turn.objects.count()
    auto_debug.on_turn_failed(Turn.objects.get(status=Turn.FAILED))
    assert Turn.objects.count() == before


def test_a_failed_turn_is_told_to_the_teams_owner_and_nobody_above(world, mailoutbox):
    from apps.attention import alerts

    Alert.objects.all().delete()
    alerts.tick()
    alert = Alert.objects.get(kind="team_turn_failed")
    assert alert.workspace_id == world["team"].slug
    assert MARK not in alert.body  # never the failure's note
    told = {a for m in mailoutbox for a in [*m.to, *m.cc, *m.bcc]}
    assert told == {world["captain"].email, "wsadmin@dimagi.com"}  # the team's owner and its own admin
    assert [a.id for a in alerts.visible_actions(alert, world["captain"])] == ["turns", "dismiss"]
    assert not any(alerts.visible_actions(alert, u) for u in world["people"].values())


def test_a_turn_a_person_stopped_alerts_nobody(world):
    from apps.harness.alerts import team_turn

    assert team_turn.reconcile(timezone.now())
    Turn.objects.filter(status=Turn.FAILED).update(result_note="cancelled by human")
    assert team_turn.reconcile(timezone.now()) == []


def test_a_blocking_alert_in_a_team_is_told_only_to_the_team(world, mailoutbox):
    from apps.attention import alerts

    Alert.objects.filter(workspace=world["team"]).update(notified_at=None)
    alerts.notify_new_blocking(timezone.now())
    told = {a for m in mailoutbox for a in [*m.to, *m.cc, *m.bcc]}
    assert not told & {u.email for u in world["people"].values()}
