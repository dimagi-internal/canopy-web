"""Runners poll `GET /runners/{id}/vault-keeper` every few minutes, so what it costs is
bounded: the delegated half asks only about entries sealed to this box, and both halves
read the fleet once for every agent the box holds, not once per agent per question.

Fixture: `n` agents, each with its own owner, cloud runner, machine and a delegated
GitHub token, and a second machine of that runner waiting for a copy. `shared=True`
also has the first runner run every agent, so it holds every vault key and token."""
from __future__ import annotations


import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.agents.credentials import accounts, vault_keeper
from apps.harness.models import Runner
from tests.fixtures.keeper_fleet import keeper_fleet as _fleet

pytestmark = pytest.mark.django_db


def _count(fn, runner):
    with CaptureQueriesContext(connection) as q:
        out = fn(runner)
    return len(q), out


def test_the_delegated_work_does_not_grow_with_other_peoples_agents():
    small = _fleet(2, shared=False)
    n_small, work_small = _count(accounts.keeper_work, small)
    big = _fleet(8, shared=False, p="b")
    n_big, work_big = _count(accounts.keeper_work, big)
    assert [w["agent"] for w in work_small] == ["a0"] and [w["agent"] for w in work_big] == ["b0"]
    assert n_big == n_small


def test_a_box_with_nothing_sealed_to_it_answers_with_one_read():
    _fleet(3, shared=False)
    idle = Runner.objects.create(name="idle", kind=Runner.CLOUD, status=Runner.ONLINE)
    n, work = _count(accounts.keeper_work, idle)
    assert work == [] and n == 1


def test_a_box_that_holds_every_agent_lists_each_within_a_bound():
    runner = _fleet(6, shared=True)
    n_delegated, delegated = _count(accounts.keeper_work, runner)
    n_vault, vaults = _count(vault_keeper.work, runner)
    assert sorted(w["agent"] for w in delegated) == [f"a{i}" for i in range(6)]
    assert sorted(w["agent"] for w in vaults) == [f"a{i}" for i in range(6)]
    for w in delegated:
        assert len(w["waiting"]) >= 1 and w["device_jkt"]
    # Measured: 121 and 212 queries outside the route's `read_once` blocks (877 and 767
    # when each question read the fleet).
    assert n_delegated <= 140, n_delegated
    assert n_vault <= 240, n_vault


def test_the_keeper_route_reads_each_vaults_members_once_and_answers_the_same():
    """`GET /vault-keeper` asks each vault's members from several rules (who keeps, who
    waits, whose endorsements count) and each owner's license of their boxes: inside
    its `read_once` blocks each is worked out once, and the answer does not change."""
    from apps.agents.credentials import licenses, vault_members

    runner = _fleet(6, shared=True)
    n_plain, plain = _count(lambda r: (vault_keeper.work(r), accounts.keeper_work(r)), runner)
    with licenses.read_once(), vault_members.read_once():
        n_once, once = _count(lambda r: (vault_keeper.work(r), accounts.keeper_work(r)), runner)
    assert once == plain
    # Measured: 86 against 333 (186 before every vault's members, keys, endorsements and
    # delegated entries were read for all the box's agents at once).
    assert n_once <= 95 < n_plain, (n_once, n_plain)


def test_the_keeper_route_costs_the_same_however_many_agents_the_box_holds():
    """As the route runs it (a request's memo, `read_once`): every per-agent question is
    read for all the box's agents at once, so a box holding 12 agents costs what one
    holding 3 does, and the answer lists all of them."""
    from apps.agents.credentials import licenses, vault_members
    from apps.workspaces import request_memo

    def poll(runner):
        with request_memo.scope(), licenses.read_once(), vault_members.read_once():
            return _count(lambda r: (vault_keeper.work(r), accounts.keeper_work(r)), runner)

    n_small, (vaults_small, _) = poll(_fleet(3, shared=True))
    n_big, (vaults_big, delegated_big) = poll(_fleet(12, shared=True, p="b"))
    assert len(vaults_small) == 3 and len(vaults_big) == 12 and len(delegated_big) == 12
    assert n_big == n_small, (n_small, n_big)
    # Measured: 58.
    assert n_big <= 65, n_big


def _route_cost(box, client):
    """Queries of the keeper's two routes, called as a box's owner calls them over HTTP:
    the request memo, the route's `read_once` blocks and every prime, as on prod."""
    url = f"/api/harness/runners/{box.pk}/vault-keeper"
    with CaptureQueriesContext(connection) as q:
        res = client.get(url)
    assert res.status_code == 200, res.content
    n_get, body = len(q), res.json()
    report = {"refusals": [{"vault": body["agents"][0]["agent"], "user_id": str(box.owner_id),
                            "reason": "key_changed", "current_jkt": "x"}]}
    with CaptureQueriesContext(connection) as q:
        res = client.put(f"{url}/refusals", data=report, content_type="application/json")
    assert res.status_code == 200, res.content
    return n_get, len(q), body


def test_the_keeper_routes_cost_the_same_however_many_workspaces_vaults_and_licenses():
    """Prod's shape (`keeper_fleet_across_workspaces`): agents in several workspaces, a
    workspace vault in each, the box's own runner vault, and a licensed person's private
    runner per agent, and agents the box does not keep that a workspace vault serves and
    someone vouched a machine under. Each agent's roster, each workspace's members, each
    vault's attachments, members and machines, each license's caller-list check, the
    fleet's runners and each agent's grants are read once for all of them, so the routes
    cost the same at 2 x 3 as at 5 x 4."""
    from django.test import Client

    from tests.fixtures.keeper_fleet import keeper_fleet_across_workspaces
    from apps.passkeys.testing import grant_step_up

    def cost(box):
        c = Client()
        c.force_login(box.owner)
        grant_step_up(c)
        return _route_cost(box, c)

    # Both fleets made first, so each poll reads the same fleet around it.
    small_box = keeper_fleet_across_workspaces(2, 3, p="s")
    big_box = keeper_fleet_across_workspaces(5, 4, p="b")
    get_small, put_small, small = cost(small_box)
    get_big, put_big, big = cost(big_box)
    # Every agent's vault and every workspace vault (and the box's own) is listed, and
    # every agent's delegated token.
    assert len(small["agents"]) == 2 * 3 + 2 + 1 and len(big["agents"]) == 5 * 4 + 5 + 1
    assert len(big["delegated"]) == 5 * 4
    assert (get_big, put_big) == (get_small, put_small)
    # Measured: GET 93 and PUT 55 queries (456 a poll on prod before, growing with each
    # agent, workspace and license; 216 here before the endorsed agents' vaults were primed).
    assert get_big <= 98 and put_big <= 60, (get_big, put_big)


def test_a_due_rotation_campaign_costs_each_vault_only_its_own_payload():
    """While a campaign rotation is due on every vault, the keeper's poll carries each
    vault's wraps and values and marks its item claimed: those are a vault's own (three
    reads and one write). Its eligibility, policy and live item come from the poll's one
    shared read, not again per vault (prod's poll read each vault's item twice over)."""
    from django.test import Client

    from tests.fixtures.keeper_fleet import keeper_fleet_across_workspaces
    from apps.passkeys.testing import grant_step_up

    def cost(box):
        c = Client()
        c.force_login(box.owner)
        grant_step_up(c)
        return _route_cost(box, c)

    small_box = keeper_fleet_across_workspaces(2, 3, p="s", rotation_due=True)
    big_box = keeper_fleet_across_workspaces(5, 4, p="b", rotation_due=True)
    get_small, put_small, _ = cost(small_box)
    get_big, put_big, _ = cost(big_box)
    vaults_small, vaults_big = 2 * 3 + 2 + 1, 5 * 4 + 5 + 1
    assert put_big == put_small
    # Measured 5 a vault (wraps, three value reads, the claim). It was ~30 a vault.
    assert get_big - get_small <= 5 * (vaults_big - vaults_small), (get_small, get_big)


def test_a_box_resolving_an_agent_costs_the_same_however_large_the_fleet():
    """`/credentials/resolve` as a box runs it (bearer + its own device proof), on the
    prod-shaped fleet with three vaults layered under every agent. Which machines may hold
    each delegated entry is asked on one read of the fleet (each machine alone read its
    runner's flags: 42 reads at 5 x 4), and every layer's members, copy and values are read
    together, so the cost does not grow with machines, agents or layers."""
    from canopy_sdk.jose import make_dpop_proof
    from django.test import Client

    from apps.agents.models import Agent
    from tests.fixtures.keeper_fleet import keeper_fleet_across_workspaces
    from tests.token_helpers import pat_token

    def cost(box, p):
        agent = Agent.objects.get(slug=f"{p}0-0")
        pat, path = pat_token(box.owner), f"/api/agents/{agent.slug}/credentials/resolve"

        def call():
            return Client().get(path, HTTP_AUTHORIZATION=f"Bearer {pat}",
                                HTTP_DPOP=make_dpop_proof(box.device_sign, "GET", f"http://testserver{path}"))

        assert call().status_code == 200
        with CaptureQueriesContext(connection) as q:
            res = call()
        body = res.json()
        # Three root layers and the workspace's Shared vault, each opened with the box's copy.
        assert res.status_code == 200 and len(body["vaults"]) == 4 and body["delegated"]
        assert all(v["wrap"] for v in body["vaults"])
        return len(q)

    # Both fleets made first, so each resolve reads the same fleet around it.
    small_box = keeper_fleet_across_workspaces(2, 3, p="s", root_vaults=3)
    big_box = keeper_fleet_across_workspaces(5, 4, p="b", root_vaults=3)
    small, big = cost(small_box, "s"), cost(big_box, "b")
    assert small == big, (small, big)
    # Measured 67 (108 at 5 x 4 before, growing with every machine and layer).
    assert big <= 72, big


def test_a_poll_asks_a_persons_computer_only_about_agents_its_owner_can_reach():
    """A fleet's poll asks every machine with a key about every agent. A person's own
    computer serves only what its owner administers or holds a license for, so a pair
    whose owner has no role in the agent's workspace and no license is ruled out before
    the rule is asked (prod's sampled profile: ~11k such pairs a poll, the poll's largest
    pure-CPU cost). Ruling them out changes no answer: the poll is the same with the
    shortcut off."""
    from unittest import mock

    from django.test import Client

    from apps.harness import device_keys
    from apps.harness.routing_serving import ServingFacts
    from apps.passkeys.testing import grant_step_up
    from tests.fixtures.keeper_fleet import keeper_fleet_across_workspaces

    # Everyone a member of the root as well, as on prod: a role in the agent's workspace
    # does not make its admin, so membership alone must not keep a pair.
    box = keeper_fleet_across_workspaces(3, 3, p="r", everyone_in_root=True)
    c = Client()
    c.force_login(box.owner)
    grant_step_up(c)
    url = f"/api/harness/runners/{box.pk}/vault-keeper"
    asked = []
    rule = device_keys._runner_serves_agent

    def spy(runner, agent, facts):
        asked.append((runner, agent))
        return rule(runner, agent, facts)

    with mock.patch.object(device_keys, "_runner_serves_agent", spy):
        fast = c.get(url)
    computers = [(r, a) for r, a in asked if r.kind == Runner.COMPUTER]
    # Each laptop's owner administers (and is licensed for) only their own workspace's agents.
    assert computers and all(a.workspace_id == r.workspace_id for r, a in computers)
    with mock.patch.object(ServingFacts, "owner_may_reach", lambda self, owner_id, agent: True):
        slow = c.get(url)
    assert fast.status_code == slow.status_code == 200
    assert fast.json() == slow.json()


def test_a_roleset_closes_each_set_once_and_answers_the_same():
    from apps.agents import roles

    first = roles.ROLES.close({roles.WRITE})
    assert roles.ROLES.close([roles.WRITE]) is first
    assert first == roles.ROLES._close({roles.WRITE})


def test_a_thumbprint_is_the_sdks_whether_or_not_it_was_asked_before():
    from canopy_sdk.contract import jwk_thumbprint

    from apps.harness import device_keys

    jwk = {"kty": "EC", "crv": "P-256", "x": "f83OJ3D2xF1Bg8vub9tLe1gHMzV76e8Tus9uPHvRVEU",
           "y": "x_FEzRu9m36HLN_tue659LNpXW6pCyStikYjKIWI5a0", "kid": "ignored"}
    assert device_keys.thumbprint(jwk) == device_keys.thumbprint(dict(jwk)) == jwk_thumbprint(jwk)
    with pytest.raises(Exception):
        device_keys.thumbprint({"kty": "EC", "crv": "P-256", "x": "only-x"})


def test_a_poll_reads_runner_flags_once_however_many_vaults_serve_a_box():
    """Every vault attached to a runner asks each attached runner's flags and enrollments
    (its isolation boundary). They are read once for every vault the poll holds: on prod a
    poll read them once per runner per vault (8-9 `runnerflag` reads)."""
    from django.test import Client

    from apps.passkeys.testing import grant_step_up
    from tests.fixtures.keeper_fleet import keeper_fleet_across_workspaces

    def flag_reads(box):
        c = Client()
        c.force_login(box.owner)
        grant_step_up(c)
        with CaptureQueriesContext(connection) as q:
            res = c.get(f"/api/harness/runners/{box.pk}/vault-keeper")
        assert res.status_code == 200, res.content
        return sum('FROM "harness_runnerflag"' in x["sql"] for x in q.captured_queries), len(q)

    one = keeper_fleet_across_workspaces(1, 2, p="f", root_vaults=1, layers_on_box=True)
    four = keeper_fleet_across_workspaces(1, 2, p="g", root_vaults=4, layers_on_box=True)
    (flags_one, n_one), (flags_four, n_four) = flag_reads(one), flag_reads(four)
    assert flags_four == flags_one <= 2, (flags_one, flags_four)
    assert n_four == n_one, (n_one, n_four)
