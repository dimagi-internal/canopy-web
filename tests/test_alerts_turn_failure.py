"""The `turn_failure` alert source: one alert per failure, from the moment it is
recorded until it is fixed.

Every status but `resolved` is an open alert. The debugger agent holds it
(silent) until it is handed to a person (`escalated`), who is the one told.
"""
from __future__ import annotations

import pytest
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness.alerts import turn_failure as src
from apps.harness.models import FailureInvestigation, Runner
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user
from tests.fixtures.repair_agent import looks_into_failures

pytestmark = pytest.mark.django_db

SOURCE = "apps.harness.alerts.turn_failure"
NOTE = "Couldn't confirm your message was delivered to the session. Details: see the runner log."


@pytest.fixture
def fleet(monkeypatch):
    jj, member = _user("jj"), _user("member")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=member, role=WorkspaceMembership.VIEWER)
    Runner.objects.create(name="cloud-ec2-2", kind=Runner.CLOUD, host="x", owner=jj, workspace=ws,
                          status=Runner.ONLINE, capabilities={})
    Agent.objects.create(slug="ace", name="Ace", workspace=ws, owner=jj)
    monkeypatch.setattr(alerts, "SOURCES", [SOURCE])
    monkeypatch.setattr(alerts, "send_to_user", lambda user, title, body, url: False)
    return {"jj": jj, "member": member, "ws": ws}


def _inv(fleet, status=FailureInvestigation.ESCALATED, **kw):
    now = timezone.now()
    return FailureInvestigation.objects.create(
        workspace=fleet["ws"], fingerprint=kw.pop("fingerprint", "fp1"), sample_note=NOTE,
        first_seen=now, last_seen=now, status=status, occurrences=kw.pop("occurrences", 3),
        agents=kw.pop("agents", ["ace"]), runners=kw.pop("runners", ["cloud-ec2-2", "ghost-box"]), **kw)


def test_resolved_investigation_raises_nothing(fleet):
    _inv(fleet, status=FailureInvestigation.RESOLVED, fingerprint="fp2")
    assert src.reconcile(timezone.now()) == []


@pytest.fixture
def ada(fleet):
    return looks_into_failures(Agent.objects.create(slug="ada", name="Ada", workspace=fleet["ws"], owner=fleet["jj"]))


@pytest.mark.parametrize("status", ["open", "debugger_failed", "held", "pending_deploy"])
def test_the_agent_stages_are_alerts_the_debugger_holds(fleet, ada, status):
    """The agent stages are alerts the debugger holds: they must not raise nothing
    (open) or raise as a person's (held, debugger_failed): an alert means "needs a
    person", and without the agent as its handler it would have no assignee."""
    runner = Runner.objects.get(name="cloud-ec2-2")
    # pending_deploy only stays so while a runner it hit is known to lack the fix.
    Runner.objects.filter(pk=runner.pk).update(code_sha="aaaaaaa1", code_committed_at=1)
    inv = _inv(fleet, status=status, fix_commit="bbbbbbb2", fix_committed_at=timezone.now())
    (r,) = src.reconcile(timezone.now())
    assert r.subject_key == f"investigation:{inv.pk}"
    assert r.workspace == "dimagi"
    pending = status == "pending_deploy"
    assert r.title == "Ace keeps failing to finish work" + (": the fix is on its way" if pending else "")
    assert r.body.startswith("Nothing is needed from you.")
    lead = "Fix pending deploy" if pending else "Turns keep failing"
    assert r.details.startswith(f"{lead} for ace on cloud-ec2-2, ghost-box: "
                                "Couldn't confirm your message was delivered to the session.")
    assert r.scopes == ("workspace:dimagi", f"runner:{runner.pk}", "agent:ace")  # unknown runner skipped
    assert r.url == f"/w/dimagi/investigations/{inv.pk}"   # its own page
    assert src.failed_turns_path(inv) == "/w/dimagi/agents/ace/turns"
    assert (r.handler_agent, r.handler_user) == (ada.pk, None)
    assert r.fingerprint == f"{status}:{ada.pk}:"
    assert src.SEVERITY == "action" and src.CONFIRM_WITHIN is None


def test_escalated_is_the_persons_with_the_ask(fleet, ada):
    _inv(fleet, handler=fleet["jj"], ask="Sign Claude back in on cloud-ec2-2.")
    (r,) = src.reconcile(timezone.now())
    assert (r.handler_agent, r.handler_user) == (None, fleet["jj"].pk)
    assert r.title == "Ace keeps failing to finish work and needs you"
    # The person reads the ask, not the runner's raw error.
    assert r.body == r.ask == "Sign Claude back in on cloud-ec2-2."
    assert "delivered" not in r.title and r.details == ""  # the note is not theirs to read


def test_a_hand_off_email_says_the_ask_once(fleet, ada, monkeypatch, django_capture_on_commit_callbacks):
    sent = []
    monkeypatch.setattr(alerts, "_send", lambda subject, text, html, to: sent.append((to, text, html)) or "sent")
    _inv(fleet, handler=fleet["jj"], ask="Sign Claude back in on cloud-ec2-2.")
    with django_capture_on_commit_callbacks(execute=True):
        alerts.tick(timezone.now())
    ((to, text, html),) = sent
    assert to == "jj@dimagi.com"
    assert text.count("Sign Claude back in") == 1 and html.count("Sign Claude back in") == 1
    assert "delivered" not in text


def test_a_hand_off_email_says_what_to_do_then_what_happened(fleet, ada, monkeypatch,
                                                              django_capture_on_commit_callbacks):
    sent = []
    monkeypatch.setattr(alerts, "_send", lambda subject, text, html, to: sent.append((text, html)) or "sent")
    _inv(fleet, handler=fleet["jj"], ask="Sign Claude back in.", found="Its login ran out on Monday.")
    with django_capture_on_commit_callbacks(execute=True):
        alerts.tick(timezone.now())
    ((text, html),) = sent
    for said in (text, html):
        assert said.count("Sign Claude back in.") == 1
        assert said.index("Sign Claude back in.") < said.index("What happened: Its login ran out on Monday.")


def test_the_runners_owner_gets_the_alert_in_the_runners_workspace(fleet, ada):
    """They need be neither in the debugger's workspace nor an admin of their own."""
    owner, other = _user("owner"), _user("other")
    child = Workspace.objects.create(slug="commcare", display_name="CommCare", created_by=fleet["jj"],
                                     parent=fleet["ws"])
    for u in (owner, other):
        WorkspaceMembership.objects.create(workspace=child, user=u, role=WorkspaceMembership.EDITOR)
    Runner.objects.create(name="laptop", kind=Runner.EMDASH, host="y", workspace=child, status=Runner.ONLINE,
                          capabilities={}, owner=owner)
    _inv(fleet, runners=["laptop"], handler=owner, ask="Sign in to Claude.")
    alerts.tick(timezone.now())
    alert = Alert.objects.get(kind=src.KIND)
    assert alert.workspace_id == "commcare" and alert.handler_user_id == owner.pk
    assert [a.id for a in alerts.visible_actions(alert, owner)] == ["open", "turns", "mark_resolved", "dismiss"]
    assert alerts.visible_actions(alert, other) == []


@pytest.mark.parametrize("occurrences, escalated, lead", [
    (1, True, "Ace could not finish something and needs you"),
    (2, True, "Ace keeps failing to finish work and needs you"),
    (1, False, "Ace could not finish something"),
    (5, False, "Ace keeps failing to finish work"),
])
def test_the_title_says_keep_failing_only_when_it_has_recurred(fleet, ada, occurrences, escalated, lead):
    """Investigation 26: one test turn read as "turns keep failing", and its owner went looking for an outage."""
    kw = {"handler": fleet["jj"], "ask": "Look."} if escalated else {"status": FailureInvestigation.OPEN}
    _inv(fleet, occurrences=occurrences, **kw)
    (r,) = src.reconcile(timezone.now())
    assert r.title.startswith(lead)


def test_an_agent_held_alert_is_silent_and_a_hand_off_tells_one_person(fleet, ada, monkeypatch,
                                                                         django_capture_on_commit_callbacks):
    """The rule on the framework, not just this source: a BLOCKING alert an agent
    holds notifies no one on the tick; handing it to a person notifies them once."""
    monkeypatch.setattr(src, "SEVERITY", "blocking")
    inv = _inv(fleet, status=FailureInvestigation.OPEN)
    with django_capture_on_commit_callbacks(execute=True):
        alerts.tick(timezone.now())
        alerts.tick(timezone.now())
    alert = Alert.objects.get(kind=src.KIND)
    assert alert.handler_agent_id == ada.pk
    assert not alert.events.filter(kind="notified").exists()

    inv.status, inv.handler, inv.ask = FailureInvestigation.ESCALATED, fleet["jj"], "Look at cloud-ec2-2."
    inv.save()
    with django_capture_on_commit_callbacks(execute=True):
        alerts.tick(timezone.now())
        alerts.tick(timezone.now())
    alert.refresh_from_db()
    assert alert.handler_user_id == fleet["jj"].pk and alert.handler_agent_id is None
    assert [e.payload["to"] for e in alert.events.filter(kind="notified")] == [[fleet["jj"].pk]]


def test_title_is_capped_and_url_falls_back(fleet):
    inv = _inv(fleet, status=FailureInvestigation.HELD, agents=[], runners=[])
    inv.sample_note = "x" * 400
    inv.save()
    (r,) = src.reconcile(timezone.now())
    first = r.details.split("\n", 1)[0]
    assert len(first.split(": ", 1)[1]) <= 120 and first.startswith("Turns keep failing on ")
    assert r.title.startswith("An agent keeps failing")
    assert src.failed_turns_path(inv) == "/w/dimagi/activity?status=failed"


def test_url_opens_an_agent_in_a_child_workspace_on_its_own_turns_tab(fleet):
    """Investigation 31: otto lives in `connect`, below the investigation's `dimagi`."""
    child = Workspace.objects.create(slug="connect", display_name="Connect", created_by=fleet["jj"],
                                     parent=fleet["ws"])
    Agent.objects.create(slug="otto", name="otto", workspace=child, owner=fleet["jj"])
    inv = _inv(fleet, agents=["otto"])
    assert src.failed_turns_path(inv) == "/w/connect/agents/otto/turns"


def test_url_does_not_open_an_agent_outside_the_tree(fleet):
    other = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=fleet["jj"])
    Agent.objects.create(slug="stray", name="stray", workspace=other, owner=fleet["jj"])
    inv = _inv(fleet, agents=["stray"])
    assert src.failed_turns_path(inv) == "/w/dimagi/activity?status=failed&agent=stray"


SF_ABORT = ("Aborted by canopy: the turn could not do its work in mcp__plugin_chrome-sales_salesforce__sf_query. "
            "mcp__plugin_chrome-sales_salesforce__sf_query failed on the agent's credentials: Error: Not authenticated")


def test_a_credential_abort_names_whose_login_and_the_service_and_links_the_latest_agent(fleet, ada):
    """Investigation 38: the alert said "turns keep failing on cloud-ec2-live: … could
    not do its work in mcp__plugin_chrome-sales_salesforce__sf_query." It named a
    runner that was not at fault, neither agent, and linked the FIRST agent's turns
    when the failure that mailed him was the second agent's."""
    Agent.objects.create(slug="budgy", name="Budgy", workspace=fleet["ws"], owner=fleet["jj"])
    _inv(fleet, status=FailureInvestigation.OPEN, agents=["budgy", "ace"],
         runners=["cloud-ec2-live"], occurrences=2)
    inv = FailureInvestigation.objects.get()
    inv.sample_note = SF_ABORT
    inv.save()
    (r,) = src.reconcile(timezone.now())
    assert r.title.startswith("Budgy and Ace keep failing")
    assert r.details.startswith("Turns keep failing for budgy, ace on cloud-ec2-live: "
                                "their salesforce login was refused (Error: Not authenticated)")
    assert src.failed_turns_path(inv) == "/w/dimagi/agents/ace/turns"


def test_a_credential_abort_in_a_non_mcp_tool_names_the_tool(fleet, ada):
    inv = _inv(fleet, status=FailureInvestigation.OPEN, occurrences=1)
    inv.sample_note = ("Aborted by canopy: the turn could not do its work in Bash. Bash failed on the "
                       "agent's credentials: gog: token expired")
    inv.save()
    (r,) = src.reconcile(timezone.now())
    assert r.details.startswith("A turn failed for ace on cloud-ec2-2, ghost-box: its Bash login was refused "
                                "(gog: token expired)")


def test_mark_resolved_keeps_the_open_ask_on_the_resolution(fleet):
    """Resolving from the button fixes nothing, so what the hand-off said was needed
    must survive it — a recurrence repeats it (auto_debug._came_back_ask)."""
    inv = _inv(fleet, handler=fleet["jj"], ask="Attach the Salesforce vault to budgy, or tell the requester.")
    alerts.tick(timezone.now())
    alerts.act(Alert.objects.get(kind=src.KIND), fleet["jj"], "mark_resolved")
    inv.refresh_from_db()
    assert inv.resolution_note == ("Marked resolved from the alert; nothing was fixed. "
                                   "It needed: Attach the Salesforce vault to budgy, or tell the requester.")


def test_mark_resolved_resolves_investigation_and_alert(fleet):
    inv = _inv(fleet)
    alerts.tick(timezone.now())
    alert = Alert.objects.get(kind=src.KIND)
    ids = [a.id for a in alerts.visible_actions(alert, fleet["jj"])]
    assert ids == ["open", "turns", "mark_resolved", "dismiss"]
    alerts.act(alert, fleet["jj"], "mark_resolved")
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.RESOLVED
    assert inv.resolved_by == fleet["jj"]
    assert inv.resolution_note == "Marked resolved from the alert; nothing was fixed."
    alert.refresh_from_db()
    assert alert.status == Alert.RESOLVED and alert.resolved_reason == Alert.REASON_ACTION


def test_non_log_reader_sees_nothing(fleet):
    _inv(fleet)
    alerts.tick(timezone.now())
    alert = Alert.objects.get(kind=src.KIND)
    assert alerts.visible_actions(alert, fleet["member"]) == []


def _repeat(inv, note="Same failure again. Details differ."):
    """The real repeat path: `auto_debug._add_occurrence`, then the save its
    caller makes."""
    import types
    import uuid

    from apps.harness import auto_debug

    auto_debug._add_occurrence(inv, types.SimpleNamespace(pk=uuid.uuid4()), note, "ace", "cloud-ec2-2",
                               timezone.now())
    inv.save()


def test_dismiss_sticks_through_repeats_and_reopens_on_status_change(fleet, django_capture_on_commit_callbacks):
    inv = _inv(fleet)
    alerts.tick(timezone.now())
    alert = Alert.objects.get(kind=src.KIND)
    alerts.dismiss(alert, fleet["jj"])  # not offered on screen; pins the fingerprint rule
    _repeat(inv)
    _repeat(inv)
    alerts.tick(timezone.now())
    alert.refresh_from_db()
    assert inv.occurrences == 5
    assert alert.status == Alert.DISMISSED  # a repeat is not a new fact
    inv.status = FailureInvestigation.DEBUGGER_FAILED
    inv.save()
    alerts.tick(timezone.now())
    alert.refresh_from_db()
    assert alert.status == Alert.OPEN  # a status change is


@pytest.mark.parametrize("status", ["resolved"])
def test_mark_resolved_refuses_once_the_investigation_moved_on(fleet, status):
    """Someone resolved it since the alert was raised: the stale alert must not
    clobber that."""
    inv = _inv(fleet)
    alerts.tick(timezone.now())
    alert = Alert.objects.get(kind=src.KIND)
    FailureInvestigation.objects.filter(pk=inv.pk).update(status=status, resolution_note="by the debugger")
    with pytest.raises(ValueError, match="already resolved"):
        alerts.act(alert, fleet["jj"], "mark_resolved")
    inv.refresh_from_db()
    assert inv.status == status and inv.resolution_note == "by the debugger"
    alert.refresh_from_db()
    assert alert.status == Alert.OPEN
    assert not alert.events.filter(kind="acted").exists()  # rolled back with the refusal
