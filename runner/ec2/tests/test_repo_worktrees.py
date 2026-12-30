"""Every cloud turn that works on a repo gets its OWN worktree of it.

Turns sharing one checkout (/opt/canopy-web) strand a project session's commit
there, stack a turn's uncommitted change on top of it, cross stashes and move
branches under each other. So project turns do not get an empty scratch dir and
agent turns do get a sanctioned place for another repo. These pin: a per-session/per-turn worktree off a shared clone, for project turns and for
anything an agent asks `canopy-repo-worktree` for, and a shared clone that
refuses commits.
"""
from __future__ import annotations

import subprocess

import pytest


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(repo, msg):
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", msg, cwd=repo)


@pytest.fixture
def origins(tmp_path):
    """A local 'GitHub': <root>/<repo> holds a repo with a README on main."""
    root = tmp_path / "github"
    repo = root / "canopy-web"
    repo.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=repo)
    (repo / "README.md").write_text("v1\n")
    _git("add", "-A", cwd=repo)
    _commit(repo, "v1")
    return root


@pytest.fixture
def runner(cloud_runner, monkeypatch, tmp_path, origins):
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path / "agents"))
    monkeypatch.setattr(cloud_runner, "REPO_URL_TEMPLATE", str(origins / "{repo}"))
    return cloud_runner


def _project_turn(sid=""):
    return {"project": "canopy-web", "project_repo": "dimagi-internal/canopy-web", "origin_ref": {"chat_session_id": sid} if sid else {}}


# ── project turns run in their own worktree of the project ──────────────────

def test_a_project_turn_runs_in_a_worktree_of_its_repo(runner):
    cwd = runner._turn_cwd(_project_turn(), "aaaaaaaa-1")
    assert (cwd / "README.md").read_text() == "v1\n"
    # Same path as the scratch dir it replaces, so transcript lookups are unchanged.
    assert cwd == runner.pathlib.Path(runner.WORK_DIR) / "aaaaaaaa"


def test_two_project_turns_do_not_share_a_working_tree(runner):
    a = runner._turn_cwd(_project_turn(), "aaaaaaaa-1")
    b = runner._turn_cwd(_project_turn(), "bbbbbbbb-2")
    (a / "README.md").write_text("turn a's edit\n")
    assert a != b
    assert (b / "README.md").read_text() == "v1\n"


def test_a_project_session_keeps_one_worktree_across_turns(runner):
    a = runner._turn_cwd(_project_turn("sess-1"), "t1")
    b = runner._turn_cwd(_project_turn("sess-1"), "t2")
    assert a == b
    assert (a / "README.md").exists()
    assert "sessions" in a.parts


def test_a_project_turn_works_in_the_repo_it_was_sent_with_never_one_of_that_name(runner, origins, monkeypatch):
    for org in ("acme", "umbrella"):
        repo = origins / org / "tools"
        repo.parent.mkdir()
        _git("clone", "-q", str(origins / "canopy-web"), str(repo), cwd=origins)
        (repo / "README.md").write_text(f"{org}'s\n")
        _commit(repo, org)
    monkeypatch.setattr(runner, "REPO_URL_TEMPLATE", str(origins / "{owner}" / "{repo}"))
    for n, org in enumerate(("acme", "umbrella", "acme")):
        cwd = runner._turn_cwd({"project": "tools", "project_repo": f"{org}/tools"}, f"{n}{n}{n}{n}{n}{n}{n}{n}")
        assert (cwd / "README.md").read_text() == f"{org}'s\n"
    # With no owner sent, nothing is looked for: not by name, not in any organisation.
    asked = []
    monkeypatch.setattr(runner, "_git_quiet", lambda *a, **k: asked.append(a) or True)
    assert not (runner._turn_cwd({"project": "tools"}, "bbbbbbbb") / "README.md").exists()
    assert asked == []


def test_a_project_turn_that_cannot_read_the_repo_never_gets_an_earlier_turns_clone(runner, origins):
    kept = runner._turn_cwd(_project_turn("sess-1"), "t1")
    (origins / "canopy-web").rename(origins / "now-private")
    assert not (runner._turn_cwd(_project_turn(), "cccccccc-1") / "README.md").exists()
    assert (runner._turn_cwd(_project_turn("sess-1"), "t2") / "README.md").exists() and kept.exists()


# ── canopy-repo-worktree: an agent's own checkout of another repo ────────────

def test_repo_worktree_is_keyed_and_stable(runner):
    a = runner.repo_worktree("dimagi-internal/canopy-web", "sess-hal")
    assert (a / "README.md").read_text() == "v1\n"
    assert runner.repo_worktree("dimagi-internal/canopy-web", "sess-hal") == a
    assert runner.repo_worktree("dimagi-internal/canopy-web", "sess-ada") != a


def test_repo_worktree_follows_origin_when_clean(runner, origins):
    a = runner.repo_worktree("dimagi-internal/canopy-web", "k")
    (origins / "canopy-web" / "README.md").write_text("v2\n")
    _commit(origins / "canopy-web", "v2")
    runner.repo_worktree("dimagi-internal/canopy-web", "k")
    assert (a / "README.md").read_text() == "v2\n"


def test_repo_worktree_never_moves_a_branch_with_work_on_it(runner, origins):
    # A clean status is not "no work": a turn that committed on a branch has a
    # clean tree and unpushed commits. Detaching it to origin/main mid-turn
    # would yank the agent off its own branch.
    a = runner.repo_worktree("dimagi-internal/canopy-web", "k")
    _git("checkout", "-qb", "feature", cwd=a)
    (a / "README.md").write_text("mine\n")
    _commit(a, "mine")
    (origins / "canopy-web" / "README.md").write_text("v2\n")
    _commit(origins / "canopy-web", "v2")
    runner.repo_worktree("dimagi-internal/canopy-web", "k")
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=a) == "feature"
    assert (a / "README.md").read_text() == "mine\n"


@pytest.mark.parametrize("bad", ["", "..", "../etc", "bare", "a/b/c", "a/..", "-rf", "x.git", "a/x.git", "a b"])
def test_repo_worktree_refuses_a_name_that_is_not_a_repo(runner, bad):
    with pytest.raises(ValueError):
        runner.repo_worktree(bad, "k")


def test_the_cli_prints_the_turns_own_worktree(runner, monkeypatch, capsys):
    monkeypatch.setenv("CANOPY_REPO_WORKTREE_KEY", "sess-hal")
    assert runner._repo_worktree_cli(["canopy-web"]) == 0
    printed = capsys.readouterr().out.strip()
    assert printed == str(runner.repo_worktree("dimagi-internal/canopy-web", "sess-hal"))


def test_an_own_users_failed_checkout_is_an_error_not_an_empty_folder(runner, monkeypatch, capsys):
    monkeypatch.setenv("CANOPY_REPO_WORKTREE_KEY", "sess-hal")
    git = runner._git_quiet
    monkeypatch.setattr(runner, "_git_quiet", lambda *a, **k: "worktree" not in a and git(*a, **k))
    assert runner._repo_worktree_cli(["--own-user", "canopy-web"]) == 1
    said = capsys.readouterr()
    assert said.out == "" and "could not make a checkout" in said.err
    monkeypatch.setattr(runner, "_git_quiet", git)
    assert runner._repo_worktree_cli(["--own-user", "canopy-web"]) == 0        # and the next call makes it
    assert (runner.pathlib.Path(capsys.readouterr().out.strip()) / "README.md").exists()


def test_the_cli_refuses_without_a_turn_key(runner, monkeypatch, capsys):
    monkeypatch.delenv("CANOPY_REPO_WORKTREE_KEY", raising=False)
    assert runner._repo_worktree_cli(["canopy-web"]) != 0
    assert "CANOPY_REPO_WORKTREE_KEY" in capsys.readouterr().err


@pytest.mark.parametrize("said, owner, repo", [
    ("tools", "acme", "acme/tools"),                              # the agent's own organisation
    ("other/tools", "acme", "other/tools"),
    ("canopy-web", "acme", "dimagi-internal/canopy-web"),         # canopy's own source, whoever asks
])
def test_a_bare_name_is_the_agents_own_organisations(runner, said, owner, repo):
    assert runner._full_repo_name(said, owner) == repo


def test_a_bare_name_with_no_organisation_is_asked_about(runner, monkeypatch, capsys):
    monkeypatch.setenv("CANOPY_REPO_WORKTREE_KEY", "k")
    monkeypatch.delenv("CANOPY_REPO_OWNER", raising=False)
    assert runner._repo_worktree_cli(["tools"]) == 1
    assert "owner/tools" in capsys.readouterr().err


def _as_before(runner, origins, name="canopy-web", key="sess-1"):
    """The box as an older runner left it: a clone and a checkout named by the bare name alone."""
    root = runner._repos_root()
    clone, path = root / ".clones" / f"{name}.git", root / name / key
    clone.parent.mkdir(parents=True)
    _git("clone", "-q", "--bare", str(origins / name), str(clone), cwd=root)
    _git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", cwd=clone)
    _git("fetch", "-q", cwd=clone)
    _git("worktree", "add", "-q", "--detach", str(path), "origin/main", cwd=clone)
    return clone, path


def test_a_conversation_keeps_the_checkout_and_work_it_had(runner, origins):
    old, path = _as_before(runner, origins)
    _git("checkout", "-qb", "feature", cwd=path)
    (path / "README.md").write_text("mine\n")
    assert runner.repo_worktree("dimagi-internal/canopy-web", "sess-1") == path
    assert not old.exists() and (path / "README.md").read_text() == "mine\n"
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=path) == "feature"
    # A new conversation's says the owner.
    assert runner.repo_worktree("dimagi-internal/canopy-web", "s2").parent.name == "dimagi-internal.canopy-web"


def test_another_organisations_repo_never_takes_over_an_old_clone(runner, origins, monkeypatch):
    old, path = _as_before(runner, origins)
    theirs = origins / "acme" / "canopy-web"
    theirs.parent.mkdir()
    _git("clone", "-q", str(origins / "canopy-web"), str(theirs), cwd=origins)
    (theirs / "README.md").write_text("acme's\n")
    _commit(theirs, "acme")
    monkeypatch.setattr(runner, "REPO_URL_TEMPLATE", str(origins / "{owner}" / "{repo}"))
    a = runner.repo_worktree("acme/canopy-web", "sess-1")
    assert a != path and (a / "README.md").read_text() == "acme's\n"
    assert old.is_dir() and (path / "README.md").read_text() == "v1\n"


def test_a_turn_is_handed_its_worktree_key(runner):
    assert runner._repo_worktree_env(_project_turn("sess-9"), "tid-0001") == {
        "CANOPY_REPO_WORKTREE_KEY": "sess-9", "CANOPY_REPO_OWNER": ""}
    assert runner._repo_worktree_env(
        {"agent_slug": "bot", "definition": {"source": "repo", "repo": "acme/bot"}}, "abcdef12-rest") == {
        "CANOPY_REPO_WORKTREE_KEY": "abcdef12", "CANOPY_REPO_OWNER": "acme"}


def test_the_helper_is_installed_on_path(runner, tmp_path):
    bindir = tmp_path / "bin"
    shim = runner._install_repo_worktree_shim(bindir)
    assert shim == bindir / "canopy-repo-worktree"
    body = shim.read_text()
    assert "repo-worktree" in body and str(runner.__file__) in body
    assert shim.stat().st_mode & 0o111


# ── the shared clone refuses commits ────────────────────────────────────────

def test_the_shared_clone_refuses_commits_and_says_where_to_go(runner, origins, tmp_path):
    shared = tmp_path / "opt-canopy-web"
    _git("clone", "-q", str(origins / "canopy-web"), str(shared), cwd=tmp_path)
    runner._guard_shared_clone(shared)
    (shared / "README.md").write_text("stray\n")
    res = subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                          "commit", "-qam", "stray"], cwd=shared, capture_output=True, text=True)
    assert res.returncode != 0
    assert "canopy-repo-worktree canopy-web" in res.stderr


def test_a_worktree_of_the_shared_clone_is_refused_when_it_is_made(runner, origins, tmp_path):
    shared = tmp_path / "opt-canopy-web"
    _git("clone", "-q", str(origins / "canopy-web"), str(shared), cwd=tmp_path)
    runner._guard_shared_clone(shared)
    res = subprocess.run(["git", "worktree", "add", "-b", "fix", str(tmp_path / "fix")],
                         cwd=shared, capture_output=True, text=True)
    assert res.returncode != 0
    assert "canopy-repo-worktree canopy-web" in res.stderr
    # The box's own checkouts in the clone still work.
    _git("checkout", "-q", "--detach", "origin/main", cwd=shared)


def test_guarding_a_missing_clone_is_a_no_op(runner, tmp_path):
    runner._guard_shared_clone(tmp_path / "absent")  # must not raise
