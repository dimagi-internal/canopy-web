"""Small worlds: jj, a workspace they own, and what a suite needs beside them.

Each is a plain function returning a tuple, in the order its name says. A suite calls it
under its own short name (`from tests.fixtures.small_worlds import jj_and_w1 as _ctx`) or
makes a fixture of it (`ctx = pytest.fixture(jj_canopy_and_echo)`).
"""
from __future__ import annotations

from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.contacts import services as contacts
from apps.harness.models import Runner
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.agent_helpers import admit_contacts
from tests.fixtures.accounts import join, logged_in, member_named, owned_workspace, user_named, user_with_password


def jj_and_w1():
    user = user_with_password("jj")
    return user, owned_workspace("w1", user)


def jj_w1_and_browser():
    user, ws = jj_and_w1()
    return user, ws, logged_in(user)


def jj_w1_and_ace():
    user, ws = jj_and_w1()
    return user, ws, Agent.objects.create(slug="ace", name="ACE", workspace=ws)


def jj_w1_and_laptop():
    """The laptop has never sent a heartbeat."""
    user, ws = jj_and_w1()
    return user, ws, Runner.objects.create(name="jj-mbp", kind=Runner.EMDASH, host="jj-mbp", owner=user, workspace=ws)


def w1_and_laptop():
    _, ws, runner = jj_w1_and_laptop()
    return ws, runner


def jj_w1_and_online_laptop():
    """The laptop is online and reports its sessions."""
    user, ws = jj_and_w1()
    runner = Runner.objects.create(
        name="jj-air", workspace=ws, location=Runner.LOCAL, status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(), owner=user, host="jj@air", capabilities={"sessions": True})
    return user, ws, runner


def jj_chat_and_browser():
    user, ws = jj_and_w1()
    session = Session.objects.create(workspace=ws, created_by=user, title="chat")
    return user, session, logged_in(user)


def jj_w1_chat_and_echo():
    user, ws = jj_and_w1()
    session = Session.objects.create(workspace=ws, created_by=user, title="chat")
    return user, ws, session, Agent.objects.create(slug="echo", name="Echo", workspace=ws)


def canopy_and_jj():
    """`(workspace, jj)`. jj made the workspace and is NOT a member of it."""
    user = user_with_password("jj")
    return Workspace.objects.create(slug="canopy", display_name="Canopy", created_by=user), user


def jj_canopy_and_echo():
    user = user_with_password("jj")
    ws = owned_workspace("canopy", user)
    return user, ws, Agent.objects.create(slug="echo", name="Echo", workspace=ws, owner=user)


def jj_canopy_and_a_contacted_ace():
    """`(jj, workspace, ace)`; contacts may ask ace."""
    user = user_with_password("jj")
    ws = owned_workspace("canopy", user)
    ace = Agent.objects.create(slug="ace", name="Ace", workspace=ws, owner=user)
    admit_contacts(ace)
    return user, ws, ace


def jj_connect_and_eva():
    user = user_with_password("jj")
    ws = owned_workspace("connect", user)
    return user, ws, Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=user)


def alice_bob_and_canopy():
    """alice owns the workspace, bob edits in it."""
    alice, bob = user_named("alice"), user_named("bob")
    ws = owned_workspace("canopy", alice)
    join(ws, bob, WorkspaceMembership.EDITOR)
    return alice, bob, ws


def jj_lili_and_a_project_chat():
    """jj (owner) and lili (editor) of `dimagi`, and jj's chat in the `canopy-web` project."""
    jj, lili = user_with_password("jj"), user_with_password("lili")
    ws = owned_workspace("dimagi", jj)
    join(ws, lili, WorkspaceMembership.EDITOR)
    session = Session.objects.create(workspace=ws, project="canopy-web", created_by=jj, title="project chat")
    return {"jj": jj, "lili": lili, "ws": ws, "session": session}


def lili_and_ada(agent_memory_on):
    """lili, an editor of `connect` with agent memory on, and the agent ada with its own login."""
    owner = user_with_password("jj")
    ws = owned_workspace("connect", owner)
    lili = member_named(ws, "lili")
    person = contacts.person_for(user=lili)
    ada = Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=owner)
    ada.user = member_named(ws, "ada-login", email="ada@dimagi-ai.com")
    ada.save(update_fields=["user"])
    return {"ws": ws, "lili": lili, "person": person, "ada": ada}


def jj_with_a_laptop_and_a_cloud_box():
    """echo in `connect`, and two online runners of jj's: a laptop and a cloud box."""
    jj = user_named("jj")
    ws = owned_workspace("connect", jj)
    echo = Agent.objects.create(slug="echo", name="Echo", workspace=ws)
    online = {"owner": jj, "workspace": ws, "status": Runner.ONLINE, "last_heartbeat_at": timezone.now(),
              "capabilities": {}}
    laptop = Runner.objects.create(name="jj-mbp", kind=Runner.EMDASH, **online)
    cloud = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, **online)
    return {"user": jj, "ws": ws, "agent": echo, "laptop": laptop, "cloud": cloud}
