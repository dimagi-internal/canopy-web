"""A project's repo is one GitHub `owner/name`, said by the owner of the box: no organisation is the
default, and a cloud box fetches that repo or none. docs/architecture/runners.md § Opted-in projects."""
from __future__ import annotations

from importlib import import_module

import pytest
from django.apps import apps as live
from django.utils import timezone

from apps.agents.credentials import delegations
from apps.agents.models import Agent, RepoIdentity
from apps.canopy_sessions import placement
from apps.canopy_sessions.models import Session
from apps.harness import claim, routing
from apps.harness.claim_payload import claim_payload
from apps.harness.models import ProjectOptIn, Runner, RunnerProjectRequest, Turn
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.accounts import owned_workspace as _ws
from tests.fixtures.accounts import user_named as _user

pytestmark = [pytest.mark.django_db, pytest.mark.explicit_opt_in]


def _box(owner, ws, name="cloud", *, kind=Runner.CLOUD, projects=("tools",), new=True, **caps):
    return Runner.objects.create(
        name=name, kind=kind, host=name, owner=owner, workspace=ws, status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(),
        capabilities={"projects": list(projects), "sessions": True, "clis": {"claude-code": {"signed_in": True}},
                      **({"project_repo_owner": True} if new else {}), **caps})


def _say(user, **repos):
    ProjectOptIn.objects.update_or_create(user=user, defaults={"everything": True, "repos": repos})


def _turn(ws, project="tools", key="p1", **kw):
    return Turn.objects.create(project=project, workspace=ws, origin=Turn.ORIGIN_API, idempotency_key=key,
                               prompt="go", routing=Turn.ANY, **kw)


def test_two_organisations_projects_of_one_name_are_each_their_own_repo():
    for org in ("dimagi", "acme"):
        user = _user(org)
        ws = _ws(org, user)
        _say(user, tools=f"{org}-code/tools")
        box = _box(user, ws, name=f"{org}-box")
        turn = _turn(ws, key=org)
        claimed = claim.claim_next_turn(box)
        assert claimed.pk == turn.pk
        assert claim_payload(claimed)["project_repo"] == f"{org}-code/tools"


@pytest.mark.parametrize("pinned", [False, True])
def test_a_box_too_old_to_read_the_owner_takes_no_project_turn(pinned):
    user = _user("jj")
    ws = _ws("acme", user)
    _say(user, tools="acme/tools")
    old = _box(user, ws, new=False)
    turn = _turn(ws, pinned_runner=old if pinned else None)
    assert claim.claim_next_turn(old) is None
    assert "too old" in routing.project_repo_refusal(old, turn)
    old.capabilities = {**old.capabilities, "project_repo_owner": True}
    old.save()
    assert claim.claim_next_turn(Runner.objects.get(pk=old.pk)).pk == turn.pk


def test_a_cloud_box_takes_nothing_whose_owner_nobody_said_and_a_laptop_still_does():
    user = _user("jj")
    ws = _ws("acme", user)
    _say(user)
    cloud, laptop = _box(user, ws), _box(user, ws, name="laptop", kind=Runner.EMDASH, new=False)
    turn = _turn(ws, pinned_runner=cloud)
    assert claim.claim_next_turn(cloud) is None
    assert not cloud.offers_project_in("tools", ws.pk) and laptop.offers_project_in("tools", ws.pk)
    assert "whose GitHub repo tools is" in routing.project_repo_refusal(cloud, turn)
    Turn.objects.update(pinned_runner=None)
    assert claim.claim_next_turn(laptop).pk == turn.pk


def test_a_chat_is_not_placed_on_a_box_that_cannot_fetch_its_repo():
    user = _user("jj")
    ws = _ws("acme", user)
    _say(user)
    cloud = _box(user, ws)
    chat = Session.objects.create(workspace=ws, project="tools", created_by=user)
    assert placement._placeable_runner(chat, cloud.pk) is None
    with pytest.raises(ValueError, match="whose GitHub repo tools is"):
        placement._resolve_placement(chat, str(cloud.pk), user)
    _say(user, tools="acme/tools")
    assert placement._placeable_runner(chat, cloud.pk) == cloud


def test_you_say_whose_repo_it_is_in_settings():
    user = _user("jj")
    ws = _ws("acme", user)
    _box(user, ws)
    client = _client(user)
    url = "/api/me/canopy-projects/"
    body = {"everything": True, "projects": [], "repo_addresses": {"tools": " acme/tools ", "blog": ""}}
    r = client.put(url, body, content_type="application/json")
    assert r.status_code == 200 and r.json()["repo_addresses"] == {"tools": "acme/tools"}
    # Left out: kept.
    client.put(url, {"everything": True, "projects": []}, content_type="application/json")
    assert client.get(url).json()["repo_addresses"] == {"tools": "acme/tools"}
    for bad in ("tools", "https://github.com/acme/tools", "a/../b", "u:p@acme/tools", "canopy:4", "acme/tools\nx"):
        r = client.put(url, {**body, "repo_addresses": {"tools": bad}}, content_type="application/json")
        assert r.status_code == 422, bad


def test_another_organisations_repo_of_the_same_name_borrows_no_github_identity():
    user = _user("jj")
    dimagi, acme = _ws("dimagi", user), _ws("acme", user)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=dimagi, owner=user)
    RepoIdentity.objects.create(repo_slug="tools", agent=hal)
    assert delegations.turn_agent(_turn(dimagi, key="a")) == hal
    assert delegations.turn_agent(_turn(acme, key="b")) is None
    chat = Session.objects.create(workspace=acme, project="tools", created_by=user)
    assert delegations.session_identity(chat)["agent"] is None


# Deleted once its migration has deployed.
def test_saved_projects_keep_the_repo_they_reach_and_none_is_guessed():
    user = _user("jj")
    ws = _ws("dimagi", user)
    _box(user, ws, projects=["on-cloud"])
    laptop = _box(user, ws, name="laptop", kind=Runner.EMDASH, new=False,
                  projects=["on-cloud", "pushed", "forked", "both", "asked", "bot", "unknown", "own/said"])
    ProjectOptIn.objects.create(user=user, everything=True, workspaces={"assigned": ["dimagi"]})
    Agent.objects.create(slug="bot", name="Bot", workspace=ws, owner=user, repo_url="https://github.com/acme/bot.git")
    RunnerProjectRequest.objects.create(runner=laptop, name="asked", repo_url="git@github.com:acme/asked-for.git")

    def pushed(project, *remotes):
        Session.objects.create(workspace=ws, project=project, created_by=user, activity={"remotes": list(remotes)})

    pushed("on-cloud", "other/on-cloud")
    pushed("pushed", "acme/pushed", "acme/elsewhere")
    pushed("forked", "acme/forked", "me/forked")
    pushed("both", "me/both", "dimagi-internal/both")
    import_module("apps.harness.migrations.0194_project_repos_say_their_owner").say_whose(live, None)
    assert ProjectOptIn.objects.get().repos == {
        "on-cloud": "dimagi-internal/on-cloud", "pushed": "acme/pushed", "both": "dimagi-internal/both",
        "asked": "acme/asked-for", "bot": "acme/bot"}
