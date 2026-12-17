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
