"""What is WRITTEN DOWN because of a team, and what a refusal or a count says, tells nobody outside it that
it is there: the settings, event and call logs, the mail ledger, a machine's sessions, a hold's count, a
role's usage, an approval's answer. `test_teams_never_leak.py` walks what is read. docs/architecture/teams.md.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents import roleadmin
from apps.agents.models import Agent, AgentGrant, AgentRole
from apps.brain import consent
from apps.brain.models import INDIVIDUAL, PROJECT
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.events import services as events
from apps.events.models import Event, SettingChange
from apps.harness.models import Runner, RunnerAdmin, RunnerAssignment, Turn
from apps.mail import inbound
from apps.mail.models import MailDomain, MailDomainShare, MailInboundLog, MailRoute
from apps.mcp import audit as mcp_audit
from apps.mcp.models import MCPAuditLog
from apps.workspaces import services as wsvc
from apps.workspaces import teams
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.personal_project_world import _client

pytestmark = pytest.mark.django_db
J = "application/json"
R = WorkspaceMembership
NAME = "Secret layoffs"
LOGS = ["/api/events/setting-changes", "/api/w/org/events/setting-changes", "/api/events/", "/api/w/org/events/",
        "/api/events/mcp-calls", "/api/w/org/events/mcp-calls"]


@built_once
def w():
    """boss and other own `org`; boss makes a team in it with one agent; ed is an editor of `org`."""
    boss, other, ed = (User.objects.create_user(n, f"{n}@dimagi.com", "pw") for n in ("boss", "other", "ed"))
    org = Workspace.objects.create(slug="org", display_name="Org", created_by=boss)
    for user, role in ((boss, R.OWNER), (other, R.OWNER), (ed, R.EDITOR)):
        R.objects.create(user=user, workspace=org, role=role)
    made = _client(boss).post("/api/workspaces/org/teams", {"name": NAME}, content_type=J)
    assert made.status_code == 201, made.content
    team = Workspace.objects.get(slug=made.json()["slug"])
    agent = Agent.objects.create(slug="secret-adviser", name="Adviser", workspace=team, owner=boss)
    return {"boss": boss, "other": other, "ed": ed, "org": org, "team": team, "agent": agent}


def _logs(user) -> str:
    out = []
    for url in LOGS:
        r = _client(user).get(url)
        assert r.status_code == 200, (url, r.content)
        out.append(r.content.decode())
    return "\n".join(out)


def _unsaid(w, text: str, *more: str) -> None:
    for word in (w["team"].slug, NAME, *more):
        assert word not in text, f"{word!r} in {text[max(0, text.index(word) - 300):][:600]}"


def test_making_a_team_is_filed_in_the_team(w):
    _unsaid(w, _logs(w["other"]), "create_team", "/teams")
    row = SettingChange.objects.get(operation__icontains="create_team")
    assert row.workspace_id == w["team"].slug
    assert "create_team" in _logs(w["boss"])


def test_someone_leaving_the_organisation_leaves_its_teams_unmentioned(w):
    wsvc.ensure_member(w["team"], w["ed"])
    r = _client(w["other"]).delete(f"/api/workspaces/org/members/{w['ed'].pk}/")
    assert r.status_code == 204 and not R.objects.filter(workspace=w["team"], user=w["ed"]).exists()
    assert "remove_member" in _logs(w["other"])
    _unsaid(w, _logs(w["other"]))


@pytest.mark.parametrize("prefix", ["/api", "/api/w/org"])
def test_moving_an_agent_into_a_team_says_only_that_it_left(w, prefix):
    plain = Agent.objects.create(slug="plain", name="Plain", workspace=w["org"], owner=w["boss"])
    Session.objects.create(workspace=w["org"], agent=plain, title="t")
    r = _client(w["boss"]).post(f"{prefix}/agents/plain/move", {"workspace": w["team"].slug}, content_type=J)
    assert r.status_code == 200, r.content
    _unsaid(w, _logs(w["other"]))
    assert Event.objects.get(kind="agent.moved_out").summary.endswith("from here to 'elsewhere'")
    assert Event.objects.get(kind="agent.moved_in").workspace_id == w["team"].slug


def test_a_record_in_the_team_itself_keeps_its_name(w):
    events.record([{"source": "x", "summary": f"in {w['team'].slug}"}], workspace=w["team"])
    assert Event.objects.get(source="x").summary == f"in {w['team'].slug}"
    assert teams.conceal({"a": [w["team"].slug, 3, None]}, home="org") == {"a": ["elsewhere", 3, None]}


def test_a_tool_call_filed_in_the_workspace_does_not_name_the_team(w):
    for tool, args in (("create_team", f'{{"name": "{NAME}"}}'), ("move_agent", w["team"].slug)):
        mcp_audit._write_audit_sync(user_id=w["boss"].pk, tool=tool, args_summary=args, ok=True, error="",
                                    workspace="org")
    assert MCPAuditLog.objects.filter(workspace_slug="org").count() == 2
    _unsaid(w, _logs(w["other"]))


@pytest.fixture()
def box(w):
    box = Runner.objects.create(name="org-box", owner=w["boss"], workspace=w["org"], host="h", kind=Runner.CLOUD,
                                last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    for name in ("ed", "other"):
        RunnerAdmin.objects.create(runner=box, user=w[name], granted_by=w["boss"])
    s = Session.objects.create(workspace=w["team"], agent=w["agent"], title="s", origin=Session.ORIGIN_RUNNER)
    RunnerBinding.objects.create(session=s, runner=box, host="h", session_key="k")
    RunnerAssignment.objects.create(agent=w["agent"], runner=box, rank=0)
    return box, s


def test_whoever_keeps_the_machine_is_not_shown_the_teams_sessions(w, box):
    box, session = box
    base = f"/api/harness/runners/{box.pk}/sessions/"

    def count(user):
        rows = _client(user).get("/api/harness/runners/").json()
        rows = rows["items"] if isinstance(rows, dict) else rows
        return next(r["open_sessions"] for r in rows if r["id"] == str(box.pk))

    for name in ("ed", "other"):
        c = _client(w[name])
        assert c.get(base).json() == [] and count(w[name]) == 0
        assert c.post(f"{base}{session.pk}/close", {}, content_type=J).json()["reason"] == "not_open"
    assert [r["id"] for r in _client(w["boss"]).get(base).json()] == [str(session.pk)] and count(w["boss"]) == 1


def test_retiring_the_machine_tells_the_team_and_not_the_workspace(w, box):
    plain = Agent.objects.create(slug="plain", name="Plain", workspace=w["org"], owner=w["boss"])
    RunnerAssignment.objects.create(agent=plain, runner=box[0], rank=0)
    r = _client(w["boss"]).post(f"/api/harness/runners/{box[0].pk}/retire", {}, content_type=J)
    assert r.status_code == 200, r.content
    assert "plain" in _logs(w["other"])
    _unsaid(w, _logs(w["other"]), "secret-adviser")
    homes = dict(Event.objects.filter(kind="runner.route_dropped").values_list("payload__agent", "workspace_id"))
    assert homes == {"plain": "org", "secret-adviser": w["team"].slug}


def test_a_hold_counts_only_turns_the_holder_can_see_and_still_holds_the_rest(w):
    Turn.objects.create(agent=w["agent"], origin=Turn.ORIGIN_API, prompt="x", idempotency_key="k")
    assert _client(w["other"]).post("/api/harness/workspaces/org/hold", {}, content_type=J).json()["queued"] == 0
    assert _client(w["boss"]).get("/api/harness/workspaces/org/hold").json()["queued"] == 1
    assert wsvc.held_by(w["team"].slug).slug == "org"


def test_stopping_the_workspace_stops_the_team_and_does_not_count_it(w):
    turn = Turn.objects.create(agent=w["agent"], origin=Turn.ORIGIN_API, prompt="x", idempotency_key="k",
                               status=Turn.RUNNING)
    r = _client(w["other"]).post("/api/harness/workspaces/org/stop", {}, content_type=J)
    assert r.status_code == 200 and r.json() == {"stopped_sessions": 0, "stopped_turns": 0}
    assert turn.events.filter(kind="cancel_requested").exists()


def test_refusing_to_delete_the_workspace_does_not_say_team(w):
    r = _client(w["other"]).delete("/api/workspaces/org/")
    assert r.status_code == 409 and "private to other people" in r.json()["detail"]
    _unsaid(w, r.content.decode(), "team")


def test_a_roles_usage_and_refusals_leave_the_team_out(w):
    seed = AgentRole.objects.filter(key="read_only").first()
    role = AgentRole.objects.create(workspace=w["org"], key="cust", label="C", permissions=seed.permissions)
    AgentGrant.objects.create(agent=w["agent"], kind="domain", domain="rival.com", role="cust", role_def=role)
    assert roleadmin.usage(role) == {"lines": 0, "agents": 0, "defaults": 0}
    with pytest.raises(roleadmin.RoleError) as e:
        roleadmin.delete(role)
    _unsaid(w, str(e.value), "rival.com", "secret-adviser", "team")
    plain = Agent.objects.create(slug="plain", name="Plain", workspace=w["org"], owner=w["boss"])
    AgentGrant.objects.create(agent=plain, kind="domain", domain="open.com", role="cust", role_def=role)
    AgentGrant.objects.create(workspace=w["org"], kind="domain", domain="open.com", role="cust", role_def=role)
    assert roleadmin.usage(role) == {"lines": 2, "agents": 1, "defaults": 1}


def test_the_mail_ledger_leaves_out_a_teams_addresses(w):
    domain = MailDomain.objects.create(workspace=w["org"], name="org.test", status="verified")
    MailRoute.objects.create(domain=domain, workspace=w["team"], local_part="adviser", kind="agent", agent=w["agent"])
    for rcpt in ("adviser@org.test", "Adviser@org.test", "nobody@org.test"):
        inbound.record(rcpt, "agent", sender="boss@dimagi.com", subject=NAME if "dviser" in rcpt else "hello")
    assert MailInboundLog.objects.filter(workspace=w["team"]).count() == 2
    url = f"/api/mail/domains/org/{domain.pk}/inbound"
    assert [i["subject"] for i in _client(w["other"]).get(url).json()["items"]] == ["hello"]
    assert len(_client(w["boss"]).get(url).json()["items"]) == 3


def test_an_address_moved_into_a_team_takes_its_ledger_along(w):
    domain = MailDomain.objects.create(workspace=w["org"], name="org.test", status="verified")
    MailDomainShare.objects.create(domain=domain, workspace=w["org"])
    plain = Agent.objects.create(slug="plain", name="Plain", workspace=w["org"], owner=w["boss"])
    MailRoute.objects.create(domain=domain, workspace=w["org"], local_part="plain", kind="agent", agent=plain)
    inbound.record("plain@org.test", "agent", sender="boss@dimagi.com", subject="before")
    r = _client(w["boss"]).post("/api/agents/plain/move", {"workspace": w["team"].slug}, content_type=J)
    assert r.status_code == 200, r.content
    assert MailRoute.objects.get(local_part="plain").workspace_id == w["team"].slug
    assert _client(w["other"]).get(f"/api/mail/domains/org/{domain.pk}/inbound").json()["items"] == []


@pytest.mark.parametrize("who", ["other", "ed"])
def test_filing_an_approval_answers_alike_for_a_team_and_for_nothing(w, who):
    c = _client(w[who])

    def ask(kind, **params):
        r = c.post("/api/approvals/", {"kind": kind, "params": params, "reason": "r"}, content_type=J)
        text = r.content.decode()
        for v in params.values():
            text = text.replace(str(v), "?") if isinstance(v, str) else text
        return r.status_code, text

    for email in ("boss@dimagi.com", "ed@dimagi.com"):  # in the team, and not
        for kind in ("workspace.member.add", "workspace.member.set_role"):
            real = ask(kind, workspace=w["team"].slug, email=email, role="viewer")
            assert real == ask(kind, workspace="nothing-here", email=email, role="viewer") and real[0] == 404
    for kind, extra in (("agent.admin.add", {"email": "ed@dimagi.com"}), ("agent.run_turns", {"prompts": ["x"]})):
        real = ask(kind, agent="secret-adviser", **extra)
        assert real == ask(kind, agent="nobody-here", **extra) and real[0] == 404


def test_a_learning_refusal_does_not_name_the_team(w):
    wsvc.ensure_member(w["team"], w["ed"])
    consent.admin_opt_in(w["ed"], classes={PROJECT}, managed={"org", w["team"].slug}, by="boss")
    with pytest.raises(consent.OptInRefusedError) as e:
        consent.admin_opt_in(w["ed"], classes={INDIVIDUAL}, managed={"org"}, by="other")
    _unsaid(w, str(e.value))
