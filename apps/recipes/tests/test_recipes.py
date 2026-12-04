"""Recipes: a one-shot prompt, its versions, and its scored runs.

Why: one-off AI work (a colleague's AI-built outreach tracker) is captured as a recipe,
run many times, each run scored and diagnosed, and the prompt revised. People must see
each run on canopy, copy the last one into a fresh or a building-on attempt, share one
by link, and let runs go after sharing — and a recipe scoped to a project or an agent
must never show to someone that project's or agent's list does not let in.
"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import timezone

from apps.agent_runs.models import AgentRun, AgentRunArtifact, AgentRunStep
from apps.agents import roles
from apps.agents.models import Agent, AgentGrant, AgentProject, ProjectMember
from apps.recipes import retention, services
from apps.recipes.models import Recipe, RecipeRun, RecipeVersion
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_workspace

User = get_user_model()
pytestmark = pytest.mark.django_db
URL = "/api/recipes/"


def _user(ws, role, name):
    u = User.objects.create_user(username=name, email=f"{name}@dimagi.com", password="pw")
    if role:
        M.objects.create(workspace=ws, user=u, role=role, **({"scope": {}} if role == M.GUEST else {}))
    return u


def _client(u) -> Client:
    c = Client()
    c.force_login(u)
    return c


def _post(c, url, data):
    return c.post(url, data=json.dumps(data), content_type="application/json")


def _patch(c, url, data):
    return c.patch(url, data=json.dumps(data), content_type="application/json")


@pytest.fixture
def w():
    ws = a_workspace("labs", access_request_domains=[])
    people = {
        "owner": _user(ws, M.OWNER, "olive"),
        "admin": _user(ws, M.ADMIN, "ada"),
        "editor": _user(ws, M.EDITOR, "eddie"),
        "editor2": _user(ws, M.EDITOR, "erin"),
        "viewer": _user(ws, M.VIEWER, "vic"),
        "guest": _user(ws, M.GUEST, "gus"),
        "outsider": _user(None, None, "oscar"),
    }
    login = User.objects.create_user(username="hal-login", email="hal@agents.dimagi.com", password="pw")
    M.objects.create(workspace=ws, user=login, role=M.EDITOR)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=people["owner"], user=login)
    team = AgentProject.objects.create(workspace=ws, handle="outreach", name="Outreach", agent=hal,
                                       owner_user=people["editor"])
    ProjectMember.objects.create(project=team, user=people["editor2"], role="member")
    mine = AgentProject.objects.create(workspace=ws, handle="mine", name="Mine",
                                       visibility=AgentProject.PERSONAL, owner_user=people["editor"])
    return {"ws": ws, "hal": hal, "login": login, "team": team, "mine": mine, **people}


def _recipe(w, slug="rfi-outreach", *, scope="workspace", project=None, agent=None, prompt="Find {{n}} partners."):
    r = Recipe.objects.create(workspace=w["ws"], slug=slug, title="RFI outreach list", access_scope=scope,
                              project=project, agent=agent if agent is not None else w["hal"],
                              created_by=w["editor"])
    services.add_version(r, prompt=prompt, request_template="Can you list {{n}} partners for the RFI?", by=w["editor"])
    return r


def _run(w, recipe, **kw):
    kw.setdefault("version", services.version_named(recipe, "latest"))
    kw.setdefault("agent", w["hal"])
    kw.setdefault("inputs", {"n": 10})
    kw.setdefault("start", RecipeRun.FRESH)
    kw.setdefault("builds_on", [])
    kw.setdefault("request_as_sent", "")
    kw.setdefault("request_as_sent_by", "reconstructed")
    kw.setdefault("delete_after", None)
    kw.setdefault("by", w["editor"])
    return services.start_run(recipe, **kw)


def _today():
    return timezone.now().date().strftime("%Y-%m-%d")


# ---- the model's own rules --------------------------------------------------


class TestModel:
    def test_the_scope_names_its_list_in_the_database(self, w):
        with pytest.raises(IntegrityError), transaction.atomic():
            Recipe.objects.create(workspace=w["ws"], slug="a", title="A", access_scope="project")
        with pytest.raises(IntegrityError), transaction.atomic():
            Recipe.objects.create(workspace=w["ws"], slug="b", title="B", access_scope="agent")
        with pytest.raises(IntegrityError), transaction.atomic():
            Recipe.objects.create(workspace=w["ws"], slug="c", title="C", project=w["team"])

    def test_clean_refuses_a_list_in_another_organisation(self, w):
        other = a_workspace("elsewhere", access_request_domains=[])
        far = AgentProject.objects.create(workspace=other, handle="far", name="Far")
        r = Recipe(workspace=w["ws"], slug="x", title="X", access_scope="project", project=far)
        with pytest.raises(Exception, match="another organisation"):
            r.clean()

    def test_versions_number_from_one_and_never_change(self, w):
        r = _recipe(w)
        v2 = services.add_version(r, prompt="Find {{n}} partners, with emails.", changes="+emails: 4/10 had none")
        assert [v.number for v in r.versions.all()] == [1, 2] and v2.number == 2
        v2.prompt = "rewritten"
        with pytest.raises(ValueError, match="append-only"):
            v2.save()
        assert RecipeVersion.objects.get(pk=v2.pk).prompt.startswith("Find")

    def test_deleting_the_agent_of_an_agent_scoped_recipe_takes_the_recipe(self, w):
        other = Agent.objects.create(slug="eva", name="Eva", workspace=w["ws"])
        scoped = _recipe(w, "scoped", scope="agent", agent=other)
        default_only = _recipe(w, "default-only", agent=other)
        other.delete()
        assert not Recipe.objects.filter(pk=scoped.pk).exists()
        default_only.refresh_from_db()
        assert default_only.agent_id is None


# ---- who may read -----------------------------------------------------------


def _readers(w, recipe) -> set[str]:
    names = ("owner", "admin", "editor", "editor2", "viewer", "guest", "outsider")
    out = set()
    for n in names:
        r = _client(w[n]).get(f"{URL}{recipe.slug}/")
        assert r.status_code in (200, 404), (n, r.status_code, r.content)
        if r.status_code == 200:
            out.add(n)
    return out


class TestReadMatrix:
    def test_workspace_scope_is_its_members_never_a_guest_or_outsider(self, w):
        assert _readers(w, _recipe(w)) == {"owner", "admin", "editor", "editor2", "viewer"}

    def test_project_scope_on_a_personal_project_is_its_lead_only(self, w):
        r = _recipe(w, scope="project", project=w["mine"])
        assert _readers(w, r) == {"editor"}  # no workspace role reads a personal project

    def test_project_scope_on_a_workspace_project_is_its_readers(self, w):
        r = _recipe(w, scope="project", project=w["team"])
        assert _readers(w, r) == {"owner", "admin", "editor", "editor2", "viewer"}

    def test_agent_scope_is_its_access_list(self, w):
        r = _recipe(w, scope="agent")
        # Nobody is let in by being in the workspace: the owner and admins (workspace owners are
        # agent admins) only.
        assert _readers(w, r) == {"owner"}
        AgentGrant.objects.create(agent=w["hal"], kind=AgentGrant.PERSON, user=w["viewer"], role=roles.READ_ONLY)
        assert _readers(w, r) == {"owner", "viewer"}

    def test_an_unreadable_run_is_a_404_like_a_missing_one(self, w):
        r = _recipe(w, scope="project", project=w["mine"])
        run = _run(w, r)
        assert _client(w["editor"]).get(f"{URL}runs/{run.agent_run.ext_id}/").status_code == 200
        for n in ("owner", "viewer", "outsider"):
            assert _client(w[n]).get(f"{URL}runs/{run.agent_run.ext_id}/").status_code == 404
        assert _client(w["editor"]).get(f"{URL}runs/nope-2026-01-01-001/").status_code == 404

    def test_the_list_filters_by_each_recipes_own_list(self, w):
        _recipe(w, "open")
        _recipe(w, "personal", scope="project", project=w["mine"])
        _recipe(w, "agent-only", scope="agent")
        slugs = lambda u: {r["slug"] for r in _client(w[u]).get(URL).json()}  # noqa: E731
        assert slugs("editor") == {"open", "personal"}
        assert slugs("owner") == {"open", "agent-only"}
        assert slugs("viewer") == {"open"}
        assert _client(w["outsider"]).get(URL).json() == []

    def test_the_tenant_url_form_pins_the_workspace(self, w):
        _recipe(w)
        assert _client(w["editor"]).get("/api/w/labs/recipes/rfi-outreach/").status_code == 200
        assert _client(w["outsider"]).get("/api/w/labs/recipes/rfi-outreach/").status_code in (403, 404)

    def test_the_generic_run_routes_ask_the_recipes_rule(self, w):
        r = _recipe(w, scope="project", project=w["mine"])
        run = _run(w, r)
        viewer, lead = _client(w["viewer"]), _client(w["editor"])
        pk = run.agent_run_id
        assert viewer.get(f"/api/agents/hal/runs/{pk}/").status_code == 404
        assert str(pk) not in {x["id"] for x in viewer.get("/api/agents/hal/runs/").json()["items"]}
        assert viewer.get(f"/api/agent-runs/{run.agent_run.ext_id}/").status_code == 404
        assert lead.get(f"/api/agents/hal/runs/{pk}/").status_code == 200
        assert lead.get(f"/api/agent-runs/{run.agent_run.ext_id}/").status_code == 200

    def test_a_recipe_run_is_not_started_or_forked_through_the_generic_routes(self, w):
        run = _run(w, _recipe(w))
        c = _client(w["editor"])
        assert _post(c, "/api/agent-runs/", {"agent": "hal", "kind": "recipe", "subject": "x"}).status_code == 422
        AgentRunStep.objects.create(run=run.agent_run, key="s1")
        r = _post(c, f"/api/agents/hal/runs/{run.agent_run_id}/fork", {"at_step": "s1"})
        assert r.status_code == 409


# ---- who may write ----------------------------------------------------------


class TestWrite:
    def test_create_in_the_named_workspace(self, w):
        c = _client(w["editor"])
        r = _post(c, "/api/w/labs/recipes/", {"slug": "rfi", "title": "RFI", "agent": "hal",
                                           "first_version": {"prompt": "Do it", "request_template": "Please"}})
        assert r.status_code == 201, r.content
        body = r.json()
        assert body["workspace"] == "labs" and body["latest_version"] == 1 and body["may_write"]
        assert _post(c, "/api/w/labs/recipes/", {"slug": "rfi", "title": "again"}).status_code == 409
        assert _post(c, "/api/w/labs/recipes/", {"slug": "runs", "title": "no"}).status_code == 422
        assert _post(_client(w["viewer"]), "/api/w/labs/recipes/", {"slug": "v", "title": "V"}).status_code == 403

    def test_project_scope_writes_follow_the_projects_edit_rule(self, w):
        r = _recipe(w, scope="project", project=w["team"])
        body = {"prompt": "v2", "changes": "tighter"}
        assert _post(_client(w["editor2"]), f"{URL}{r.slug}/versions", body).status_code == 201  # a member
        assert _post(_client(w["editor"]), f"{URL}{r.slug}/versions", body).status_code == 201   # its lead
        assert _post(_client(w["owner"]), f"{URL}{r.slug}/versions", body).status_code == 201    # an editor of its workspace
        assert _post(_client(w["viewer"]), f"{URL}{r.slug}/versions", body).status_code == 403   # views, may not edit

    def test_agent_scope_writes_need_an_editor_of_the_agent(self, w):
        r = _recipe(w, scope="agent")
        url = f"{URL}{r.slug}/versions"
        AgentGrant.objects.create(agent=w["hal"], kind=AgentGrant.PERSON, user=w["editor2"], role=roles.READ_ONLY)
        assert _post(_client(w["editor2"]), url, {"prompt": "x"}).status_code == 403  # views, may not edit
        AgentGrant.objects.filter(user=w["editor2"]).delete()
        AgentGrant.objects.create(agent=w["hal"], kind=AgentGrant.PERSON, user=w["editor2"], role=roles.READ_WRITE)
        assert _post(_client(w["editor2"]), url, {"prompt": "x"}).status_code == 403  # may use it, not edit it
        AgentGrant.objects.filter(user=w["editor2"]).delete()
        AgentGrant.objects.create(agent=w["hal"], kind=AgentGrant.PERSON, user=w["editor2"], role=roles.EDITOR)
        assert _post(_client(w["editor2"]), url, {"prompt": "x"}).status_code == 201
        assert _post(_client(w["owner"]), url, {"prompt": "y"}).status_code == 201

    def test_delete_is_the_creators_or_an_admins(self, w):
        r = _recipe(w)
        run = _run(w, r, by=w["editor"])
        ext = run.agent_run.ext_id
        assert _client(w["editor2"]).delete(f"{URL}runs/{ext}/").status_code == 403
        assert _client(w["admin"]).delete(f"{URL}runs/{ext}/").status_code == 204
        assert not AgentRun.objects.filter(ext_id=ext).exists()
        assert _client(w["editor2"]).delete(f"{URL}{r.slug}/").status_code == 403
        _run(w, r)
        assert _client(w["editor"]).delete(f"{URL}{r.slug}/").status_code == 204
        assert not Recipe.objects.filter(pk=r.pk).exists()
        assert not AgentRun.objects.filter(kind="recipe").exists()

    def test_moving_scope_rechecks_under_the_new_list(self, w):
        r = _recipe(w)
        c = _client(w["owner"])
        resp = _patch(c, f"{URL}{r.slug}/", {"access_scope": "project", "project": "mine"})
        assert resp.status_code == 404  # the owner cannot read the editor's personal project
        resp = _patch(_client(w["editor"]), f"{URL}{r.slug}/", {"access_scope": "project", "project": "labs/mine"})
        assert resp.status_code == 200, resp.content
        assert resp.json()["project"] == "labs/mine"
        assert _client(w["owner"]).get(f"{URL}{r.slug}/").status_code == 404


# ---- runs -------------------------------------------------------------------


class TestRuns:
    def test_create_mints_the_ext_id_and_composes_the_prompt(self, w):
        r = _recipe(w)
        c = _client(w["editor"])
        first = _post(c, f"{URL}{r.slug}/runs/", {"inputs": {"n": 12}})
        second = _post(c, f"{URL}{r.slug}/runs/", {"inputs": {"n": 12}})
        assert first.status_code == 201, first.content
        a, b = first.json(), second.json()
        assert a["ext_id"] == f"rfi-outreach-{_today()}-001" and b["ext_id"] == f"rfi-outreach-{_today()}-002"
        # No person sent a message, so none is made up from the version's template.
        assert a["request_as_sent"] == "" and a["request_as_sent_by"] == "" and a["request_source"] == ""
        assert a["prompt"] == "Find 12 partners." and a["prompt_exact"] is False
        assert a["version"] == 1 and a["agent"] == "hal"
        ar = AgentRun.objects.get(ext_id=a["ext_id"])
        assert (ar.kind, ar.subject) == ("recipe", "rfi-outreach")

    def test_a_viewer_cannot_start_one(self, w):
        r = _recipe(w)
        assert _post(_client(w["viewer"]), f"{URL}{r.slug}/runs/", {}).status_code == 403

    def test_the_running_agent_records_its_run(self, w):
        run = _run(w, _recipe(w))
        ext = run.agent_run.ext_id
        body = {
            "steps": [{"key": "search", "title": "Search", "status": "complete"}],
            "artifacts": [{"step_key": "search", "name": "list", "url": "https://docs.google.com/x"}],
            "verdicts": [{"step_key": "search", "kind": "judge", "score": 7.5, "rationale": "8/10 real"}],
            "units": [{"unit": "kenya", "session_id": "s-1", "skills": [{"name": "ace:rfi-outreach-list", "n": 2}],
                       "note": "two dupes"},
                      {"unit": "nigeria", "skills": [{"name": "ace:rfi-outreach-list"}]}],
            "diagnosis": "Dupes across countries.", "next_change": "Dedupe by domain.",
            "headline": {"found": 10, "real": 8}, "state": {"phase": "done"}, "base_version": 0,
            "status": "complete",
        }
        resp = _patch(_client(w["login"]), f"{URL}runs/{ext}/", body)
        assert resp.status_code == 200, resp.content
        out = resp.json()
        assert out["skills"] == [{"name": "ace:rfi-outreach-list", "n": 3}]
        assert out["run"]["artifacts"][0]["url"] == "https://docs.google.com/x"
        assert out["run"]["verdicts"][0]["score"] == 7.5 and out["state_version"] == 1
        assert out["status"] == "complete"
        stale = _patch(_client(w["login"]), f"{URL}runs/{ext}/", {"state": {}, "base_version": 0})
        assert stale.status_code == 409
        orphan = _patch(_client(w["login"]), f"{URL}runs/{ext}/",
                        {"artifacts": [{"step_key": "nope", "name": "x"}]})
        assert orphan.status_code == 404
        assert _patch(_client(w["viewer"]), f"{URL}runs/{ext}/", {"diagnosis": "x"}).status_code == 403


class TestCopy:
    def _done(self, w, recipe):
        run = _run(w, recipe)
        step = AgentRunStep.objects.create(run=run.agent_run, key="search", status="complete")
        AgentRunArtifact.objects.create(step=step, name="tracker", url="https://sheets.example/first")
        run.diagnosis = "Half the contacts bounced."
        run.next_change = "Verify emails."
        run.save()
        return run

    def test_fresh_carries_nothing_of_earlier_runs(self, w):
        source = self._done(w, _recipe(w))
        resp = _post(_client(w["editor"]), f"{URL}runs/{source.agent_run.ext_id}/copy", {"start": "fresh"})
        assert resp.status_code == 201, resp.content
        out = resp.json()
        assert out["start"] == "fresh" and out["builds_on"] == []
        assert out["forked_from"] == source.agent_run.ext_id
        for leak in ("sheets.example", "bounced", "Verify emails", source.agent_run.ext_id, services.BUILDS_ON_HEADING):
            assert leak not in out["prompt"]
        assert out["prompt"] == "Find 10 partners."

    def test_builds_on_feeds_in_outputs_and_diagnoses(self, w):
        recipe = _recipe(w)
        source = self._done(w, recipe)
        resp = _post(_client(w["editor"]), f"{URL}runs/{source.agent_run.ext_id}/copy",
                     {"start": "builds_on", "inputs": {"n": 20}, "request_as_sent": "Now 20, verified"})
        assert resp.status_code == 201, resp.content
        out = resp.json()
        assert out["builds_on"] == [source.agent_run.ext_id]
        p = out["prompt"]
        assert p.startswith("Find 20 partners.")
        assert services.BUILDS_ON_RULE in p and "https://sheets.example/first" in p and "bounced" in p
        assert out["request_as_sent"] == "Now 20, verified" and out["request_as_sent_by"] == "eddie@dimagi.com"

    def test_builds_on_only_this_recipes_runs(self, w):
        source = self._done(w, _recipe(w))
        other = _run(w, _recipe(w, "other"))
        resp = _post(_client(w["editor"]), f"{URL}runs/{source.agent_run.ext_id}/copy",
                     {"start": "builds_on", "builds_on": [other.agent_run.ext_id]})
        assert resp.status_code == 404

    def test_dispatch_queues_a_turn_under_the_turn_gates(self, w, monkeypatch):
        from apps.harness import clis
        from apps.harness.models import Turn

        monkeypatch.setattr(clis, "refusal", lambda agent, cli: None)
        AgentGrant.objects.create(agent=w["hal"], kind=AgentGrant.PERSON, user=w["owner"], role=roles.EDITOR)
        source = self._done(w, _recipe(w))
        resp = _post(_client(w["owner"]), f"{URL}runs/{source.agent_run.ext_id}/copy",
                     {"start": "fresh", "dispatch": True})
        assert resp.status_code == 201, resp.content
        turn = Turn.objects.get(pk=resp.json()["turn_id"])
        assert turn.origin_ref["recipe_run"] == resp.json()["ext_id"]
        assert "recipes_run_update" in turn.prompt and "sheets.example" not in turn.prompt
        # What the turn was told is recorded as the run's exact prompt.
        assert resp.json()["prompt"] == turn.prompt and resp.json()["prompt_exact"] is True


# ---- what was sent, titles, where a recipe stands, metrics ------------------


class TestWhatWasSent:
    def test_create_records_the_message_its_source_and_the_exact_prompt(self, w):
        r = _recipe(w)
        resp = _post(_client(w["editor"]), f"{URL}{r.slug}/runs/", {
            "request_as_sent": "can you do Benin + Liberia?", "request_as_sent_by": "Lilianna",
            "request_source": "Slack DM to ACE, 3 Dec 2026", "prompt": "EXACT text sent to the agent",
            "title": "Benin and Liberia, blind",
        })
        assert resp.status_code == 201, resp.content
        out = resp.json()
        assert out["request_as_sent"] == "can you do Benin + Liberia?" and out["request_as_sent_by"] == "Lilianna"
        assert out["request_source"] == "Slack DM to ACE, 3 Dec 2026"
        assert out["prompt"] == "EXACT text sent to the agent" and out["prompt_exact"] is True
        assert out["title"] == "Benin and Liberia, blind"
        assert AgentRun.objects.get(ext_id=out["ext_id"]).label == "Benin and Liberia, blind"

    def test_update_sets_the_exact_prompt_source_title_and_unit_prompts(self, w):
        run = _run(w, _recipe(w))
        ext = run.agent_run.ext_id
        assert _client(w["editor"]).get(f"{URL}runs/{ext}/").json()["prompt_exact"] is False
        resp = _patch(_client(w["login"]), f"{URL}runs/{ext}/", {
            "prompt": "what the orchestrator sent", "request_source": "Email to ACE, 2 Dec 2026",
            "request_as_sent": "Please redo Benin", "title": "Benin redo",
            "units": [{"unit": "Benin", "prompt": "Benin's exact prompt"}],
        })
        assert resp.status_code == 200, resp.content
        out = resp.json()
        assert out["prompt"] == "what the orchestrator sent" and out["prompt_exact"] is True
        assert out["request_source"] == "Email to ACE, 2 Dec 2026" and out["request_as_sent"] == "Please redo Benin"
        assert out["title"] == "Benin redo" and out["units"][0]["prompt"] == "Benin's exact prompt"
        listed = _client(w["editor"]).get(f"{URL}{run.recipe.slug}/runs/").json()[0]
        assert listed["title"] == "Benin redo" and listed["request_source"] == "Email to ACE, 2 Dec 2026"

    def test_a_cleared_title_falls_back_to_none_of_its_own(self, w):
        run = _run(w, _recipe(w), title="Named")
        ext = run.agent_run.ext_id
        assert _client(w["editor"]).get(f"{URL}runs/{ext}/").json()["title"] == "Named"
        out = _patch(_client(w["editor"]), f"{URL}runs/{ext}/", {"title": ""}).json()
        assert out["title"] == ""
        # The generic run pages still read the recipe's title as the label.
        assert AgentRun.objects.get(ext_id=ext).label == "RFI outreach list"

    def test_a_copy_takes_its_title_and_composes_its_prompt(self, w):
        source = _run(w, _recipe(w), request_as_sent="list partners", request_source="Slack, 1 Dec",
                      prompt="exact one")
        resp = _post(_client(w["editor"]), f"{URL}runs/{source.agent_run.ext_id}/copy",
                     {"start": "fresh", "title": "Second try"})
        assert resp.status_code == 201, resp.content
        out = resp.json()
        assert out["title"] == "Second try" and out["prompt"] == "Find 10 partners." and out["prompt_exact"] is False
        assert out["request_as_sent"] == "list partners" and out["request_source"] == "Slack, 1 Dec"
        edited = _post(_client(w["editor"]), f"{URL}runs/{source.agent_run.ext_id}/copy",
                       {"start": "fresh", "request_as_sent": "my own words"}).json()
        assert edited["request_source"] == ""

    def test_a_shared_run_carries_its_title_source_and_the_recipes_metrics(self, w):
        recipe = _recipe(w)
        recipe.metrics = [{"key": "recall", "label": "Recall", "format": "percent"}]
        recipe.save()
        run = _run(w, recipe, title="Blind v3", request_as_sent="go", request_source="Slack DM, 3 Dec")
        token = _post(_client(w["editor"]), f"{URL}runs/{run.agent_run.ext_id}/share", {}).json()["share_token"]
        out = Client().get(f"{URL}shared/{token}/?ws=labs").json()
        assert out["title"] == "Blind v3" and out["request_source"] == "Slack DM, 3 Dec"
        assert out["metrics"] == [{"key": "recall", "label": "Recall", "format": "percent"}]


class TestRecipeFields:
    def test_standing_is_set_and_returned(self, w):
        r = _recipe(w)
        resp = _patch(_client(w["editor"]), f"{URL}{r.slug}/", {"standing": "v3 ran on 12 countries."})
        assert resp.status_code == 200, resp.content
        assert resp.json()["standing"] == "v3 ran on 12 countries."
        assert _client(w["viewer"]).get(URL).json()[0]["standing"] == "v3 ran on 12 countries."

    def test_metrics_carry_labels_formats_and_hints_and_keep_other_keys(self, w):
        r = _recipe(w)
        metrics = [{"key": "recall", "label": "Recall", "format": "percent", "hint": "share found",
                    "higher_is_better": True, "question": "Did it find them?", "tool": "recipe-eval"},
                   "rows"]
        resp = _patch(_client(w["editor"]), f"{URL}{r.slug}/", {"metrics": metrics})
        assert resp.status_code == 200, resp.content
        assert resp.json()["metrics"] == metrics

    @pytest.mark.parametrize("bad", [
        [{"key": "recall", "format": "ratio"}],
        [{"label": "no key"}],
        [{"key": "x", "higher_is_better": "yes"}],
        [3],
    ])
    def test_a_malformed_metric_is_refused(self, w, bad):
        r = _recipe(w)
        assert _patch(_client(w["editor"]), f"{URL}{r.slug}/", {"metrics": bad}).status_code == 422

    def test_the_last_run_carries_its_title_and_version(self, w):
        r = _recipe(w)
        _run(w, r, title="First look")
        last = _client(w["editor"]).get(URL).json()[0]["last_run"]
        assert last["title"] == "First look" and last["version"] == 1


# ---- sharing and retention --------------------------------------------------


class TestShare:
    def test_a_token_reads_one_run_never_its_session_or_state(self, w):
        recipe = _recipe(w, scope="project", project=w["mine"])
        run = _run(w, recipe)
        other = _run(w, recipe)
        run.units = [{"unit": "kenya", "session_id": "secret-session", "skills": [{"name": "s", "n": 1}], "note": "",
                      "prompt": "unit-prompt-words"}]
        run.save()
        run.agent_run.state = {"private": "state-words"}
        run.agent_run.save()
        resp = _post(_client(w["editor"]), f"{URL}runs/{run.agent_run.ext_id}/share", {})
        assert resp.status_code == 200, resp.content
        token = resp.json()["share_token"]
        anon = Client().get(f"{URL}shared/{token}/?ws=labs")
        assert anon.status_code == 200, anon.content
        body = anon.content.decode()
        assert run.agent_run.ext_id in body and other.agent_run.ext_id not in body
        for hidden in ("secret-session", "state-words", "Find 10", "unit-prompt-words"):
            assert hidden not in body
        assert Client().get(f"{URL}shared/{token}/?ws=elsewhere").status_code == 404
        assert Client().get(f"{URL}shared/not-the-token/").status_code == 404
        # The token opens nothing else.
        assert Client().get(f"{URL}runs/{run.agent_run.ext_id}/?t={token}").status_code == 401
        _post(_client(w["editor"]), f"{URL}runs/{run.agent_run.ext_id}/share", {"action": "revoke"})
        assert Client().get(f"{URL}shared/{token}/").status_code == 404

    def test_only_a_writer_shares(self, w):
        run = _run(w, _recipe(w))
        assert _post(_client(w["viewer"]), f"{URL}runs/{run.agent_run.ext_id}/share", {}).status_code == 403


class TestRetention:
    def test_the_sweep_deletes_runs_past_delete_after(self, w):
        recipe = _recipe(w)
        recipe.default_retention_days = 7
        recipe.save()
        gone = _run(w, recipe, delete_after=timezone.now() - dt.timedelta(minutes=1))
        kept = _run(w, recipe)
        assert kept.delete_after > timezone.now()
        assert retention.sweep(dry_run=True) == [gone.agent_run.ext_id]
        assert AgentRun.objects.filter(pk=gone.agent_run_id).exists()
        call_command("recipe_run_sweep")
        assert not RecipeRun.objects.filter(pk=gone.pk).exists()
        assert not AgentRun.objects.filter(pk=gone.agent_run_id).exists()
        assert RecipeRun.objects.filter(pk=kept.pk).exists()


# ---- what a page needs to draw: permissions and run tallies ------------------


class TestPagePayload:
    """The recipe pages draw "Run again", "Share" and "Delete" only where the API says the
    viewer may, and the list shows each recipe's run count and newest run."""

    def test_a_run_says_whether_the_viewer_may_write_or_delete_it(self, w):
        run = _run(w, _recipe(w))
        ext = run.agent_run.ext_id
        creator = _client(w["editor"]).get(f"{URL}runs/{ext}/").json()
        assert (creator["may_write"], creator["may_delete"]) == (True, True)
        other_editor = _client(w["editor2"]).get(f"{URL}runs/{ext}/").json()
        assert (other_editor["may_write"], other_editor["may_delete"]) == (True, False)
        admin = _client(w["admin"]).get(f"{URL}runs/{ext}/").json()
        assert admin["may_delete"] is True
        viewer = _client(w["viewer"]).get(f"{URL}runs/{ext}/").json()
        assert (viewer["may_write"], viewer["may_delete"]) == (False, False)

    def test_a_recipe_says_whether_the_viewer_may_delete_it(self, w):
        _recipe(w)
        assert _client(w["editor"]).get(f"{URL}rfi-outreach/").json()["may_delete"] is True
        assert _client(w["editor2"]).get(f"{URL}rfi-outreach/").json()["may_delete"] is False
        assert _client(w["viewer"]).get(f"{URL}rfi-outreach/").json()["may_delete"] is False

    def test_the_list_carries_each_recipes_run_count_and_newest_run(self, w):
        recipe = _recipe(w)
        _recipe(w, slug="quiet")
        _run(w, recipe)
        newest = _run(w, recipe)
        newest.headline = {"partners": 12}
        newest.save()
        rows = {r["slug"]: r for r in _client(w["viewer"]).get(URL).json()}
        assert rows["rfi-outreach"]["run_count"] == 2
        assert rows["rfi-outreach"]["last_run"]["ext_id"] == newest.agent_run.ext_id
        assert rows["rfi-outreach"]["last_run"]["headline"] == {"partners": 12}
        assert rows["quiet"]["run_count"] == 0 and rows["quiet"]["last_run"] is None
        detail = _client(w["viewer"]).get(f"{URL}rfi-outreach/").json()
        assert detail["run_count"] == 2 and detail["last_run"]["ext_id"] == newest.agent_run.ext_id

    def test_a_run_row_carries_one_line_of_its_diagnosis(self, w):
        recipe = _recipe(w)
        run = _run(w, recipe)
        run.diagnosis = "\n  hit the search cap on applicants\nsecond line"
        run.next_change = "harvest member lists"
        run.save()
        quiet = _run(w, recipe)
        quiet.next_change = "x" * 300
        quiet.save()
        rows = {r["ext_id"]: r for r in _client(w["viewer"]).get(f"{URL}rfi-outreach/runs/").json()}
        assert rows[run.agent_run.ext_id]["summary_line"] == "hit the search cap on applicants"
        assert len(rows[quiet.agent_run.ext_id]["summary_line"]) == 200

    def test_a_share_names_the_page_a_person_opens(self, w):
        run = _run(w, _recipe(w))
        out = _post(_client(w["editor"]), f"{URL}runs/{run.agent_run.ext_id}/share", {}).json()
        assert out["page_url"].endswith(f"/w/labs/recipe-share/{out['share_token']}")
