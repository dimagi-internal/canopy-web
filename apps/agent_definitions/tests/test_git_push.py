"""`git push` to a stored agent's repository, with the real `git` binary and a live server.

Pinned: a pushed branch is a draft with its commits kept; `main`, the tags and `imported`
never move by a push; every commit is held to the secret scan and the tip to the file
policy, and a refused push leaves nothing behind; several drafts live side by side and
publish one after another; an agent's own push asks its admins like its own draft.
"""
from __future__ import annotations

import struct
import zlib

import pytest

from apps.agent_definitions import services
from apps.agents import definition_git as git
from apps.agents import definition_store as store
from apps.agents.models import Agent, AgentDefinitionRevision, AgentGitObject
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_member
from tests.fixtures.stored_agent_git import SLUG, _git, pytestmark  # noqa: F401 — the marks
from tests.token_helpers import pat_token

_ME = ("-c", "user.email=o@example.com", "-c", "user.name=O")


@pytest.fixture
def clone(world):
    dest = world["tmp"] / "work"
    world["token"] = pat_token(world["owner"])
    _git(world, "clone", "-q", world["url"], str(dest), token=world["token"])
    return dest


def _change(world, clone, branch, files, message="change", start="origin/main"):
    _git(world, "checkout", "-q", "-B", branch, start, cwd=clone)
    _commit(world, clone, files, message)


def _commit(world, clone, files, message="change"):
    for path, content in files.items():
        target = clone / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode())
        if path.startswith("scripts/"):
            target.chmod(0o755)
    _git(world, "add", "-A", cwd=clone)
    _git(world, *_ME, "commit", "-qm", message, cwd=clone)


def _push(world, clone, *args, ok=True, token=""):
    r = _git(world, "push", "origin", *args, token=token or world["token"], check=False, cwd=clone)
    assert (r.returncode == 0) is ok, r.stderr
    return r.stderr


def _rev(**kw):
    return AgentDefinitionRevision.objects.get(agent__slug=SLUG, **kw)


def _publish(world, number):
    return services.publish(Agent.objects.get(slug=SLUG), number, by=world["owner"])


def _live():
    return Agent.objects.get(slug=SLUG).live_revision


def test_a_pushed_branch_is_a_draft_and_publishing_keeps_its_commits(world, clone):
    _change(world, clone, "count", {"scripts/count.sh": "#!/bin/sh\nls\n"}, "Count files")
    _commit(world, clone, {"assets/logo.png": b"\x89PNG\x00\xff"}, "Add a logo")
    said = _push(world, clone, "count")
    assert "Draft 2 (count)" in said and "canopy agent definition publish" in said
    tip = _git(world, "rev-parse", "HEAD", cwd=clone).stdout.strip()
    draft = _rev(number=2)
    assert (draft.commit, draft.branch, draft.pushed, draft.status) == (tip, "count", True, "draft")
    assert draft.parent.number == 1 and draft.message == "Add a logo" and draft.author_user == world["owner"]
    assert draft.tree["scripts/count.sh"]["executable"] and _live().number == 1

    live = _publish(world, 2)
    assert store.files_of(live)["assets/logo.png"] == (b"\x89PNG\x00\xff", False)
    _git(world, "checkout", "-q", "main", cwd=clone)
    _git(world, "pull", "-q", "--ff-only", "--prune", token=world["token"], cwd=clone)
    log = _git(world, "log", "--format=%s", cwd=clone).stdout.split("\n")
    assert log[:3] == ["Add a logo", "Add a logo", "Count files"]  # the published commit, then the pushed two
    assert "origin/count" not in _git(world, "branch", "-r", cwd=clone).stdout
    assert '"version": "0.2.0"' in (clone / ".claude-plugin/plugin.json").read_text()


def test_only_a_drafts_branch_moves_by_a_push(world, clone):
    before = git.refs_of(world["agent"].pk)
    _change(world, clone, "x", {"README.md": "mine\n"})
    assert "main is the live definition" in _push(world, clone, "x:main", ok=False)
    assert "never moves" in _push(world, clone, "x:imported", ok=False)
    assert "tags each published revision itself" in _push(world, clone, "x:refs/tags/r9", ok=False)
    _push(world, clone, ":main", ok=False)
    assert git.refs_of(world["agent"].pk) == before
    # One refused branch does not take the other with it.
    _push(world, clone, "x:main", "x:fine", ok=False)
    assert set(git.refs_of(world["agent"].pk)) == {*before, "refs/heads/fine"}
    assert "cannot exist beside" in _push(world, clone, "x:fine/er", ok=False)


def test_a_secret_in_any_commit_refuses_the_push_and_keeps_nothing(world, clone):
    held = AgentGitObject.objects.count()
    _change(world, clone, "x", {"docs/a.md": "key ghp_" + "a" * 36 + "\n"}, "oops")
    _commit(world, clone, {"docs/a.md": "gone\n"}, "remove it")
    said = _push(world, clone, "x", ok=False)
    assert "docs/a.md" in said and "secret" in said
    assert AgentGitObject.objects.count() == held and not services.drafts(world["agent"]).exists()


@pytest.mark.parametrize("path,content,words", [
    (".claude/settings.json", '{"disableAllHooks": true}', "disableAllHooks"),
    (".gitmodules", "x", "not a path"),
])
def test_the_tip_is_held_to_the_file_policy(world, clone, path, content, words):
    _change(world, clone, "x", {path: content})
    assert words in _push(world, clone, "x", ok=False)


def test_a_symlink_is_refused(world, clone):
    _git(world, "checkout", "-q", "-b", "x", cwd=clone)
    (clone / "latest.md").symlink_to("/etc/passwd")
    _commit(world, clone, {})
    assert "latest.md is a symbolic link" in _push(world, clone, "x", ok=False)


def test_a_branch_that_does_not_build_on_main_is_refused(world, clone):
    _git(world, "checkout", "-q", "--orphan", "x", cwd=clone)
    _commit(world, clone, {"README.md": "alone\n"})
    assert "does not build on a published revision" in _push(world, clone, "x", ok=False)
    assert "same files as revision 1" in _push(world, clone, "origin/main:refs/heads/y", ok=False)


def test_pushing_again_replaces_the_draft_and_deleting_discards_it(world, clone):
    _change(world, clone, "x", {"README.md": "one\n"})
    _push(world, clone, "x")
    _commit(world, clone, {"README.md": "two\n"})
    _push(world, clone, "x")
    assert [r.number for r in services.drafts(world["agent"])] == [3] and _rev(number=2).status == "discarded"
    # Someone else's push in between is not overwritten.
    _change(world, clone, "x", {"README.md": "three\n"})
    _git(world, "update-ref", "-d", "refs/remotes/origin/x", cwd=clone)
    _push(world, clone, "x", ok=False)
    _push(world, clone, "--force", "x")
    assert "Discarded draft 4" in _push(world, clone, "--delete", "x")
    assert not services.drafts(world["agent"]).exists()


def test_drafts_side_by_side_publish_in_any_order(world, clone):
    _change(world, clone, "one", {"docs/one.md": "1\n"})
    _push(world, clone, "one")
    _change(world, clone, "two", {"docs/two.md": "2\n"})
    _push(world, clone, "two")
    api = services.create_draft(world["agent"], base=1, message="api", by=world["owner"], by_agent=False,
                                changes=[{"path": "docs/three.md", "content": b"3\n"}])
    _change(world, clone, "clash", {"docs/one.md": "different\n"})
    _push(world, clone, "clash")
    assert [r.branch for r in services.drafts(world["agent"])] == ["clash", "draft", "two", "one"]

    assert _publish(world, 3).number == 3
    # Drafted before revision 3 went live: brought onto it, and numbered after it.
    after = _publish(world, 2)
    assert after.number == 6 and after.parent.number == 3
    last = _publish(world, api.number)
    assert last.number == 7 and {"docs/one.md", "docs/two.md", "docs/three.md"} <= set(last.tree)
    with pytest.raises(services.Refused) as exc:
        _publish(world, 5)
    assert exc.value.code == "conflict" and [p["path"] for p in exc.value.problems] == ["docs/one.md"]
    assert _live().number == 7

    # Settled the way it is on GitHub: merge main, push, publish.
    _git(world, "fetch", "-q", "origin", token=world["token"], cwd=clone)
    _git(world, "checkout", "-q", "clash", cwd=clone)
    _git(world, *_ME, "merge", "-q", "-X", "ours", "-m", "merge main", "origin/main", cwd=clone)
    _push(world, clone, "clash")
    done = _publish(world, services.draft(world["agent"], "clash").number)
    assert store.read_file(done, "docs/one.md") == b"different\n" and "docs/two.md" in done.tree


def test_an_agents_own_push_asks_its_admins(world, clone):
    bot = a_member(world["ws"], email="trailhead@example.com", role=WorkspaceMembership.EDITOR)
    Agent.objects.filter(slug=SLUG).update(user=bot)
    _change(world, clone, "x", {"README.md": "me\n"})
    said = _push(world, clone, "x", token=pat_token(bot))
    draft = _rev(status="draft")
    assert "has been asked to publish it" in said and draft.by_agent and draft.approval_id


# --- packs git would not make ---------------------------------------------------


def _pack(*objects) -> bytes:
    """A pack of `(type, declared size, zlib'd data)`, unsigned: refused before the trailer matters."""
    out = b"PACK" + struct.pack(">II", 2, len(objects))
    for kind, size, data in objects:
        head = [(kind << 4) | (size & 15)]
        size >>= 4
        while size:
            head[-1] |= 0x80
            head.append(size & 0x7F)
            size >>= 7
        out += bytes(head) + data
    return out + b"\0" * 20


def test_a_pack_that_unpacks_to_too_much_is_refused_before_it_is_unpacked(monkeypatch):
    big = 11 * 1024 * 1024
    for pack in (_pack((3, big, zlib.compress(b"\0" * big))),
                 _pack((3, 100, zlib.compress(b"\0" * big))),  # says 100 bytes, holds 11 MB
                 # A delta of a few bytes whose result says it is 1 GB.
                 _pack((7, 8, b"\0" * 20 + zlib.compress(b"\x01\x80\x80\x80\x80\x04\x01a")))):
        with pytest.raises(git.GitError) as exc:
            git.read_pack(pack)
        assert exc.value.code in ("too_large", "bad_pack")
    monkeypatch.setattr(git, "MAX_UNPACKED_BYTES", 1000)
    with pytest.raises(git.GitError) as exc:
        git.read_pack(_pack(*[(3, 600, zlib.compress(b"a" * 600))] * 2))
    assert exc.value.code == "too_large"
    for junk in (b"junk", b"PACK" + b"\xff" * 40):
        with pytest.raises(git.GitError):
            git.read_pack(junk)
