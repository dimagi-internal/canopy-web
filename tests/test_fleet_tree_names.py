"""Each organisation a fleet serves names it its own way (`RunnerFleetTree.display_name`,
`apps/harness/machine_names.py`).

A fleet serving two trees runs one runner per tree on every machine. The people of the
fleet's own tree see the fleet's name, as before; the people of another tree see that tree's
name (`<workspace>-fleet-<n>`, renamed by the fleet's owner), never the fleet's, which is
another organisation's: in pickers, runner lists, a session's header and move messages.
Runner names and ids, and so routing, do not change.
"""
from __future__ import annotations

import json

import pytest

from apps.canopy_sessions import handoff, session_row
from apps.harness import fleets, machine_names
from apps.harness.models import Runner, RunnerFleetTree
from tests import test_runner_fleet_trees as _trees
from tests.test_runner_fleet_trees import FLEETS, I1, _member

# The multi-tree fixtures, shared with that module (a fleet "dimagi" serving "marshellis" too).
aws, world, two_trees = _trees.aws, _trees.world, _trees.two_trees

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("fresh_cache")]

HOME = "dimagi"          # the fleet's own name (`world`)
SHORT = I1.removeprefix("i-")[:6]


def _names(body) -> str:
    """Every fleet or runner name a response shows a person, in one string."""
    return json.dumps(body)


def _runner_rows(client, ws):
    res = client.get(f"/api/w/{ws}/harness/runners/")
    assert res.status_code == 200, res.content
    return res.json()


def test_a_tree_is_named_for_its_workspace_when_it_is_offered(two_trees):
    w = two_trees
    assert w["tree"].display_name == "marshellis-fleet-1"
    body = w["org"]["browser"].get(f"{FLEETS}{w['fleet'].pk}").json()
    assert [t["name"] for t in body["trees"]] == ["marshellis-fleet-1"]


def test_the_default_name_is_the_first_free_one():
    assert fleets.default_tree_name("acme") == "acme-fleet-1"


def test_the_default_name_counts_past_names_in_use(two_trees):
    w = two_trees
    RunnerFleetTree.objects.filter(pk=w["tree"].pk).update(display_name="acme-fleet-1")
    assert fleets.default_tree_name("acme") == "acme-fleet-2"
    w["fleet"].name = "acme-fleet-2"
    w["fleet"].save(update_fields=["name"])
    assert fleets.default_tree_name("acme") == "acme-fleet-3"


def test_a_member_of_the_other_tree_never_sees_the_fleets_own_name(two_trees):
    w = two_trees
    rows = _runner_rows(w["mo_browser"], "marshellis")
    mine = next(r for r in rows if r["id"] == str(w["m1"].pk))
    assert mine["fleet_name"] == "marshellis-fleet-1"
    assert mine["display_name"] == f"marshellis-fleet-1 · machine {SHORT}"
    assert mine["machine"] == "marshellis-fleet-1"
    shown = [{k: r[k] for k in ("fleet_name", "display_name", "machine")} for r in rows]
    assert HOME not in _names(shown)
    # The runner itself is unchanged: its name is what the box and routing key on.
    assert mine["name"] == w["m1"].name


def test_a_member_of_the_fleets_own_tree_sees_no_change(two_trees):
    w = two_trees
    rows = _runner_rows(w["org"]["browser"], "connect")
    home = next(r for r in rows if r["id"] == str(w["h1"].pk))
    assert home["fleet_name"] == HOME
    assert home["display_name"] == home["name"] == w["h1"].name
    assert home["machine"] == w["h1"].machine_name()
    assert "marshellis-fleet" not in _names(rows)


def test_the_pickers_name_the_fleet_as_the_tree_does(two_trees):
    w = two_trees
    res = w["mo_browser"].get("/api/agents/mara/pinnable-runners")
    assert res.status_code == 200, res.content
    fleet_rows = [r for r in res.json() if r["fleet_id"]]
    assert fleet_rows and {r["fleet_name"] for r in fleet_rows} == {"marshellis-fleet-1"}
    res = w["org"]["browser"].get("/api/agents/echo/pinnable-runners")
    assert {r["fleet_name"] for r in res.json() if r["fleet_id"]} == {HOME}


def test_the_topology_names_the_tree_runner_by_its_tree(two_trees):
    w = two_trees
    body = w["mo_browser"].get("/api/workspaces/marshellis/runner-topology").json()
    row = next(r for r in body["runners"] if r["id"] == str(w["m1"].pk))
    assert row["display_name"] == f"marshellis-fleet-1 · machine {SHORT}"
    assert row["machine"] == "marshellis-fleet-1"
    home = w["org"]["browser"].get("/api/workspaces/connect/runner-topology").json()
    row = next(r for r in home["runners"] if r["id"] == str(w["h1"].pk))
    assert row["display_name"] == w["h1"].name


def test_a_sessions_header_and_move_lines_use_the_trees_name(two_trees):
    w = two_trees
    m1 = Runner.objects.select_related("fleet", "fleet_tree").get(pk=w["m1"].pk)
    h1 = Runner.objects.select_related("fleet", "fleet_tree").get(pk=w["h1"].pk)
    assert session_row._runner_fleet(m1)["name"] == "marshellis-fleet-1"
    assert session_row._runner_fleet(h1)["name"] == HOME
    assert handoff._where(m1, same_fleet=True) == f"a new machine in marshellis-fleet-1 ({SHORT})"
    assert handoff._where(h1, same_fleet=False) == f"{HOME} ({SHORT})"
    assert machine_names.runner_label(m1) == f"marshellis-fleet-1 · machine {SHORT}"
    assert machine_names.runner_label(h1) == f"{HOME} · machine {SHORT}"


def test_the_fleet_named_from_a_workspace(two_trees):
    w = two_trees
    assert fleets.name_for(w["fleet"], "marshellis") == "marshellis-fleet-1"
    assert fleets.name_for(w["fleet"], "connect") == HOME


def _rename(client, tree, name):
    return client.put(f"{FLEETS}trees/{tree.pk}/name", data={"name": name}, content_type="application/json")


def test_the_fleets_owner_renames_it_for_the_tree_and_only_the_name_changes(two_trees):
    w = two_trees
    before = Runner.objects.get(pk=w["m1"].pk).name
    res = _rename(w["org"]["browser"], w["tree"], "marshellis-cloud")
    assert res.status_code == 200, res.content
    assert res.json()["name"] == "marshellis-cloud"
    rows = _runner_rows(w["mo_browser"], "marshellis")
    mine = next(r for r in rows if r["id"] == str(w["m1"].pk))
    assert mine["display_name"] == f"marshellis-cloud · machine {SHORT}"
    assert Runner.objects.get(pk=w["m1"].pk).name == before


def test_only_the_fleets_owner_renames_it(two_trees):
    w = two_trees
    assert _rename(w["mo_browser"], w["tree"], "mine-now").status_code in (403, 404)
    assert _rename(w["cy_browser"], w["tree"], "mine-now").status_code in (403, 404)
    w["tree"].refresh_from_db()
    assert w["tree"].display_name == "marshellis-fleet-1"


@pytest.mark.parametrize("name", [HOME, "Not A Slug", "", "x" * 41])
def test_a_name_that_is_no_slug_or_another_fleets_is_refused(two_trees, name):
    w = two_trees
    assert _rename(w["org"]["browser"], w["tree"], name).status_code == 422
    w["tree"].refresh_from_db()
    assert w["tree"].display_name == "marshellis-fleet-1"


def test_a_tree_row_with_no_name_still_never_reads_as_the_fleet(two_trees):
    w = two_trees
    RunnerFleetTree.objects.filter(pk=w["tree"].pk).update(display_name="")
    m1 = Runner.objects.select_related("fleet", "fleet_tree").get(pk=w["m1"].pk)
    assert HOME not in machine_names.fleet_name(m1)


def test_a_second_member_reads_the_same_name(two_trees, aws):
    w = two_trees
    m2 = _member(w, "i-0fedcba9876543210", w["tree"])
    m2 = Runner.objects.select_related("fleet", "fleet_tree").get(pk=m2.pk)
    assert machine_names.fleet_name(m2) == "marshellis-fleet-1"
