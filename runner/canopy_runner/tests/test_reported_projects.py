"""The runner reports the repos it can drive on its healthy heartbeat.

The box answers for itself: a `capabilities["projects"]` typed by a human at pairing
and never revisited would leave a turn at a repo the box HAS queued forever.

The property under test everywhere below is the absent-vs-empty distinction:
`None` means "I could not tell" and the server leaves its stored list alone;
`[]` means "I genuinely have none" and empties it. Sending `[]` when emdash is
merely unreadable would blank the list and make every repo turn on this runner
unclaimable — the `replace_reported_sessions` drift with a bigger blast radius.
"""
import sqlite3

import pytest

from canopy_runner import desktop, sessions


def _db(tmp_path, *names) -> str:
    path = tmp_path / "emdash4.db"
    conn = sqlite3.connect(str(path))
    conn.executescript("CREATE TABLE projects (id TEXT, name TEXT, path TEXT, deleted_at TEXT);")
    for i, n in enumerate(names):
        conn.execute("INSERT INTO projects VALUES (?,?,?,NULL)", (f"p{i}", n, f"/x/{n}"))
    conn.commit()
    conn.close()
    return str(path)


class _Cfg:
    def __init__(self, db):
        self.emdash_db = db


def test_reports_what_emdash_holds(tmp_path):
    cfg = _Cfg(_db(tmp_path, "canopy-web", "canopy"))
    assert sessions.reported_projects(cfg) == ["canopy", "canopy-web"]


@pytest.mark.parametrize("runtime", [desktop.CLAUDE_CLI, desktop.CLAUDE_DESKTOP])
def test_a_runtime_with_its_own_worktrees_reports_only_projects_it_can_open(tmp_path, monkeypatch, runtime):
    """Every reported project must be one `project_repo` finds: a turn claimed for any
    other fails here, and is retried here, while another runner could have served it."""
    db, repo = tmp_path / "emdash4.db", tmp_path / "ada"
    repo.mkdir()
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE projects (id TEXT, name TEXT, base_ref TEXT, repository_workspace_id TEXT, deleted_at TEXT);"
        "CREATE TABLE workspaces (id TEXT, path TEXT);")
    conn.executemany("INSERT INTO workspaces VALUES (?,?)", [("w1", str(repo)), ("w2", str(tmp_path / "gone"))])
    conn.executemany("INSERT INTO projects VALUES (?,?,NULL,?,NULL)",
                     [("p1", "ada", "w1"), ("p2", "muse", None), ("p3", "moved", "w2")])
    conn.commit()
    conn.close()
    cfg = _Cfg(str(db))
    monkeypatch.setattr(desktop, "_current", runtime)
    assert sessions.reported_projects(cfg) == ["ada"]
    assert desktop.project_repo(cfg, "ada")[0] == repo
    with pytest.raises(RuntimeError, match="not set up on this computer"):
        desktop.project_repo(cfg, "muse")
    # emdash's own runtime opens what emdash holds.
    monkeypatch.setattr(desktop, "_current", desktop.EMDASH)
    assert sessions.reported_projects(cfg) == ["ada", "moved", "muse"]


def test_reports_none_when_emdash_cannot_be_read(tmp_path, caplog):
    """NOT []. The whole safety property: an unreadable DB must leave the server's
    stored list alone, not blank it."""
    bad = tmp_path / "bad.db"
    sqlite3.connect(str(bad)).execute("CREATE TABLE projects (id TEXT)")  # no `name`
    assert sessions.reported_projects(_Cfg(str(bad))) is None


def test_reports_empty_for_a_box_with_no_emdash(tmp_path):
    """A missing DB is a true "no emdash here", and [] is the honest report —
    distinct from the unreadable case above, which is the point."""
    assert sessions.reported_projects(_Cfg(str(tmp_path / "nope.db"))) == []


def test_an_unreadable_read_is_logged_loudly(tmp_path, caplog):
    """This is the silent-degradation class `verify-emdash` exists for — it must
    not pass in silence, or a fleet-wide routing outage has no breadcrumb."""
    bad = tmp_path / "bad.db"
    sqlite3.connect(str(bad)).execute("CREATE TABLE projects (id TEXT)")
    with caplog.at_level("WARNING"):
        sessions.reported_projects(_Cfg(str(bad)))
    assert any("verify-emdash" in r.message for r in caplog.records)


# The heartbeat WIRING (that a healthy tick actually carries this) is asserted in
# test_main.py, on the proven run_once scaffolding — duplicating that harness here
# would test the stubs more than the runner.
