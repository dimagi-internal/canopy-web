"""An account lent to a TEAM: one sign-in, used by every agent in the team (apps/agents/credentials/
team_lending.py, docs/architecture/teams.md § Lending an account to a team).

What is pinned: who may lend (an owner or admin of the team, with their own account or that of an
agent they own), what the runner is told (seal to every machine that runs the team's agents and
the lender, bound to the team), what is stored (once, on the team), who gets it (every agent in
the team, one that joins later too, none that left, and none once the lender is no longer a team
admin), that an agent's own entry of the same name comes first, that a holder re-seals it for a
waiting machine, and that the team page shows it and its lender or a team admin withdraws it.
"""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.agents.credentials import accounts, team_lending, vault_engine, zk_seal
from apps.agents.models import Agent, AgentCredential, AgentGoogleMint, TeamCredential
from apps.harness.models import Runner, RunnerAssignment
from apps.passkeys.testing import give_vault_key
from apps.workspaces import teams
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.machines import a_machine
from tests.fixtures.vault_zk import ref

CALLBACK = "/api/oauth/google/callback"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
EVA = "eva@dimagi-ai.com"
ENTRY = f"google-delegated-{EVA}"
TOKEN = '{"refresh_token": "1//eva"}'


@pytest.fixture
def board(settings):
    settings.SOCIALACCOUNT_PROVIDERS = {
        "google": {"APP": {"client_id": "cid.apps.googleusercontent.com", "secret": "GOCSPX-x"}}}
    users = get_user_model()
    jj = users.objects.create_user(username="jj", email="jj@dimagi.com")
    sam = users.objects.create_user(username="sam", email="sam@dimagi.com")
    ws = Workspace.objects.create(slug="strategy", display_name="Strategy", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=sam, role=WorkspaceMembership.OWNER)
    team = teams.create(ws, "Virtual board", by=jj).workspace
    WorkspaceMembership.objects.create(workspace=team, user=sam, role=WorkspaceMembership.EDITOR)
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=jj, google_account=EVA)
    paul = Agent.objects.create(slug="paul", name="Paul", workspace=team, owner=jj)
    ben = Agent.objects.create(slug="ben", name="Ben", workspace=team, owner=jj)
    give_vault_key(jj)
    cloud = Runner.objects.create(name="cloud-ec2-live", kind=Runner.CLOUD, owner=jj, workspace=ws,
                                  last_heartbeat_at=timezone.now(), status=Runner.ONLINE,
                                  capabilities={"google_mint": True})
    cloud2 = Runner.objects.create(name="cloud-ec2-2", kind=Runner.CLOUD, owner=jj, workspace=ws,
                                   last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    for agent in (paul, ben):
        RunnerAssignment.objects.create(agent=agent, runner=cloud, rank=0)
    RunnerAssignment.objects.create(agent=ben, runner=cloud2, rank=1)
    machine, _, ecdh = a_machine(cloud, jj)
    machine2, _, ecdh2 = a_machine(cloud2, jj)
    client = Client()
    client.force_login(jj)
    return {"client": client, "box": client, "jj": jj, "sam": sam, "ws": ws, "team": team, "eva": eva,
            "paul": paul, "ben": ben, "cloud": cloud, "cloud2": cloud2, "machine": machine, "ecdh": ecdh,
            "machine2": machine2, "ecdh2": ecdh2}


def _base(b) -> str:
    return f"/api/workspaces/{b['team'].slug}/team"


def _start(b, client=None, **body):
    return (client or b["client"]).post(f"{_base(b)}/google/lend", {"account": EVA, **body},
                                        content_type="application/json")


def _runner_post(b, mint_id, step, body):
    return b["box"].post(f"/api/harness/runners/{b['cloud'].pk}/google-mint/{mint_id}/{step}",
                         body, content_type="application/json")


def _claim(b):
    r = b["box"].get(f"/api/harness/runners/{b['cloud'].pk}/mint/claim")
    assert r.status_code == 200, r.content
    return r.json()["google"]


def _to_code(b, **body) -> tuple[str, dict]:
    r = _start(b, **body)
    assert r.status_code == 200, r.content
    mint_id = r.json()["id"]
    assert r.json()["delegated"] is True and r.json()["expected_account"] == EVA
    _claim(b)
    assert _runner_post(b, mint_id, "challenge", {"code_challenge": CHALLENGE}).status_code == 204
    url = b["client"].get(f"{_base(b)}/google/lend/{mint_id}").json()["authorize_url"]
    q = parse_qs(urlparse(url).query)
    assert q["login_hint"] == [EVA]
    res = b["client"].get(CALLBACK, {"state": q["state"][0], "code": "4/code"})
    assert res["Location"].endswith(f"/w/{b['team'].slug}/team?google=pending&mint={mint_id}#lent")
    return mint_id, _claim(b)


def _seal(work, recipients=None):
    rows = recipients if recipients is not None else work["recipients"]
    return zk_seal.seal_to(TOKEN, agent_id=work["binding_id"], name=work["name"], kv=work["kv"],
                           recipients=[(r["kind"], r["target"], r["public_jwk"]) for r in rows])


def _lend(b, **body) -> TeamCredential:
    mint_id, work = _to_code(b, **body)
    r = _runner_post(b, mint_id, "result", {"value_zk": _seal(work), "kv": work["kv"], "account": EVA,
                                            "name": work["name"]})
    assert r.status_code == 204, r.content
    return TeamCredential.objects.get(team=b["team"], name=ENTRY)


def _opens(value, binding, machine, ecdh) -> str:
    return ref.open_sealed_value(value, binding, ENTRY, "device", machine.ecdh_jkt, ecdh)


# --- lending ------------------------------------------------------------------------

@pytest.mark.django_db
def test_lending_eva_to_the_team_seals_it_once_to_every_machine_that_runs_its_agents(board):
    b = board
    mint_id, work = _to_code(b, services=["drive", "docs", "sheets", "slides"])
    assert work["binding_id"] == f"team:{b['team'].slug}" and work["name"] == ENTRY
    targets = {(r["kind"], r["target"]) for r in work["recipients"]}
    assert targets == {("device", b["machine"].ecdh_jkt), ("device", b["machine2"].ecdh_jkt),
                       ("member", str(b["jj"].pk))}
    r = _runner_post(b, mint_id, "result", {"value_zk": _seal(work), "kv": work["kv"], "account": EVA,
                                            "name": ENTRY})
    assert r.status_code == 204, r.content
    assert b["client"].get(f"{_base(b)}/google/lend/{mint_id}").json()["outcome"] == "ok"
    entry = TeamCredential.objects.get(team=b["team"], name=ENTRY)
    assert (entry.delegated_by, entry.delegated_by_agent, entry.provider) == (b["jj"], b["eva"], "google")
    assert entry.identity["services"] == ["drive", "docs", "sheets", "slides"]
    assert not AgentCredential.objects.filter(name=ENTRY).exists(), "stored once, on the team, not per agent"
    assert _opens(entry.value_zk, f"team:{b['team'].slug}", b["machine"], b["ecdh"]) == TOKEN
    with pytest.raises(Exception):  # never as one agent's entry
        _opens(entry.value_zk, str(b["paul"].pk), b["machine"], b["ecdh"])


@pytest.mark.django_db
def test_every_agent_in_the_team_gets_it_in_its_runner_resolve(board):
    b = board
    _lend(b)
    for agent in (b["paul"], b["ben"]):
        out = accounts.resolve_payload(agent, b["machine"])
        assert out[ENTRY]["binding_id"] == f"team:{b['team'].slug}" and out[ENTRY]["team"] == b["team"].slug
    assert ENTRY in accounts.resolve_payload(b["ben"], b["machine2"])
    assert ENTRY not in accounts.resolve_payload(b["paul"], b["machine2"]), "that box does not run paul"
    assert ENTRY not in accounts.resolve_payload(b["eva"], b["machine"]), "eva is not in the team"


@pytest.mark.django_db
def test_an_agent_that_joins_later_gets_it_and_one_that_leaves_does_not(board):
    b = board
    _lend(b)
    eric = Agent.objects.create(slug="eric", name="Eric", workspace=b["team"], owner=b["jj"])
    RunnerAssignment.objects.create(agent=eric, runner=b["cloud"], rank=0)
    assert ENTRY in accounts.resolve_payload(eric, b["machine"])
    b["paul"].workspace = b["ws"]
    b["paul"].save(update_fields=["workspace"])
    assert ENTRY not in accounts.resolve_payload(b["paul"], b["machine"])


@pytest.mark.django_db
def test_it_stops_when_the_lender_is_no_longer_a_team_admin(board):
    b = board
    entry = _lend(b)
    sam = b["sam"]
    WorkspaceMembership.objects.filter(workspace=b["team"], user=sam).update(role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.filter(workspace=b["team"], user=b["jj"]).update(role=WorkspaceMembership.EDITOR)
    assert not team_lending.serves(entry)
    assert ENTRY not in accounts.resolve_payload(b["paul"], b["machine"])


@pytest.mark.django_db
def test_it_stops_when_eva_changes_owner(board):
    b = board
    entry = _lend(b)
    b["eva"].owner = b["sam"]
    b["eva"].save(update_fields=["owner"])
    assert not team_lending.serves(TeamCredential.objects.get(pk=entry.pk))


@pytest.mark.django_db
def test_an_agents_own_entry_of_the_same_name_comes_first(board):
    b = board
    _lend(b)
    own = zk_seal.seal_to("own", agent_id=str(b["paul"].pk), name=ENTRY, kv=0,
                          recipients=[("device", b["machine"].ecdh_jkt, b["machine"].ecdh_public_jwk)])
    AgentCredential.objects.create(agent=b["paul"], name=ENTRY, value_zk=own, account="delegated",
                                   delegated_by=b["jj"], provider="google")
    out = accounts.resolve_payload(b["paul"], b["machine"])
    assert out[ENTRY]["value_zk"] == own and "binding_id" not in out[ENTRY]


# --- who may --------------------------------------------------------------------------

@pytest.mark.django_db
def test_a_team_editor_may_not_lend(board):
    b = board
    sam = Client()
    sam.force_login(b["sam"])
    assert _start(b, client=sam).status_code == 403
    assert not AgentGoogleMint.objects.exists()


@pytest.mark.django_db
def test_only_eva_s_owner_may_lend_her_account(board):
    b = board
    b["eva"].owner = b["sam"]
    b["eva"].save(update_fields=["owner"])
    r = _start(b)
    assert r.status_code == 403 and r.json()["error"] == "not_the_lenders_owner"


@pytest.mark.django_db
def test_someone_outside_the_team_sees_nothing(board):
    b = board
    _lend(b)
    outsider = get_user_model().objects.create_user(username="o", email="o@dimagi.com")
    WorkspaceMembership.objects.create(workspace=b["ws"], user=outsider, role=WorkspaceMembership.OWNER)
    c = Client()
    c.force_login(outsider)
    assert c.get(_base(b)).status_code == 404
    assert _start(b, client=c).status_code == 404
    entry = TeamCredential.objects.get(team=b["team"])
    assert c.delete(f"{_base(b)}/lent/{entry.pk}").status_code == 404


@pytest.mark.django_db
def test_a_workspace_is_not_lent_to_as_a_team(board):
    b = board
    r = b["client"].post("/api/workspaces/strategy/team/google/lend", {"account": EVA},
                         content_type="application/json")
    assert r.status_code == 422


# --- keeping it -----------------------------------------------------------------------

@pytest.mark.django_db
def test_a_machine_that_holds_it_reseals_it_for_one_that_waits(board):
    b = board
    mint_id, work = _to_code(b)
    first = [r for r in work["recipients"] if r["target"] != b["machine2"].ecdh_jkt]
    assert _runner_post(b, mint_id, "result", {"value_zk": _seal(work, first), "kv": work["kv"], "account": EVA,
                                               "name": ENTRY}).status_code == 204
    entry = TeamCredential.objects.get(team=b["team"])
    assert ENTRY not in accounts.resolve_payload(b["ben"], b["machine2"]), "not sealed to it yet"
    items = [w for w in accounts.keeper_work(b["cloud"]) if w["name"] == ENTRY]
    assert len(items) == 1
    w = items[0]
    assert w["agent"] == "ben" and w["binding_id"] == f"team:{b['team'].slug}"
    assert w["waiting"] == [b["machine2"].ecdh_jkt]
    assert w["expect"] == vault_engine.value_digest(entry.value_zk)
    resealed = zk_seal.seal_to(TOKEN, agent_id=w["binding_id"], name=ENTRY, kv=0,
                               recipients=[(r["kind"], r["target"], r["public_jwk"]) for r in w["recipients"]])
    r = b["box"].put(w["reseal_path"], {"value_zk": resealed, "expect": w["expect"]}, content_type="application/json")
    assert r.status_code == 200, r.content
    assert sorted(r.json()["machines"]) == ["cloud-ec2-2", "cloud-ec2-live"]
    assert ENTRY in accounts.resolve_payload(b["ben"], b["machine2"])
    assert _opens(TeamCredential.objects.get(pk=entry.pk).value_zk, w["binding_id"], b["machine2"], b["ecdh2"]) == TOKEN
    assert not [w for w in accounts.keeper_work(b["cloud"]) if w["name"] == ENTRY], "nothing waits any more"


@pytest.mark.django_db
def test_a_reseal_to_a_stranger_is_refused(board):
    b = board
    mint_id, work = _to_code(b)
    first = [r for r in work["recipients"] if r["target"] != b["machine2"].ecdh_jkt]
    _runner_post(b, mint_id, "result",
                 {"value_zk": _seal(work, first), "kv": work["kv"], "account": EVA, "name": ENTRY})
    w = next(w for w in accounts.keeper_work(b["cloud"]) if w["name"] == ENTRY)
    other = Runner.objects.create(name="someone", kind=Runner.CLOUD, owner=b["sam"], workspace=b["ws"])
    stranger, _, _ = a_machine(other, b["sam"])
    rows = [(r["kind"], r["target"], r["public_jwk"]) for r in w["recipients"]]
    bad = zk_seal.seal_to(TOKEN, agent_id=w["binding_id"], name=ENTRY, kv=0,
                          recipients=rows + [("device", stranger.ecdh_jkt, stranger.ecdh_public_jwk)])
    r = b["box"].put(w["reseal_path"], {"value_zk": bad, "expect": w["expect"]}, content_type="application/json")
    assert r.status_code == 422


# --- the team page and withdrawing ------------------------------------------------------

@pytest.mark.django_db
def test_the_team_page_shows_its_people_agents_machines_and_what_is_lent(board):
    b = board
    _lend(b)
    page = b["client"].get(_base(b)).json()
    assert page["can_manage"] is True and page["workspace"] == "strategy"
    assert {p["email"] for p in page["people"]} == {"jj@dimagi.com", "sam@dimagi.com"}
    assert {a["slug"] for a in page["agents"]} == {"paul", "ben"}
    machines = {m["name"]: m["agents"] for m in page["machines"]}
    assert machines == {"cloud-ec2-live": ["ben", "paul"], "cloud-ec2-2": ["ben"]}
    [lent] = page["lent"]
    assert lent["account"] == EVA and lent["in_force"] and lent["can_withdraw"]
    assert sorted(lent["machines"]) == ["cloud-ec2-2", "cloud-ec2-live"] and lent["waiting"] == []
    assert "value_zk" not in lent


@pytest.mark.django_db
def test_an_editor_sees_it_and_may_not_withdraw_it_and_the_lender_may(board):
    b = board
    entry = _lend(b)
    sam = Client()
    sam.force_login(b["sam"])
    page = sam.get(_base(b)).json()
    assert page["can_manage"] is False and page["lent"][0]["can_withdraw"] is False
    assert sam.delete(f"{_base(b)}/lent/{entry.pk}").status_code == 403
    assert b["client"].delete(f"{_base(b)}/lent/{entry.pk}").status_code == 204
    assert not TeamCredential.objects.exists()
    assert ENTRY not in accounts.resolve_payload(b["paul"], b["machine"])
