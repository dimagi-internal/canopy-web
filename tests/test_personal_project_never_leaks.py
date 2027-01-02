"""A personal project reaches nobody but its lead and its agents: every GET, walked.

There is no single read helper a route can be made to call, and a route written next
year will not know to ask, so this walks the real OpenAPI schema. It seeds a personal
project and everything that hangs off it, with a sentinel in every text field — written
straight to the database, including rows the services refuse (a share, a check-in, a
vault, an artifact), so a read that trusts the write refusal is caught too — then calls
EVERY GET as a workspace editor and a workspace admin who are not on the project, and
asserts no sentinel and no task key comes back.

A path parameter with no entry in `PATH_VALUES` fails the test: a new route opts in by
saying what to call it with. Add the value that reaches project data if there is one; a
parameter that names nothing about a project gets a value that finds nothing.

The two tests beside the walk keep it honest: the same routes show a twin WORKSPACE
project to the same editor, and the personal project's own lead reads every family of
sentinel. A walk that 404s everywhere would otherwise pass.
"""
from __future__ import annotations

import ast
import itertools
import re

import pytest
from django.contrib import admin
from fastmcp.exceptions import ToolError

from apps.agents.models import (
    AgentProject,
    AgentTask,
    AgentTaskAction,
)
from apps.harness.models import Turn
from apps.mcp import project_gateway
from apps.mcp import projects as mcp_projects
from tests._source import iter_app_sources

pytestmark = [pytest.mark.guard, pytest.mark.django_db]

from tests.fixtures.built_once import built_once
from tests.fixtures.personal_project_world import (
    _REQUIRED_QUERY,
    MARK,
    PUBLIC_MARK,
    S,
    _body,
    _client,
    _get_routes,
    _make_world,
    _query_variants,
    path_values,
)


@built_once
def world() -> dict:
    return _make_world()


def _urls(path: str, op: dict, values: dict, queries: dict):
    """Every (url, the values that went into it) to try for one route."""
    names = re.findall(r"\{([^}]+)\}", path)
    missing = [n for n in names if n not in values]
    assert not missing, (
        f"{path}: no fixture mapping for path parameter(s) {missing}. Add each to `_project_values` if it can reach a "
        f"project's data, else to NOT_ABOUT_A_PROJECT, in tests/test_personal_project_never_leaks.py.")
    params = op.get("parameters", [])
    required = {q["name"]: _REQUIRED_QUERY.get(q["name"], "guard") for q in params if q["in"] == "query" and q.get("required")}
    for combo in itertools.product(*(values[n] for n in names)):
        url = path
        for name, value in zip(names, combo):
            url = url.replace("{%s}" % name, value)
        yield url, {}, list(combo)
        for q in params:
            if q["in"] == "query" and q["name"] in queries and q["name"] not in required:
                for value in queries[q["name"]]:
                    yield url, {**required, q["name"]: value}, [*combo, value]
        if required:
            yield url, required, list(combo)


def _walk(client, w: dict, visit) -> int:
    values, queries, count = path_values(w), _query_variants(w), 0
    for path, op in _get_routes():
        for url, query, echoed in _urls(path, op, values, queries):
            visit(url, query, echoed, client.get(url, query))
            count += 1
    return count


# ---- the walk ----------------------------------------------------------------------


@pytest.mark.parametrize("who", ["editor", "wsadmin"])
def test_every_get_keeps_a_personal_project_from_a_non_reader(world, who):
    keys = [re.escape(t.key) for t in world["tasks"]]
    leaked_key = re.compile(r"(?<![\w-])(?:" + "|".join(keys) + r")(?![\w-])", re.I)
    leaks, statuses, broken = [], {}, []

    def visit(url, query, echoed, resp):
        statuses[resp.status_code] = statuses.get(resp.status_code, 0) + 1
        if resp.status_code >= 500 and resp.status_code != 503:  # 503: a service this box has no config for
            broken.append(url)
        text = _body(resp)
        # A 404 repeats what was asked for; what was asked for is not a leak.
        for value in sorted(echoed + list(query.values()), key=len, reverse=True):
            if value:
                text = text.replace(value, "")
        found = re.findall(MARK + r"[\w.-]*", text, re.I) + leaked_key.findall(text)
        if found:
            leaks.append(f"{url} {query} [{resp.status_code}]: {sorted(set(found))[:4]}")

    total = _walk(_client(world[who]), world, visit)
    assert not leaks, f"{who} read a personal project through:\n" + "\n".join(leaks)
    assert not broken, f"a route that errors cannot be shown not to leak: {sorted(set(broken))}"
    assert total > 500, f"only {total} requests: the walk is not walking"
    assert statuses.get(200, 0) > 100, f"too few answers to mean anything: {statuses}"


def test_the_walk_reaches_a_workspace_project_for_the_same_editor(world):
    """The control: the same person, the same routes, a twin anyone in the workspace reads."""
    client = _client(world["editor"])
    twin, public = world["twin"], world["public_task"]
    for url in ("/api/projects/", "/api/workspace-projects/", f"/api/workspace-projects/guardws/{twin.handle}/",
                "/api/tasks/", f"/api/tasks/{public.key}/", f"/api/agents/{world['lead_agent'].slug}/projects/"):
        resp = client.get(url, {"status": ""} if url == "/api/projects/" else {})
        assert resp.status_code == 200, url
        assert PUBLIC_MARK in _body(resp), url


def test_its_lead_and_its_agents_read_what_the_walk_kept_out(world):
    """Positive control over the routes that serve each family of sentinel."""
    project, tasks = world["project"], world["tasks"]
    addr = f"/api/workspace-projects/guardws/{project.handle}/"
    expected = {
        addr: ["project.name", "project.outcome", "project.notes", "task.lead", "update.body", "draft.body",
               "milestone.name", "skill.description", "project.owner_note"],
        f"{addr}milestones/": ["milestone.description"],
        f"{addr}updates/": ["update.body", "draft.body"],
        f"{addr}services/": ["skill.instructions", "mcp.description"],
        f"{addr}kb/sources": ["kbsource.name"],
        f"{addr}kb/versions": ["kbversion.summary"],
        f"/api/tasks/{tasks[2].key}/": ["task.lead.notes", "action.comment", "task.sub"],
        f"/api/tasks/{tasks[0].key}/": ["why.quote"],
        "/api/tasks/": ["task.lead.next"],
    }
    for who in ("lead", "lead_login"):
        client = _client(world[who])
        for url, fields in expected.items():
            resp = client.get(url)
            assert resp.status_code == 200, (who, url, resp.status_code)
            text = _body(resp)
            for field in fields:
                assert S(field) in text, (who, url, field)
    # The turn's log: only the project's readers, not its agent's admin, who started it.
    hidden = _client(world["wsadmin"]).get(f"/api/harness/turns/{world['turn'].pk}").json()
    assert hidden["prompt"] == ""
    assert _client(world["lead"]).get(f"/api/harness/turns/{world['turn'].pk}").json()["prompt"] == S("turn.prompt")


# ---- the MCP tools, which are not REST routes ---------------------------------------


@pytest.mark.parametrize("who", ["editor", "wsadmin"])
def test_gateway_and_kb_tools_refuse_a_non_reader(world, who, monkeypatch):
    user, project = world[who], world["project"]
    monkeypatch.setattr(project_gateway, "_current_user", lambda: user)
    monkeypatch.setattr(mcp_projects, "_current_user", lambda: user)
    assert mcp_projects.readable_project(user, "guardws", project.handle) is None
    assert project not in project_gateway._openable(user)
    assert MARK not in project_gateway._list_projects("").lower()
    assert project.address not in project_gateway._list_projects(MARK)
    for call in (lambda: project_gateway._open(project.address), lambda: project_gateway._open(project.handle),
                 lambda: project_gateway._skill(project.address, f"{MARK}-skill"),
                 lambda: project_gateway._kb_call(project.address, "kb_info", {}),
                 lambda: mcp_projects._call("guardws", project.handle, "info", {})):
        with pytest.raises(ToolError) as exc:
            call()
        # The refusal says what was asked for, exactly as for a project that is not there.
        assert S("project.name") not in str(exc.value)
    assert mcp_projects._specs("guardws", project.handle) == []


@pytest.mark.parametrize("who", ["lead", "lead_login"])
def test_gateway_opens_it_for_a_reader(world, who, monkeypatch):
    user, project = world[who], world["project"]
    monkeypatch.setattr(project_gateway, "_current_user", lambda: user)
    monkeypatch.setattr(project_gateway, "_call", lambda *a: "a stored knowledge base's info")
    assert mcp_projects.readable_project(user, "guardws", project.handle) == project
    assert S("project.name") in project_gateway._list_projects("")
    assert f"{MARK}-skill" in project_gateway._open(project.address)
    assert S("skill.instructions") in project_gateway._skill(project.address, f"{MARK}-skill")


def test_django_admin_shows_staff_no_more_than_the_api(world):
    """AgentProject has no admin; the board rows and turns that do leave out a personal
    project's, for staff who may not read it."""
    from django.test import RequestFactory

    assert AgentProject not in admin.site._registry
    request = RequestFactory().get("/admin/")
    request.user = world["wsadmin"]
    tasks = admin.site._registry[AgentTask].get_queryset(request)
    assert world["public_task"] in tasks and not (set(world["tasks"]) & set(tasks))
    assert world["action"] not in admin.site._registry[AgentTaskAction].get_queryset(request)
    assert world["turn"] not in admin.site._registry[Turn].get_queryset(request)


# ---- no new query slips past the rule ---------------------------------------------

#: Every `AgentProject.objects` / board `AgentTask.objects` outside a function that asks
#: `project_read_q`/`task_read_q` in the same call chain, and why it may. (file, function).
#: A new entry is a claim that what it reads goes no further than the people who may
#: read the row; if that is not so, filter it instead.
QUERY_ALLOWLIST = {
    ("apps/agents/api_tasks.py", "_with_computer"): "the row its two callers just read through task_or_404, again",
    ("apps/harness/task_computers.py", "put"): "locks the row put_task_on_computer read through task_or_404; _refusal then asks task_read_q for the computer's owner",
    ("apps/harness/task_computers.py", "take_off"): "locks the row take_task_off_computer read through task_or_404",
    ("apps/harness/task_computers.py", "answer"): "locks the task its owner put on that computer; a Start asks task_read_q (_refusal), and the answer says nothing of the task",
    ("apps/workspace_apps/jobs.py", "_vaults"): "resolves the handle an app's job names to its locked vaults; the approver sees the vaults' secret names, and nothing of the project is shown",
    ("apps/brain/knowledge/project.py", "_origins"): "projects every project's record into the graph; each fact rests on the project and is read only by project_read_q (knowledge.visibility), and its name only through read.names",
    ("apps/brain/knowledge/project.py", "check_thing"): "a learner may name only a workspace project of its run's workspaces, never a personal one",
    ("apps/harness/same_work.py", "_held"): "asks which keys the caller's own prompt names are real tasks; the answer repeats a key only from a turn turn_access lets them read",
    ("apps/harness/same_work.py", "_keys_of"):
        "the key of a task a turn already names by its number; never its words",
    ("apps/agents/project_files.py", "_locked"): "re-reads, locked, the project the route already resolved through project_ws_or_404 (may_read_project)",
    # The brain: a link is metadata that confers no read; what a person or agent is shown is decided by the row.
    ("apps/brain/places.py", "_open_to_all"): "only projects everyone in the workspace reads, with their learning; a reader is told a name only through project_read_q (concerns.told)",
    ("apps/brain/places.py", "_kept_closer"): "ids only, to keep what is personal or kept to a project's people off every other project's list; nothing is shown",
    ("apps/brain/concerns.py", "named_in"): "what a run may name from a session it is reading: never a personal project, nor one that keeps its learning to its people; a reader is told a name only through project_read_q (concerns.told)",
    ("apps/brain/concerns.py", "skills_used"): "specialties a session loaded, never a personal one, one kept to its people or another organisation's; a reader is told a name only through project_read_q (concerns.told)",
    ("apps/brain/attention.py", "asked"): "reads only who leads the project a question is about, to compare with the reader; the question itself is shown only from outputs.visible_to and findings.acts_for",
    ("apps/brain/api.py", "_project_of"): "a project of the session's own workspace the person is in; may_read_project on the row decides",
    ("apps/brain/api.py", "_source_out"): "lists only the projects may_read_project says this person may read",
    ("apps/brain/api.py", "declare_session_project"): "an agent's own login in its running turn; a personal project needs may_read_project",
    ("apps/brain/runs.py", "_subject"): "the server names the project of a run and refuses a personal one",
    ("apps/brain/reading.py", "_project_context"): "a judge run is started by the server for a workspace project (runs._subject refuses a personal one); it reads the project's own outcome and open tasks",
    ("apps/brain/emit.py", "_emit_link"): "rules on a workspace project of the source's own workspace and refuses a personal one; metadata only",
    ("apps/brain/learning_reads.py", "area"): "reads only the workspace of the project a run is about, to say where the run reads; nothing of the project is shown",
    ("apps/brain/api_manage.py", "add_learning_target"): "a workspace manager aims a learner at a workspace-visible project of their workspace, never a personal one",
    ("apps/brain/api_admin.py", "_about_project"): "asks may_read_project on the row, and refuses in the words of one that is not there",
    ("apps/brain/to_task.py", "lists_of"): "workspace-visible projects of findings already shown by outputs.visible_to; says only whether one may go on its list",
    ("apps/brain/to_task.py", "taken_back"): "takes learned words off the tasks findings became; shows nothing",
    ("apps/brain/api_project.py", "_project"): "workspace-visible projects only, and asks may_read_project on the row; answers counts and settings",
    ("apps/brain/api_project.py", "set_project_learning_audience"): "writes one setting of the project _project already gated",
    ("apps/brain/elsewhere.py", "is_elsewhere"): "only which workspaces the tasks a session named are in, to stop learning from it; nothing of a task is shown",
    ("apps/brain/reading.py", "projects_read"): "the project a run is about; a learning group's come from groups.projects_of, workspace-visible ones only",
    ("apps/brain/api_groups.py", "_projects"): "workspace-visible projects only, named by someone who may aim a learner at each",
    ("apps/brain/groups.py", "current"): "a group is shown only to people who read every project in it (groups.readable) or manage its workspace; a run reads only its workspace-visible ones (projects_of)",
    ("apps/brain/api_admin.py", "list_project_sessions"): "asks may_read_project on the row before listing anything, and lists only sessions the caller may read",
    ("apps/brain/readers.py", "project_reader_ids"): "computes who reads a session through its projects: a personal project yields only its own readers",
    ("apps/brain/associate.py", "_candidate_projects"): "workspace-visible projects only: a layer never links a personal project, and it reads no project content",
    ("apps/brain/associate.py", "operated"): "resolves the ids a session's canopy calls named to projects, then links only a workspace-visible project of the session's own workspace; nothing is shown",
    ("apps/brain/associate.py", "own_prs"): "other projects of the workspace, only to ask whether one names the same repo; nothing of them is shown or linked",
    ("apps/brain/associate.py", "seed_missing"): "the tick seeds a signature for workspace-visible projects only; it shows nothing",
    ("apps/brain/findings.py", "acts_for"): "asks may_read_project on the row before saying a member may set the status of a project output they already see",
    ("apps/brain/lanes.py", "_projects"): "workspace-visible projects only, whose own sessions a run reads for that project's learning; nothing of a project is shown",
    ("apps/brain/lanes.py", "read_by_every_lane"): "only whether a project's learning is open to its workspace, to keep the rest out of a run; nothing of it is shown",
    ("apps/brain/context.py", "_lanes"): "the names of the workspace-visible projects a run files for (lanes._projects), told to that run as its target's is",
    ("apps/brain/reading.py", "in_place"): "reads only the workspace of the project a run is about, to keep its reads to that workspace; nothing of the project is shown",
    ("apps/brain/sources.py", "drop_foreign_links"): "the ids of the projects of a moved session's new workspace, to delete its links to any other; nothing is shown",
    ("apps/brain/management/commands/brain_validate_links.py", "handle"): "an operator's command, run by hand, naming the project it measures",
    # Gates and writers: the row found is checked by the caller, or the caller already holds it.
    ("apps/agents/services/projects.py", "get_project"): "resolves a name; project_or_404 and _project_ref gate the result",
    ("apps/agents/services/projects.py", "get_workspace_project"): "resolves an address; project_ws_or_404 and _project_ref gate the result",
    ("apps/agents/services/projects.py", "free_handle"): "handles only, to avoid a clash; the -2 suffix is the documented handle oracle",
    ("apps/agents/services/projects.py", "new_project"): "the one constructor of a project row",
    ("apps/agents/services/tasks.py", "_height_below"): "walks ids of a task already gated",
    ("apps/agents/services/tasks.py", "_descendants"): "the subtree of a task already gated, to move it",
    ("apps/agents/services/tasks.py", "create_tasks"): "the writer: an idempotency replay is checked with may_use_project before it is returned",
    ("apps/agents/services/tasks.py", "_ext_id_taken"): "an existence check on the agent's own alias namespace",
    ("apps/agents/services/tasks.py", "get_task"): "resolves a name; check_task_visible and resolve_parent gate the result",
    ("apps/agents/services/tasks.py", "list_tasks"): "machinery: an agent's own rows for its status report, no HTTP reader",
    ("apps/agents/services/task_actions.py", "act"): "re-reads the task the route already gated, for update",
    ("apps/agents/services/recurrence.py", "spawn"): "the writer: locks a template the route gated (or the tick holds); "
                                                     "its instance stays in the template's project",
    ("apps/agents/services/recurrence.py", "spawn_due"): "off-request: the recurrence tick, writes instances and returns a count",
    ("apps/agents/work.py", "task_by_key"): "resolves a key; task_or_404 gates the result",
    ("apps/agents/work.py", "set_settings"): "exists(): whether a prefix is frozen",
    ("apps/agents/work.py", "annotate_projects"): "figures for projects the caller's list already filtered",
    ("apps/agents/work.py", "top_rank"): "a rank, to place a new task",
    ("apps/agents/kb_versions.py", "publish_full"): "locks the project the route already gated",
    ("apps/agents/kb_versions.py", "rollback"): "locks the project the route already gated",
    ("apps/agents/kb_versions.py", "_replicate"): "off-request: the replica worker",
    ("apps/agents/kb_vectors.py", "_background_sync"): "off-request: vectors for one project",
    ("apps/agents/participants.py", "backfill"): "management command: writes participants, returns counts",
    ("apps/agents/proposals.py", "partner_tasks"): "a project's partner rows; callers hold a gated project",
    ("apps/agents/proposals.py", "propose"): "the writer: restricted to workspace projects",
    ("apps/agents/proposals.py", "_after_task_act"): "updates a task the route already gated",
    ("apps/agents/proposals.py", "expire_stale"): "off-request: the sweep, by status",
    ("apps/agents/proposals.py", "expire_stale_tasks"): "off-request: the sweep, by status",
    ("apps/agents/proposals.py", "task_partner_tasks"): "a task's partner rows; callers hold a gated task",
    ("apps/agents/proposals.py", "propose_task"): "the writer, inside a project_or_404'd project",
    ("apps/agents/move.py", "check"): "the move's own refusal; names only what the mover's agent leads",
    ("apps/agents/move.py", "_work"): "the move itself: a workspace-level act, nothing is shown but counts",
    ("apps/agents/move.py", "_project_memberships"): "the move itself, over the agent's own memberships",
    ("apps/agents/management/commands/route_waiting_tasks.py", "handle"): "a management command, run by an operator",
    ("apps/huddles/checkins.py", "proposed_tasks"): "the tasks of a run already gated",
    ("apps/harness/artifact_origin.py", "explicit_project"): "filtered to workspace projects: an artifact never links a personal one",
    ("apps/harness/turn_access.py", "redact"): "reads personal projects to hide them",
    ("apps/harness/schedule_turns.py", "_raise_job_nag"): "off-request: whether a schedule's ask is open",
    ("apps/harness/schedule_turns.py", "resolve_schedule_nags"): "off-request: closes a schedule's own asks",
    ("apps/agent_runs/documents.py", "create_run_doc"): "filtered to workspace projects: a run document never files under a personal one",
    ("apps/contacts/people_api.py", "add_person_fact"): "the writer: refuses a personal project",
    ("apps/runs/aggregate.py", "narrative_signals"): "project_out renders a personal project as None",
    ("apps/dynamic_views/api.py", "connection_share_target"): "filtered to workspace projects",
}

#: `project_learning_q` is `project_read_q` and more: never wider than reading the project.
_READ_RULE = {"project_read_q", "project_learning_q", "task_read_q", "shared_with_q"}


def _board_model_names(tree: ast.Module, rel: str) -> set[str]:
    """Which of AgentProject/AgentTask this module means by the board's. `apps.agent_tasks`
    has an `AgentTask` of its own, and a module importing it means that one."""
    names = {"AgentProject", "AgentTask"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            is_other = (module.endswith("agent_tasks.models") or (rel.startswith("apps/agent_tasks/") and module == "models"))
            if is_other and any(a.name == "AgentTask" for a in node.names):
                names.discard("AgentTask")
    return names


def _query_sites() -> list[tuple[str, str, int]]:
    """(file, enclosing function, line) of every query that does not ask the read rule."""
    out = []
    for src in iter_app_sources(("apps",), mentioning=("AgentProject", "AgentTask")):
        if src.rel.startswith("apps/agent_tasks/") or "/migrations/" in src.rel:
            continue
        names = _board_model_names(src.tree, src.rel)
        for func in ast.walk(src.tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(func):
                if not (isinstance(node, ast.Attribute) and node.attr == "objects"
                        and isinstance(node.value, ast.Name) and node.value.id in names):
                    continue
                asked = {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(func)
                         if isinstance(n, ast.Attribute | ast.Name)}
                if not asked & _READ_RULE:
                    out.append((src.rel, func.name, node.lineno))
    return out


def test_every_board_query_asks_the_read_rule_or_says_why_not():
    sites = _query_sites()
    unexplained = sorted({(f, fn) for f, fn, _ in sites} - set(QUERY_ALLOWLIST))
    assert not unexplained, (
        "An AgentProject/AgentTask query that does not ask `project_read_q`/`task_read_q`:\n"
        + "\n".join(f"  {f}::{fn}" for f, fn in unexplained)
        + "\nFilter it, or (only if what it reads goes no further than the row's readers) add it to QUERY_ALLOWLIST "
          "with the reason.")


def test_the_query_allowlist_stays_honest():
    """A removed query takes its entry with it, and every entry says why."""
    stale = sorted(set(QUERY_ALLOWLIST) - {(f, fn) for f, fn, _ in _query_sites()})
    assert not stale, f"QUERY_ALLOWLIST entries with no such query any more: {stale}"
    assert all(len(reason) > 15 for reason in QUERY_ALLOWLIST.values())

