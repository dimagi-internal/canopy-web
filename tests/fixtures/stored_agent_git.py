"""A stored agent served by a live server, and the real `git` binary to reach it with:
what `test_git_clone_end_to_end.py` and `test_git_push.py` share."""
from __future__ import annotations

import base64
import os
import shutil
import subprocess

import pytest
from django.contrib.auth import get_user_model

from apps.agent_definitions import services
from apps.agents import definition_store as store
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = [pytest.mark.django_db(transaction=True),
              pytest.mark.skipif(shutil.which("git") is None, reason="needs the git binary")]

User = get_user_model()
SLUG = "trailhead"


@pytest.fixture
def world(live_server, settings, tmp_path):
    settings.REQUIRE_AUTH = True
    settings.CANOPY_PUBLIC_BASE_URL = live_server.url
    owner = User.objects.create_user("olive", "olive@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="trails", display_name="Trails", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    agent, _ = services.create_stored_agent(slug=SLUG, name="Trailhead", mandate="Keeps the trails.",
                                         stakeholders="", workspace=ws, owner=owner, by=owner)
    home = tmp_path / "home"
    home.mkdir()
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}
    return {"url": store.git_url(agent), "agent": agent, "owner": owner, "ws": ws, "env": env, "tmp": tmp_path}


def _git(world, *args, token: str = "", basic: bool = False, check: bool = True, cwd=None):
    auth = []
    if token:
        value = ("Basic " + base64.b64encode(f"x:{token}".encode()).decode()) if basic else f"Bearer {token}"
        auth = ["-c", f"http.extraHeader=Authorization: {value}"]
    r = subprocess.run(["git", *auth, *args], cwd=cwd, env=world["env"], capture_output=True, text=True,
                       timeout=120)
    if check:
        assert r.returncode == 0, f"git {' '.join(args)}: {r.stderr}"
    return r
