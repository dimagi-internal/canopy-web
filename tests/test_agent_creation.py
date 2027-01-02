"""Creating an agent from the browser: check the repo, push the factory's scaffold, register.

GitHub is faked at the `requests` boundary, answering the way GitHub does for an EMPTY
repository — which is the part that is easy to get wrong: the Git Data API refuses an
empty repo (409), so the first commit has to come from the Contents API.

What is pinned:
- every file is the factory's, with its executable bit — nothing is a second copy;
- a repo canopy cannot see, or one with someone else's commits, is refused with a link
  to fix it, never pushed into;
- running it again adopts the agent's own scaffold instead of failing (retry-safe);
- the same gate as registering: a viewer cannot, a non-member gets a 404, a taken slug
  is refused;
- registering through the ordinary upsert makes the creator the owner — on create only;
- the setup checklist reads the system's own checks.
"""
from __future__ import annotations

import base64
import json
from datetime import timedelta
from unittest import mock

import pytest
from canopy_agent_factory import templates
from django.test import Client
from django.utils import timezone

from apps.agents import creation
from apps.agents.models import Agent, AgentBootstrapReport, AgentCredential, AgentSkill
from apps.agents.setup import scaffold_skill_names, setup_steps
from apps.harness.models import Runner, RunnerAssignment
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_member, a_workspace
from apps.harness.testing import enrolled
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

REPO = "olive/scout"


class FakeGitHub:
    """One GitHub account's repos. `repos[name] = None` means canopy cannot see it."""

    def __init__(self, **repos):
        self.repos = {name: (state if state is None else {"files": {}, "modes": {}, **state})
                      for name, state in repos.items()}
        self.writes: list[str] = []
        self.commits: list[dict] = []

    def _resp(self, status, body=None):
        r = mock.Mock(status_code=status, ok=200 <= status < 300, text=json.dumps(body or {}))
        r.json.return_value = body if body is not None else {}
        r.raise_for_status.return_value = None
        return r

    def _repo(self, url):
        tail = url.split("/repos/", 1)[1]
        name = "/".join(tail.split("/")[:2])
        return name, self.repos.get(name), "/".join(tail.split("/")[2:])

    def get(self, url, headers=None, **_):
        if headers and headers.get("Authorization") != "Bearer github_pat_olive":
            return self._resp(401)
        if url.endswith("/user"):
            r = self._resp(200, {"login": "olive", "id": 7, "name": "Olive Owner"})
            r.headers = {}
            return r
        name, repo, rest = self._repo(url)
        if repo is None:
            return self._resp(404)
        if rest == "":
            return self._resp(200, {"default_branch": "main"})
        if rest.startswith("commits"):
            if not repo["files"]:
                return self._resp(409, {"message": "Git Repository is empty."})
            return self._resp(200, [{"sha": "h1", "commit": {"tree": {"sha": "t0"}}}])
        if rest.startswith("git/trees/t0"):
            return self._resp(200, {"tree": [{"path": p, "type": "blob"} for p in repo["files"]]})
        path = rest.removeprefix("contents/")
        if path in repo["files"]:
            return self._resp(200, {"content": base64.b64encode(repo["files"][path].encode()).decode()})
        return self._resp(404)

    def request(self, method, url, json=None, **_):
        name, repo, rest = self._repo(url)
        self.writes.append(f"{method} {rest}")
        if rest.startswith("contents/"):
            assert not repo["files"], "the Contents API first commit is only for an empty repo"
            repo["files"][rest.removeprefix("contents/")] = base64.b64decode(json["content"]).decode()
            return self._resp(201, {"commit": {"sha": "c1", "tree": {"sha": "t1"}}})
        if rest == "git/trees":
            assert repo["files"], "the Git Data API refuses an empty repository"
            self._tree = json["tree"]
            return self._resp(201, {"sha": "t2"})
        if rest == "git/commits":
            self.commits.append(json)
            return self._resp(201, {"sha": "c2"})
        if rest == "git/refs/heads/main":
            for entry in self._tree:
                repo["files"][entry["path"]] = entry["content"]
                repo["modes"][entry["path"]] = entry["mode"]
            return self._resp(200, {})
        raise AssertionError(f"unexpected {method} {url}")


@built_once
def ws():
    return a_workspace("scouts")


@built_once
def editor(ws):
    user = a_member(ws, email="olive@dimagi.com", role=WorkspaceMembership.EDITOR)
    user.first_name, user.last_name = "Olive", "Owner"
    user.save()
    return user


def _github(fake):
    return mock.patch.multiple(creation.requests, get=fake.get, request=fake.request)


def _scaffold(client, **over):
    body = {"workspace": "scouts", "slug": "scout", "name": "Scout", "repo": REPO,
            "mandate": "Find good first issues for new contributors.", "mailbox": "scout@example.org",
            "token": "github_pat_olive"}
    body.update(over)
    return client.post("/api/agents/scaffold", body, content_type="application/json")


# ---- the push ------------------------------------------------------------------

def test_an_empty_repo_gets_exactly_the_factorys_scaffold(editor):
    fake = FakeGitHub(**{REPO: {}})
    with _github(fake):
        resp = _scaffold(_client(editor))
    assert resp.status_code == 201, resp.content
    body = resp.json()
    assert body == {"repo": REPO, "repo_url": f"https://github.com/{REPO}", "repo_ref": "main",
                    "adopted": False, "files": len(templates())}
    files = fake.repos[REPO]["files"]
    assert set(files) == {p.replace("{{AGENT_SLUG}}", "scout") for p in templates()}
    assert json.loads(files[".claude-plugin/plugin.json"])["name"] == "scout"
    # The creator, not the factory's default author, is on the scaffold.
    assert "Olive Owner" in files[".claude-plugin/plugin.json"]
    # Runners install the agent's plugin only from its marketplace manifest.
    assert json.loads(files[".claude-plugin/marketplace.json"])["plugins"][0]["source"] == "./"
    modes = fake.repos[REPO]["modes"]
    assert modes["scripts/bump-plugin-version.py"] == "100755"
    assert modes["bin/scout-email"] == "100755"
    assert modes["persona.md"] == "100644"


def test_a_google_account_is_stamped_into_the_repos_agent_json(editor):
    fake = FakeGitHub(**{REPO: {}})
    with _github(fake):
        resp = _scaffold(_client(editor), mailbox="scout@dimagi.ai",
                         google_account="scout@dimagi-ai.com")
    assert resp.status_code == 201, resp.content
    agent_json = json.loads(fake.repos[REPO]["files"]["config/agent.json"])
    assert agent_json["email"] == "scout@dimagi.ai"
    assert agent_json["google_account"] == "scout@dimagi-ai.com"


def test_running_it_again_adopts_the_scaffold_it_already_pushed(editor):
    fake = FakeGitHub(**{REPO: {}})
    with _github(fake):
        _scaffold(_client(editor))
        fake.writes.clear()
        again = _scaffold(_client(editor))
    assert again.status_code == 201
    assert again.json()["adopted"] is True
    assert fake.writes == []


def test_a_repo_the_token_cannot_see_is_refused_and_says_why(editor):
    with _github(FakeGitHub(**{REPO: None})):
        resp = _scaffold(_client(editor))
    assert resp.status_code == 409
    assert "token cannot see olive/scout" in resp.json()["title"]


def test_a_rejected_token_is_a_422_not_a_push(editor):
    fake = FakeGitHub(**{REPO: {}})
    with _github(fake):
        resp = _scaffold(_client(editor), token="github_pat_wrong")
    assert resp.status_code == 422
    assert fake.writes == []


def test_a_repo_that_is_not_an_agent_is_never_written_into(editor):
    fake = FakeGitHub(**{REPO: {"files": {"README.md": "# mine", "src/app.py": "print(1)"}}})
    with _github(fake):
        resp = _scaffold(_client(editor))
    assert resp.status_code == 409
    assert "not an agent repository" in resp.json()["title"]
    assert fake.writes == []


def test_a_repo_made_with_a_readme_is_filled_in_and_keeps_its_readme(editor):
    """Ticking GitHub's "Add a README" is the commonest way a repo stops being empty."""
    fake = FakeGitHub(**{REPO: {"files": {"README.md": "# Scout, by Olive"}}})
    with _github(fake):
        resp = _scaffold(_client(editor))
    assert resp.status_code == 201, resp.content
    files = fake.repos[REPO]["files"]
    assert files["README.md"] == "# Scout, by Olive"
    assert set(files) == {p.replace("{{AGENT_SLUG}}", "scout") for p in templates()}
    assert resp.json()["files"] == len(templates()) - 1
    # One commit on top of what was there; the Contents API is only for empty repos.
    assert [c["parents"] for c in fake.commits] == [["h1"]]
    assert not any(w.startswith("PUT contents/") for w in fake.writes)


def test_an_earlier_attempt_is_completed_and_nothing_it_wrote_is_overwritten(editor):
    """Someone ran /canopy:create-agent (or this page) before and stopped partway, or
    already wrote a persona: only the missing template files are added."""
    earlier = {".claude-plugin/plugin.json": json.dumps({"name": "scout"}),
               "persona.md": "Scout is curious and terse.", "skills/find-issues/SKILL.md": "x"}
    fake = FakeGitHub(**{REPO: {"files": dict(earlier)}})
    c = _client(editor)
    with _github(fake):
        check = c.post("/api/agents/scaffold/check", {"workspace": "scouts", "slug": "scout",
                                                      "repo": REPO, "token": "github_pat_olive"},
                       content_type="application/json").json()
        resp = _scaffold(c)
    assert check["state"] == "update"
    assert check["files_to_add"] == len(templates()) - 2
    assert resp.status_code == 201, resp.content
    files = fake.repos[REPO]["files"]
    for path, text in earlier.items():
        assert files[path] == text  # kept exactly
    assert ".claude-plugin/marketplace.json" in files
    assert fake.repos[REPO]["modes"]["bin/scout-email"] == "100755"


def test_another_agents_repo_is_refused_and_names_its_slug(editor):
    fake = FakeGitHub(**{REPO: {"files": {".claude-plugin/plugin.json": json.dumps({"name": "ranger"})}}})
    c = _client(editor)
    with _github(fake):
        check = c.post("/api/agents/scaffold/check", {"workspace": "scouts", "slug": "scout",
                                                      "repo": REPO, "token": "github_pat_olive"},
                       content_type="application/json").json()
        resp = _scaffold(c)
    assert (check["state"], check["suggested_slug"]) == ("name_mismatch", "ranger")
    assert resp.status_code == 409
    assert fake.writes == []


def test_the_check_reports_each_state_without_writing(editor):
    fake = FakeGitHub(**{REPO: {}, "olive/other": None})
    c = _client(editor)

    def check(repo, token="github_pat_olive"):
        return c.post("/api/agents/scaffold/check", {"workspace": "scouts", "slug": "scout",
                                                     "repo": repo, "token": token},
                      content_type="application/json").json()

    with _github(fake):
        ready = check(REPO)
        missing = check("https://github.com/olive/other.git")
        no_token = check(REPO, token="")
    assert (ready["state"], ready["login"]) == ("ready", "olive")
    assert missing["state"] == "missing"
    assert missing["new_repo_url"].startswith("https://github.com/new?owner=olive&name=other")
    # The links come back before there is a token, so the page can offer them first.
    assert no_token["state"] == "no_token"
    assert no_token["token_url"].startswith("https://github.com/settings/personal-access-tokens/new?")
    assert "target_name=olive" in no_token["token_url"]
    assert fake.writes == []


# ---- who may ---------------------------------------------------------------------

def test_a_viewer_cannot_and_a_non_member_cannot_tell_the_workspace_exists(ws):
    viewer = a_member(ws, email="v@dimagi.com", role=WorkspaceMembership.VIEWER)
    outsider = a_member(a_workspace("elsewhere"), email="o@dimagi.com")
    with _github(FakeGitHub(**{REPO: {}})):
        assert _scaffold(_client(viewer)).status_code == 403
        assert _scaffold(_client(outsider)).status_code == 404


def test_a_taken_or_reserved_slug_is_refused(editor, ws):
    Agent.objects.create(slug="scout", name="Other", workspace=a_workspace("elsewhere"))
    with _github(FakeGitHub(**{REPO: {}})):
        assert _scaffold(_client(editor)).status_code == 409
        assert _scaffold(_client(editor), slug="new").status_code == 422
        assert _scaffold(_client(editor), slug="Not A Slug!").status_code == 422


# ---- registering ------------------------------------------------------------------

def test_registering_makes_the_creator_the_owner_on_create_only(editor, ws):
    c = _client(editor)
    resp = c.post("/api/agents/", {"slug": "scout", "name": "Scout", "workspace": "scouts",
                                   "repo_url": f"https://github.com/{REPO}", "repo_ref": "main"},
                  content_type="application/json")
    assert resp.status_code == 201, resp.content
    assert Agent.objects.get(slug="scout").owner == editor

    other = a_member(ws, email="w@dimagi.com", role=WorkspaceMembership.OWNER)
    _client(other).post("/api/agents/", {"slug": "scout", "name": "Scout 2"},
                        content_type="application/json")
    assert Agent.objects.get(slug="scout").owner == editor


# ---- the checklist -----------------------------------------------------------------

def _agent(ws, owner, **over):
    return Agent.objects.create(slug="scout", name="Scout", workspace=ws, owner=owner,
                                repo_url=f"https://github.com/{REPO}", email="scout@example.org", **over)


def _status(agent):
    return {s["key"]: s["status"] for s in setup_steps(agent)}


def test_a_new_agent_has_everything_but_its_repo_left_to_do(editor, ws):
    steps = setup_steps(_agent(ws, editor))
    assert [s["key"] for s in steps] == ["repo", "github", "vault", "canopy_login", "mailbox", "runner",
                                         "job", "first_turn"]
    assert {s["key"]: s["status"] for s in steps} == {
        "repo": "done", "github": "todo", "mailbox": "todo", "canopy_login": "todo",
        # Nobody can open its vault yet (no vault key, no approved machine), so no secret
        # can be stored, Google's included.
        "vault": "todo",
        "runner": "todo", "job": "todo", "first_turn": "todo"}
    job = next(s for s in steps if s["key"] == "job")
    assert job["where"] == "claude-code"
    assert next(s for s in steps if s["key"] == "github")["action"] == "Add a GitHub token"
    # Where the prompt box actually is.
    assert next(s for s in steps if s["key"] == "first_turn")["href"].endswith("/agents/scout/tasks")
    assert job["command"].startswith(
        f"git clone https://github.com/{REPO} ~/emdash-projects/scout && cd ~/emdash-projects/scout && claude ")


def test_a_turn_through_its_chat_counts_as_its_first_turn(editor, ws):
    """An email or Slack turn carries the agent on its session, not on itself — and
    it is still the agent's turn (`agent_turns_q`, what its Turns page lists)."""
    from apps.canopy_sessions.models import Session
    from apps.harness.models import Turn

    agent = _agent(ws, editor)
    assert _status(agent)["first_turn"] == "todo"
    session = Session.objects.create(workspace=ws, agent=agent, title="mail")
    Turn.objects.create(chat_session=session, agent=None, origin=Turn.ORIGIN_EMAIL, status=Turn.DONE,
                        prompt="hi", idempotency_key="mail-1")
    assert _status(agent)["first_turn"] == "done"


def test_no_mailbox_is_optional_not_missing(editor, ws):
    agent = _agent(ws, editor)
    agent.email = ""
    assert _status(agent)["mailbox"] == "optional"


def test_a_mailbox_a_box_has_proved_is_done_without_a_stored_token(editor, ws):
    """Tokens minted by a laptop `gog login` live in the vault, not here; the box that runs
    the turns is the one that knows the mailbox works (`turn_ready`)."""
    agent = _agent(ws, editor)
    AgentBootstrapReport.objects.create(agent=agent, runner_name="cloud-ec2-2", turn_ready=False)
    assert _status(agent)["mailbox"] == "todo"
    AgentBootstrapReport.objects.filter(agent=agent).update(turn_ready=True)
    mailbox = next(s for s in setup_steps(agent) if s["key"] == "mailbox")
    assert mailbox["status"] == "done" and "cloud-ec2-2 reads it for turns" in mailbox["detail"]


def test_a_box_that_cannot_read_the_mailbox_outranks_the_stored_token(editor, ws):
    """canopy-web holds a gog-token, the box reports it could not find one, and the
    checklist must not read "done" off the stored token. The box is the answer."""
    agent = _agent(ws, editor)
    AgentCredential.objects.create(agent=agent, name="gog-token", value_zk="zk1:t")
    assert _status(agent)["mailbox"] == "done"
    AgentBootstrapReport.objects.create(
        agent=agent, runner_name="cloud-ec2-2", mailbox_ok=False,
        detail="token: no gog token in the vault nor canopy-web; client creds missing")
    mailbox = next(s for s in setup_steps(agent) if s["key"] == "mailbox")
    assert mailbox["status"] == "todo"
    assert mailbox["detail"].startswith("cloud-ec2-2 cannot read scout@example.org: token: no gog token")
    assert "client creds" not in mailbox["detail"]


def test_a_machine_that_could_not_try_the_mailbox_yet_does_not_say_it_is_broken(editor, ws):
    """A fleet machine gets the sign-in before the agent's first turn there brings its code, and cannot try it until
    then. The checklist told people to connect a working mailbox again."""
    agent = _agent(ws, editor)
    AgentCredential.objects.create(agent=agent, name="gog-token", value_zk="zk1:t")
    not_tried = "verify: no .claude-plugin/plugin.json in /home/x/agents/scout \u2014 run this from an agent repo root"

    def says(runner_name, **report):
        AgentBootstrapReport.objects.update_or_create(agent=agent, runner_name=runner_name, defaults=report)
        return next(s for s in setup_steps(agent) if s["key"] == "mailbox")

    step = says("fleet-1", detail=f"token: mapped scout@example.org -> canopy; {not_tried}", gog_client="canopy",
                client_creds_ok=True)
    assert step["status"] == "done" and "No machine has checked it lately" in step["detail"]
    step = says("fleet-2", detail="gmail: token refused", gog_client="canopy", client_creds_ok=True, turn_ready=False)
    assert step["status"] == "todo" and step["detail"].startswith("fleet-2 cannot read"), "one that tried and failed"
    AgentCredential.objects.filter(agent=agent).update(updated_at=timezone.now() - timedelta(days=30))
    AgentBootstrapReport.objects.filter(runner_name="fleet-2").update(reported_at=timezone.now() - timedelta(days=8))
    assert next(s for s in setup_steps(agent) if s["key"] == "mailbox")["status"] == "done", "a machine long gone"
    for said, refused in ((f"token: gog auth tokens import failed: bad token; {not_tried}", None),
                          (f"token: the canopy token for scout@example.org is revoked and turns still use it; {not_tried}", None),
                          (not_tried, False)):
        step = says("fleet-1", detail=said, gog_client="canopy", client_creds_ok=True, turn_ready=refused)
        assert step["status"] == "todo", "it arrived, and is known not to work"
    step = says("fleet-1", detail=f"token: no gog token on canopy-web; {not_tried}", gog_client="", client_creds_ok=False,
                turn_ready=None)
    assert step["status"] == "todo" and "no gog token" in step["detail"], "the sign-in never arrived"


def test_a_box_that_could_not_download_the_code_points_at_github_not_google(editor, ws):
    """A box that fails at clone (no GitHub identity, so "could not read Username") never
    reached the mailbox. Telling the person to sign the mailbox in with Google sends them
    to the wrong fix; the GitHub step is the one to do."""
    agent = _agent(ws, editor)
    AgentBootstrapReport.objects.create(
        agent=agent, runner_name="cloud-ec2-2", mailbox_ok=False,
        detail="repo: clone of https://github.com/olive/scout failed: fatal: could not read "
               "Username for 'https://github.com': No such device or address")
    mailbox = next(s for s in setup_steps(agent) if s["key"] == "mailbox")
    assert mailbox["status"] == "todo"
    assert mailbox["detail"].startswith("cloud-ec2-2 could not download scout's code")
    assert "Lend it a GitHub identity" in mailbox["detail"]
    assert "in with Google" not in mailbox["detail"]
    assert mailbox["href"].endswith("#cred-github")


def test_the_github_step_names_the_repo_to_select_on_the_token(editor, ws):
    """GitHub's token form cannot pre-select a repository, and a fine-grained token reaches
    only the repos it names, so the step says which one, in order."""
    agent = _agent(ws, editor)
    github = next(s for s in setup_steps(agent) if s["key"] == "github")
    assert github["status"] == "todo"
    repo = agent.repo_url.removeprefix("https://github.com/").removesuffix(".git")
    assert f"Only select repositories\u201d and add {repo}" in github["detail"]
    assert "1. " in github["detail"] and "5. " in github["detail"]


def test_a_failure_from_before_the_mailbox_was_connected_is_not_the_answer(editor, ws):
    """A box reports "No auth", the mailbox is connected later, and the row must not
    stay red on the old report. A report older than the stored sign-in is about the
    sign-in it replaced."""
    from datetime import timedelta

    from django.utils import timezone

    agent = _agent(ws, editor)
    report = AgentBootstrapReport.objects.create(
        agent=agent, runner_name="cloud-ec2-2", mailbox_ok=False,
        detail="gmail check failed: No auth for gmail scout@example.org.")
    AgentBootstrapReport.objects.filter(pk=report.pk).update(
        reported_at=timezone.now() - timedelta(days=7))
    AgentCredential.objects.create(agent=agent, name="gog-token", value_zk="zk1:t")
    mailbox = next(s for s in setup_steps(agent) if s["key"] == "mailbox")
    assert mailbox["status"] == "done"
    # The same box failing again AFTER the sign-in is the answer again.
    AgentBootstrapReport.objects.filter(pk=report.pk).update(reported_at=timezone.now() + timedelta(minutes=1))
    mailbox = next(s for s in setup_steps(agent) if s["key"] == "mailbox")
    assert mailbox["status"] == "todo" and mailbox["detail"].startswith("cloud-ec2-2 cannot read")


def test_the_scaffolds_own_skills_are_not_a_job(editor, ws):
    agent = _agent(ws, editor)
    assert "turn" in scaffold_skill_names()
    AgentSkill.objects.create(agent=agent, name="turn")
    assert _status(agent)["job"] == "todo"
    AgentSkill.objects.create(agent=agent, name="find-issues")
    assert _status(agent)["job"] == "done"


def test_the_job_command_names_a_step_the_create_agent_skill_has(editor, ws):
    agent = _agent(ws, editor)
    job = next(s for s in setup_steps(agent) if s["key"] == "job")
    assert "Step 4's `job` step" in job["command"] and "Make it real" not in job["command"]


def test_the_runner_step_follows_routing_and_who_may_hold_the_agent(editor, ws):
    agent = _agent(ws, editor)
    box = enrolled(Runner.objects.create(name="olive-cloud", kind=Runner.CLOUD, owner=editor,
                                         status=Runner.ONLINE, last_heartbeat_at=timezone.now()), ws)
    assert _status(agent)["runner"] == "todo"  # nothing routes to it yet
    RunnerAssignment.objects.create(agent=agent, runner=box, rank=0)
    # Routed, but a cloud box has not cloned it until its bootstrap reports so.
    assert _status(agent)["runner"] == "waiting"
    AgentBootstrapReport.objects.create(agent=agent, runner_name="olive-cloud")
    assert _status(agent)["runner"] == "done"

    # A box whose owner is not one of the agent's admins cannot hold it, routed or not.
    agent.owner = a_member(ws, email="z@dimagi.com", role=WorkspaceMembership.EDITOR)
    agent.save()
    assert _status(agent)["runner"] == "todo"


def test_the_vault_step_lists_the_declared_secrets_not_yet_stored(editor, ws):
    """Done means every declared secret is in canopy-web; the agent's own login has its own
    step, so it is never reported here as well. The checklist has no 1Password vault step."""
    from apps.agents.models import AgentCredential
    from apps.passkeys.models import UserVaultKeyset

    UserVaultKeyset.objects.create(user=editor, public_jwk={"kty": "EC", "crv": "P-256", "x": "x", "y": "y"})
    agent = _agent(ws, editor, runtime_secrets=["CANOPY_WEB_PAT", "gog-token", "api-key"])
    vault = next(s for s in setup_steps(agent) if s["key"] == "vault")
    assert vault["status"] == "todo" and vault["href"].endswith("#credentials")
    assert "gog-token, api-key" in vault["detail"] and "CANOPY_WEB_PAT" not in vault["detail"]
    assert "1Password" not in str(setup_steps(agent)) and "canopy agent vault" not in str(setup_steps(agent))

    AgentCredential.objects.create(agent=agent, name="gog-token")
    AgentCredential.objects.create(agent=agent, name="api-key")
    assert _status(agent)["vault"] == "done"


def test_a_vault_in_use_that_lacks_a_secret_is_not_said_to_be_missing(editor, ws):
    from apps.agents.models import AgentCredential
    from apps.passkeys.models import UserVaultKeyset

    UserVaultKeyset.objects.create(user=editor, public_jwk={"kty": "EC", "crv": "P-256", "x": "x", "y": "y"})
    agent = _agent(ws, editor, runtime_secrets=["gog-token", "api-key"])
    vault = next(s for s in setup_steps(agent) if s["key"] == "vault")
    assert vault["title"] == "Give it a vault"
    AgentCredential.objects.create(agent=agent, name="gog-token")
    vault = next(s for s in setup_steps(agent) if s["key"] == "vault")
    assert (vault["title"], vault["status"]) == ("Add its missing secrets", "todo")
    assert "api-key" in vault["detail"] and "gog-token" not in vault["detail"]


def test_the_setup_route_is_readable_by_any_member(editor, ws):
    _agent(ws, editor)
    viewer = a_member(ws, email="v@dimagi.com", role=WorkspaceMembership.VIEWER)
    resp = _client(viewer).get("/api/agents/scout/setup")
    assert resp.status_code == 200
    assert resp.json()[0]["key"] == "repo"


def test_registering_a_new_agent_asks_its_cloud_box_to_set_it_up(editor, ws):
    """A cloud box learns of an agent only by re-running its bootstrap; without
    this ask, a new agent's first turn ran on the box with none of its code."""
    box = enrolled(Runner.objects.create(name="olive-cloud", kind=Runner.CLOUD, owner=editor,
                                         status=Runner.ONLINE, last_heartbeat_at=timezone.now()), ws)
    from apps.harness.models import WorkspaceRunnerOrder

    WorkspaceRunnerOrder.objects.create(workspace=ws, runner=box, rank=0, enabled=True)
    assert box.refresh_requested_at is None
    resp = _client(editor).post("/api/agents/", {"slug": "scout", "name": "Scout", "workspace": "scouts",
                                                 "repo_url": f"https://github.com/{REPO}"},
                                content_type="application/json")
    assert resp.status_code == 201, resp.content
    box.refresh_from_db()
    assert box.refresh_requested_at is not None


def test_the_runner_step_offers_pairing_to_whoever_could_hold_the_agent(editor, ws):
    """No runner can take it: an admin of the agent (whose own box could hold it) gets
    links to pair a laptop or stand up a cloud box, beside "Pick a runner". A viewer's
    box could never hold the agent (`runner_may_hold_agent`), so it gets none."""
    agent = _agent(ws, editor)
    runner = next(s for s in setup_steps(agent, viewer_is_admin=True) if s["key"] == "runner")
    assert runner["status"] == "todo" and runner["action"] == "Pick a runner"
    assert runner["links"] == [
        {"href": "/get-started#runner", "action": "Pair your laptop"},
        {"href": "https://github.com/dimagi-internal/canopy-web/blob/main/runner/ec2/README.md"
                 "#lifecycle--commands-only", "action": "Stand up a cloud box"},
    ]
    assert next(s for s in setup_steps(agent) if s["key"] == "runner")["links"] == []

    # Through the route, as the caller.
    steps = _client(editor).get("/api/agents/scout/setup").json()
    assert [link["action"] for link in next(s for s in steps if s["key"] == "runner")["links"]] == [
        "Pair your laptop", "Stand up a cloud box"]
    viewer = a_member(ws, email="v@dimagi.com", role=WorkspaceMembership.VIEWER)
    steps = _client(viewer).get("/api/agents/scout/setup").json()
    assert next(s for s in steps if s["key"] == "runner")["links"] == []

    # Once a runner takes it, there is nothing to pair.
    box = enrolled(Runner.objects.create(name="olive-cloud", kind=Runner.CLOUD, owner=editor,
                                         status=Runner.ONLINE, last_heartbeat_at=timezone.now()), ws)
    RunnerAssignment.objects.create(agent=agent, runner=box, rank=0)
    AgentBootstrapReport.objects.create(agent=agent, runner_name="olive-cloud")
    assert next(s for s in setup_steps(agent, viewer_is_admin=True) if s["key"] == "runner")["links"] == []


def test_an_agent_sets_up_its_vault_before_google(editor, ws):
    """Connecting Google seals the token to whoever can open the vault; with nobody yet
    the mint ends in `zk-no-recipients`. So the vault comes first."""
    steps = setup_steps(_agent(ws, editor))
    assert [s["key"] for s in steps] == ["repo", "github", "vault", "canopy_login", "mailbox", "runner",
                                         "job", "first_turn"]


def test_a_vault_nobody_can_open_is_not_done(editor, ws):
    from apps.passkeys.models import UserVaultKeyset

    agent = _agent(ws, editor)
    vault = next(s for s in setup_steps(agent) if s["key"] == "vault")
    assert vault["status"] == "todo"
    assert vault["href"] == "/settings#vault-key" and vault["action"] == "Set up your vault key"
    assert "passkey" in vault["detail"] and "Google" in vault["detail"]

    # An admin of the agent with a vault key can open it.
    UserVaultKeyset.objects.create(user=editor, public_jwk={"kty": "EC", "crv": "P-256", "x": "x", "y": "y"})
    assert _status(agent)["vault"] == "done"


def test_a_vault_open_only_to_a_non_admin_still_has_nobody(editor, ws):
    from apps.passkeys.models import UserVaultKeyset

    agent = _agent(ws, editor)
    viewer = a_member(ws, email="v@dimagi.com", role=WorkspaceMembership.VIEWER)
    UserVaultKeyset.objects.create(user=viewer, public_jwk={"kty": "EC", "crv": "P-256", "x": "x", "y": "y"})
    assert _status(agent)["vault"] == "todo"


def test_the_runner_step_is_only_for_running_on_its_own(editor, ws):
    """Two ways an agent runs: used in your own Claude Code it needs no runner, so the
    runner step says so and is marked `only_to_run_on_its_own`. Its `status` is
    unchanged (still `todo` with no runner) — canopy's agent_doctor counts statuses."""
    agent = _agent(ws, editor)
    steps = _client(editor).get("/api/agents/scout/setup").json()
    runner = next(s for s in steps if s["key"] == "runner")
    assert runner["status"] == "todo"
    assert runner["only_to_run_on_its_own"] is True
    assert "canopy agent use scout" in runner["detail"]
    assert not any(s["only_to_run_on_its_own"] for s in steps if s["key"] != "runner")

    box = enrolled(Runner.objects.create(name="olive-cloud", kind=Runner.CLOUD, owner=editor,
                                         status=Runner.ONLINE, last_heartbeat_at=timezone.now()), ws)
    RunnerAssignment.objects.create(agent=agent, runner=box, rank=0)
    AgentBootstrapReport.objects.create(agent=agent, runner_name="olive-cloud")
    done = next(s for s in setup_steps(agent) if s["key"] == "runner")
    assert done["status"] == "done" and "canopy agent use" not in done["detail"]


# ---- registering from an agent's login: a person owns what it creates -------------------

def _agent_turn(ws, asker, *, status="running", assurance="session", agent_slug="ada", owner=None):
    """A live turn of agent `agent_slug` (with its own canopy login, owned by `owner` or
    else `asker`), asked by `asker`."""
    import uuid

    from apps.harness.models import Turn

    login = a_member(ws, email=f"{agent_slug}@dimagi-ai.com", role=WorkspaceMembership.EDITOR)
    conductor = Agent.objects.create(slug=agent_slug, name=agent_slug, workspace=ws, owner=owner or asker,
                                     user=login)
    turn = Turn.objects.create(agent=conductor, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="make an agent",
                               idempotency_key=uuid.uuid4().hex, status=status,
                               initiator_kind="user", initiator_user=asker, initiator_assurance=assurance)
    return login, turn


def _register_from(login, turn, slug="trellis"):
    c = Client(HTTP_X_CANOPY_PARENT_TURN=str(turn.pk)) if turn is not None else Client()
    c.force_login(login)
    return c.post("/api/agents/", {"slug": slug, "name": slug.title(), "workspace": "scouts"},
                  content_type="application/json")


def test_an_agent_registering_from_a_persons_turn_makes_that_person_the_owner(editor, ws):
    owner = a_member(ws, email="own@dimagi.com", role=WorkspaceMembership.EDITOR)
    login, turn = _agent_turn(ws, editor, owner=owner)
    assert _register_from(login, turn).status_code == 201
    assert Agent.objects.get(slug="trellis").owner == editor


@pytest.mark.parametrize("status,assurance", [("done", "session"), ("running", "host_signed")])
def test_a_finished_turn_or_a_weak_claim_makes_the_agents_owner_the_owner(editor, ws, status, assurance):
    owner = a_member(ws, email="own@dimagi.com", role=WorkspaceMembership.EDITOR)
    login, turn = _agent_turn(ws, editor, status=status, assurance=assurance, owner=owner)
    assert _register_from(login, turn).status_code == 201
    assert Agent.objects.get(slug="trellis").owner == owner


def test_an_agents_login_with_no_turn_makes_its_owner_the_owner_never_itself(editor, ws):
    login, _ = _agent_turn(ws, editor)
    assert _register_from(login, None).status_code == 201
    made = Agent.objects.get(slug="trellis")
    assert made.owner == editor and made.owner != login


def test_another_agents_turn_is_not_borrowed(editor, ws):
    _, turn = _agent_turn(ws, editor, agent_slug="ada")
    hal_owner = a_member(ws, email="halsowner@dimagi.com", role=WorkspaceMembership.EDITOR)
    impostor = a_member(ws, email="hal@dimagi-ai.com", role=WorkspaceMembership.EDITOR)
    Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=hal_owner, user=impostor)
    assert _register_from(impostor, turn).status_code == 201
    assert Agent.objects.get(slug="trellis").owner == hal_owner


def test_an_asker_who_could_not_create_it_there_is_not_made_owner(editor, ws):
    viewer = a_member(ws, email="v@dimagi.com", role=WorkspaceMembership.VIEWER)
    login, turn = _agent_turn(ws, viewer, owner=editor)
    assert _register_from(login, turn).status_code == 201
    assert Agent.objects.get(slug="trellis").owner == editor


def test_with_no_person_to_own_it_an_agent_creates_nothing(ws):
    viewer = a_member(ws, email="v@dimagi.com", role=WorkspaceMembership.VIEWER)
    login, turn = _agent_turn(ws, viewer)
    r = _register_from(login, turn)
    assert r.status_code == 403 and "neither may create agents" in r.json()["detail"]
    assert not Agent.objects.filter(slug="trellis").exists()


def test_the_turns_own_login_names_its_asker_with_no_header(editor, ws):
    from apps.harness import turn_agent_tokens
    from tests.token_helpers import bearer_client

    owner = a_member(ws, email="own@dimagi.com", role=WorkspaceMembership.EDITOR)
    _, turn = _agent_turn(ws, editor, owner=owner)
    box = Runner.objects.create(name="box-own", kind=Runner.CLOUD, owner=owner, workspace=ws,
                                last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    RunnerAssignment.objects.create(agent=turn.agent, runner=box, rank=0)
    turn.claimed_by = box
    turn.save(update_fields=["claimed_by"])
    token = turn_agent_tokens.issue(turn, box)["token"]
    r = bearer_client(token).post("/api/agents/", {"slug": "trellis", "name": "Trellis", "workspace": "scouts"},
                                  content_type="application/json")
    assert r.status_code == 201, r.content
    assert Agent.objects.get(slug="trellis").owner == editor


def test_an_emailed_laptop_turns_login_makes_whoever_wrote_the_owner(editor, ws):
    """A colleague emails an agent to set up a new one. On a laptop the turn is already finished, and filed on the mail
    thread's conversation while the session its runner opened is another row: the session's login still names them."""
    import uuid

    from apps.canopy_sessions.models import RunnerBinding, Session
    from apps.harness import turn_agent_tokens
    from apps.harness.models import Turn
    from tests.token_helpers import bearer_client

    owner = a_member(ws, email="own@dimagi.com", role=WorkspaceMembership.EDITOR)
    login = a_member(ws, email="ada@dimagi-ai.com", role=WorkspaceMembership.EDITOR)
    ada = Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=owner, user=login)
    laptop = Runner.objects.create(name="mbp", kind=Runner.EMDASH, owner=owner, workspace=ws,
                                   last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    thread, opened = (Session.objects.create(workspace=ws, agent=ada, status=Session.ACTIVE) for _ in range(2))
    RunnerBinding.objects.create(session=opened, runner=laptop, session_key="c-mail-1")
    turn = Turn.objects.create(chat_session=thread, origin=Turn.ORIGIN_EMAIL, prompt="/ada:turn",
                               idempotency_key=uuid.uuid4().hex, status=Turn.DONE, claimed_by=laptop,
                               session_key="c-mail-1", initiator_kind="user", initiator_via="email",
                               initiator_assurance="dmarc", initiator_user=editor)
    token = turn_agent_tokens.issue_for_session(turn, laptop, opened)["token"]
    r = bearer_client(token).post("/api/agents/", {"slug": "trellis", "name": "Trellis", "workspace": "scouts"},
                                  content_type="application/json")
    assert r.status_code == 201, r.content
    assert Agent.objects.get(slug="trellis").owner == editor


def test_an_agent_updating_itself_needs_no_owner(ws):
    viewer = a_member(ws, email="v@dimagi.com", role=WorkspaceMembership.VIEWER)
    login, _ = _agent_turn(ws, viewer)
    c = Client()
    c.force_login(login)
    r = c.post("/api/agents/", {"slug": "ada", "name": "Ada", "workspace": "scouts"},
               content_type="application/json")
    assert r.status_code != 403, r.content
    assert Agent.objects.get(slug="ada").owner == viewer


def test_a_person_sending_a_parent_header_still_owns_what_they_create(editor, ws):
    other = a_member(ws, email="x@dimagi.com", role=WorkspaceMembership.EDITOR)
    _, turn = _agent_turn(ws, other)
    assert _register_from(editor, turn).status_code == 201
    assert Agent.objects.get(slug="trellis").owner == editor
