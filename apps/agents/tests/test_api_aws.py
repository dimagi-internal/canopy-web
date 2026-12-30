"""`POST /api/agents/{slug}/aws-credentials` — one hour of a named AWS role, as the agent."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents import api_aws
from apps.agents.models import Agent
from apps.events import services as events
from apps.events.models import Event
from apps.mcp.api_tools import EXCLUDED
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.token_helpers import pat_client
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

ROLE_ARN = "arn:aws:iam::858923557655:role/labs-jj-observe-readonly"


class FakeSts:
    def __init__(self, fail: Exception | None = None):
        self.calls: list[dict] = []
        self.fail = fail

    def assume_role(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise self.fail
        return {"Credentials": {
            "AccessKeyId": "ASIAEXAMPLE", "SecretAccessKey": "secret", "SessionToken": "tok",
            "Expiration": dt.datetime(2026, 10, 29, 18, 0, tzinfo=dt.timezone.utc)}}


@pytest.fixture()
def sts(monkeypatch, settings):
    settings.CANOPY_AWS_ROLES = {"labs-observe": ROLE_ARN}
    # The custodial machinery itself, on a write role; the shipped sealed-only fence is pinned in
    # tests/test_aws_role_requests.py.
    settings.CANOPY_AWS_SEALED_ONLY_ROLES = []
    fake = FakeSts()
    monkeypatch.setattr(api_aws, "sts_client", lambda: fake)
    return fake


@built_once
def tenancy():
    ws = a_workspace("dimagi")
    owner = a_member(ws, email="jj@dimagi.com", role=M.OWNER)
    viewer = a_member(ws, email="vi@dimagi.com", role=M.VIEWER)
    outsider = a_member(a_workspace("elsewhere"), email="out@example.com", role=M.OWNER)
    # The agent's own login is only a viewer: the route must accept it as itself.
    bot = a_member(ws, email="hal@dimagi-ai.com", role=M.VIEWER)
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=owner, user=bot)
    return {"owner": owner, "viewer": viewer, "outsider": outsider, "bot": bot, "agent": agent}


def _post(c, role="labs-observe", slug="hal"):
    return c.post(f"/api/agents/{slug}/aws-credentials", data=json.dumps({"role": role}),
                  content_type="application/json")


def test_agent_own_login_gets_credential_process_json_stamped_with_the_agent(tenancy, sts):
    r = _post(pat_client(tenancy["bot"]))
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["Version"] == 1
    assert body["AccessKeyId"] == "ASIAEXAMPLE" and body["SessionToken"] == "tok"
    assert body["Expiration"] == "2026-10-29T18:00:00Z"
    assert body["RoleArn"] == ROLE_ARN
    (call,) = sts.calls
    assert call["RoleArn"] == ROLE_ARN
    assert call["SourceIdentity"] == "canopy-agent-hal"
    assert call["DurationSeconds"] == 3600
    assert {"Key": "agent", "Value": "hal"} in call["Tags"]
    assert {"Key": "caller", "Value": "agent-login"} in call["Tags"]
    ev = Event.objects.get(kind="agent.aws.issued")
    assert ev.payload["agent"] == "hal" and ev.payload["role"] == "labs-observe"
    assert "secret" not in json.dumps(ev.payload) and "tok" not in json.dumps(ev.payload)


def test_every_issue_is_a_row_of_its_own_and_none_is_pruned(tenancy, sts):
    for _ in range(3):
        assert _post(pat_client(tenancy["bot"])).status_code == 200
    rows = Event.objects.filter(kind="agent.aws.issued")
    assert [r.count for r in rows] == [1, 1, 1]
    rows.update(last_seen_at=timezone.now() - dt.timedelta(days=400))
    assert events.prune(older_than=dt.timedelta(days=30)) == 0
    assert rows.count() == 3


def test_an_editor_token_may_ask_too(tenancy, sts):
    assert _post(pat_client(tenancy["owner"])).status_code == 200
    assert {"Key": "caller", "Value": f"user-{tenancy['owner'].pk}"} in sts.calls[0]["Tags"]


def test_a_viewer_is_refused_and_an_outsider_sees_no_agent(tenancy, sts):
    assert _post(pat_client(tenancy["viewer"])).status_code == 403
    assert _post(pat_client(tenancy["outsider"])).status_code == 404
    assert sts.calls == []


def test_a_browser_session_is_refused(tenancy, sts):
    c = Client()
    c.force_login(tenancy["owner"])
    assert _post(c).status_code == 403
    assert sts.calls == []


def test_only_roles_canopy_vends(tenancy, sts):
    r = _post(pat_client(tenancy["bot"]), role="labs-admin")
    assert r.status_code == 404
    assert "labs-observe" in r.json()["detail"]
    assert sts.calls == []


RW_ARN = "arn:aws:iam::858923557655:role/labs-jj-agent-readwrite"


def test_a_role_for_listed_agents_goes_to_those_agents_only(tenancy, sts, settings):
    settings.CANOPY_AWS_ROLES = {"labs-read": ROLE_ARN, "labs-readwrite": RW_ARN}
    settings.CANOPY_AWS_ROLE_AGENTS = {"labs-readwrite": ["ada"]}
    r = _post(pat_client(tenancy["bot"]), role="labs-readwrite")
    assert r.status_code == 403
    # Anyone else needs a grant a person approved, and is told where to ask.
    assert r.json()["error"] == "approval_required"
    assert r.json()["request_with"] == "POST /api/agents/hal/aws-role-requests"
    assert sts.calls == []
    # Not listed: any agent that may ask.
    assert _post(pat_client(tenancy["bot"]), role="labs-read").status_code == 200
    settings.CANOPY_AWS_ROLE_AGENTS = {"labs-readwrite": ["hal"]}
    r = _post(pat_client(tenancy["bot"]), role="labs-readwrite")
    assert r.status_code == 200, r.content
    assert sts.calls[-1]["RoleArn"] == RW_ARN
    assert sts.calls[-1]["SourceIdentity"] == "canopy-agent-hal"


def test_the_shipped_settings_keep_the_old_name_and_fence_readwrite():
    from django.conf import settings as live

    roles = live.CANOPY_AWS_ROLES
    assert roles["labs-read"] == roles["labs-observe"] == ROLE_ARN
    assert roles["labs-readwrite"] == RW_ARN
    # Every role is fenced. labs-read (and its old name) is standing only for the devops agents;
    # the write roles are request-only for every agent, hal and ada included.
    assert roles["labs-config"] == "arn:aws:iam::858923557655:role/labs-jj-agent-config"
    assert set(live.CANOPY_AWS_ROLE_AGENTS) == set(roles)
    assert live.CANOPY_AWS_ROLE_AGENTS == {"labs-read": ["ada", "hal"], "labs-observe": ["ada", "hal"],
                                           "labs-readwrite": [], "labs-config": []}
    # An approver reads what each vended role can do.
    assert set(live.CANOPY_AWS_ROLE_SUMMARIES) >= set(roles)
    # Every role has the one line an approver reads.
    assert set(live.CANOPY_AWS_ROLE_SUMMARIES) == set(roles)


def test_aws_refusal_is_a_502_with_the_reason(tenancy, monkeypatch, settings):
    settings.CANOPY_AWS_ROLES = {"labs-observe": ROLE_ARN}
    monkeypatch.setattr(api_aws, "sts_client", lambda: FakeSts(fail=RuntimeError("AccessDenied")))
    r = _post(pat_client(tenancy["bot"]))
    assert r.status_code == 502
    assert "AccessDenied" in r.json()["detail"]


def test_never_an_mcp_tool():
    assert "agent_aws_credentials" in EXCLUDED
