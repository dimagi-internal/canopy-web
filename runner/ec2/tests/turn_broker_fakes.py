"""The turn broker without root: a stand-in for `turn_broker.Host`, and an agent's folders to run in."""
from __future__ import annotations

import os
import pathlib
import subprocess


def fake_host(tb, run=None, calls: list | None = None):
    """A Host whose every user is this one. `calls` takes what was run and who was let in."""
    calls = [] if calls is None else calls

    def recorded(argv, **kw):
        calls.append(list(argv))
        return run(argv, **kw) if run else subprocess.CompletedProcess(argv, 0, "", "")

    class Fake(tb.Host):
        def user(self, name, home):
            return os.getuid(), os.getgid()

        def folder(self, path, uid, gid, mode):
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, mode)

        def give(self, path, uid, gid):
            calls.append(["give", str(path), uid])

        def open_to(self, path, runner_user):
            calls.append(["open_to", str(path), runner_user])

        def share(self, path, turn_user_name, runner_user, run=None):
            calls.append(["share", str(path), turn_user_name, runner_user])

        def egress(self, uid, runner_uid, locked):
            calls.append(["egress", uid, runner_uid, locked])

    host = Fake(recorded)
    host.calls = calls
    return host


def a_runner(tmp_path: pathlib.Path) -> dict:
    home = tmp_path / "home" / "cu-dimagi"
    home.mkdir(parents=True, exist_ok=True)
    return {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}


def a_session(tb, root: pathlib.Path, runner: dict, slug: str = "ada", name: str = "s-1") -> str:
    """A chat's folder of the agent's, as `adopt` leaves it. -> the cwd its turns run in."""
    tb.adopt(root, runner, slug, "session", name, grant=lambda *a: None)
    return f"{runner['home']}/work/sessions/{name}"
