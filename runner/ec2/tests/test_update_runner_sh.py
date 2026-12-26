"""The updater's decision procedure, driven for real.

`update_runner.sh` is a linear bash program whose whole content is WHICH commands
run against WHAT — invisible to any amount of reading it. So these run the real
script against a real git repo, with `curl` and the restart command faked on PATH,
and assert on the calls it makes.

The four verdicts mirror the laptop's `update.py` exactly (current | stale | busy |
unknown), and the two that look like edge cases are the load-bearing ones: a stale
busy-marker must NOT read as busy (that box is the one auto-update exists to
rescue), and either sha being empty must read as unknown (installing an empty sha
would be a reinstall loop against a target that does not exist).

"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
import time

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "update_runner.sh"
RUNNER_ID = "11111111-2222-3333-4444-555555555555"
GOOD_RUNNER = "#!/usr/bin/env python3\nprint('i am the new runner')\n"


def _git(repo: pathlib.Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(repo),
             "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"},
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


class Box:
    """A fake cloud box: runner home, a canopy-web clone, and stubbed commands."""

    def __init__(self, tmp_path: pathlib.Path):
        self.root = tmp_path
        self.home = tmp_path / "opt" / "canopy-runner"
        self.home.mkdir(parents=True)
        self.repo = tmp_path / "opt" / "canopy-web"
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        (self.home / "runner.env").write_text(
            "CANOPY_BASE_URL=https://labs.example/canopy\nCANOPY_TOKEN=tok\n"
        )
        (tmp_path / "state.json").write_text(json.dumps({"runner_id": RUNNER_ID}))
        self.curl_log = tmp_path / "curl.log"
        self.restart_log = tmp_path / "restart.log"
        self.api_body = tmp_path / "api.json"
        self.api_body.write_text("[]")
        self._write_stub("curl", f'echo "$@" >> "{self.curl_log}"\ncat "{self.api_body}"\n')
        self._write_stub("fake-restart", f'echo "$@" >> "{self.restart_log}"\n')
        (tmp_path / "etc-needrestart" / "conf.d").mkdir(parents=True)
        self.needrestart_conf = tmp_path / "etc-needrestart" / "conf.d" / "50-canopy-runner.conf"
        (tmp_path / "etc-tmpfiles").mkdir()
        self.tmpfiles_conf = tmp_path / "etc-tmpfiles" / "tmp.conf"
        # The pre-several-runners user's home, the volume's fill and its processes: stubbed,
        # so a test never measures, or deletes from, the machine it runs on.
        self.legacy_home = tmp_path / "legacy-home"
        self.legacy_home.mkdir()
        self.disk_pct = tmp_path / "disk-pct"
        self.disk_pct.write_text("10")
        self.disk_avail_kb = tmp_path / "disk-avail-kb"
        self.disk_avail_kb.write_text("90000000")
        self._write_stub("df", f'echo "Filesystem 1024-blocks Used Available Capacity Mounted"\n'
                               f'echo "/dev/root 100 10 $(cat "{self.disk_avail_kb}") '
                               f'$(cat "{self.disk_pct}")% /"\n')
        self.systemd_run_log = tmp_path / "systemd-run.log"
        self.systemd_run_fails = tmp_path / "systemd-run-fails"
        self._write_stub("systemd-run", f'echo "$@" >> "{self.systemd_run_log}"\n[ ! -e "{self.systemd_run_fails}" ]\n')
        self.legacy_busy = tmp_path / "legacy-busy"
        self._write_stub("pgrep", f'[ -e "{self.legacy_busy}" ]\n')
        # gcloud: a fake installer, so no test ever runs apt (a CI runner has
        # passwordless sudo and would really install it).
        self.gcloud = tmp_path / "usr-bin" / "gcloud"
        self.gcloud_log = tmp_path / "gcloud-install.log"
        self.gcloud_fails = tmp_path / "gcloud-fails"
        self._write_stub("fake-gcloud-install",
                         f'echo install >> "{self.gcloud_log}"\n'
                         f'[ -e "{self.gcloud_fails}" ] && exit 1\n'
                         f'mkdir -p "{self.gcloud.parent}" && printf "#!/bin/sh\\n" > "{self.gcloud}" '
                         f'&& chmod +x "{self.gcloud}"\n')
        # node: a fake binary reporting the major in node-major, and a fake installer
        # that moves it to the fleet's line, so no test ever runs apt either.
        self.node_major = tmp_path / "node-major"
        self.node_major.write_text("24")
        self.node_log = tmp_path / "node-install.log"
        self.node_fails = tmp_path / "node-fails"
        self._write_stub("fake-node", f'cat "{self.node_major}"\n')
        self._write_stub("fake-node-install",
                         f'echo install >> "{self.node_log}"\n'
                         f'[ -e "{self.node_fails}" ] && exit 1\n'
                         f'echo 24 > "{self.node_major}"\n')
        # browser libraries: what is missing lives in a file; the fake installer empties it.
        self.libs_missing = tmp_path / "libs-missing"
        self.libs_missing.write_text("")
        self.libs_log = tmp_path / "libs-install.log"
        self.libs_fails = tmp_path / "libs-fails"
        self._write_stub("fake-libs-missing", f'cat "{self.libs_missing}"\n')
        self._write_stub("fake-libs-install",
                         f'echo "$@" >> "{self.libs_log}"\n'
                         f'[ -e "{self.libs_fails}" ] && exit 1\n'
                         f': > "{self.libs_missing}"\n')
        self.seed_repo(GOOD_RUNNER)

    def env(self) -> dict:
        """What every run sets beside its own variables: the root-level files go here."""
        return {"NEEDRESTART_CONF": str(self.needrestart_conf), "PRIV_CMD": "",
                "TMPFILES_CONF": str(self.tmpfiles_conf), "LEGACY_HOME": str(self.legacy_home),
                "DISK_USAGE_ROOT": str(self.root), "GCLOUD_PATH": str(self.gcloud),
                "GCLOUD_INSTALLER": str(self.bin / "fake-gcloud-install"),
                "NODE_BIN": str(self.bin / "fake-node"),
                "NODE_INSTALLER": str(self.bin / "fake-node-install"),
                "BROWSER_LIBS_MISSING": str(self.bin / "fake-libs-missing"),
                "BROWSER_LIBS_INSTALLER": str(self.bin / "fake-libs-install")}

    def _write_stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    # -- setup helpers --
    def seed_repo(self, runner_source: str) -> str:
        """Commit `runner_source` as runner/ec2/cloud_runner.py; return the sha.

        `--allow-empty` so re-seeding identical content still advances HEAD, and
        the sha returned is PATH-SCOPED — the same `git log -1 -- <paths>` the
        script and deploy-labs.yml both run. That is the point of the whole
        scheme: HEAD moves on every canopy-web commit, this does not.
        """
        first = not self.repo.exists()
        src = self.repo / "runner" / "ec2"
        src.mkdir(parents=True, exist_ok=True)
        (src / "cloud_runner.py").write_text(runner_source)
        (src / "bootstrap_agents.sh").write_text("#!/bin/bash\n")
        (src / "update_runner.sh").write_text("#!/bin/bash\n")
        if first:
            _git(self.repo.parent, "init", "-q", "-b", "main", "canopy-web")
            # The clone is its own GitHub: `origin`'s main is this repo's main, so
            # what is committed here is "on main" once the updater fetches it.
            _git(self.repo, "remote", "add", "origin", str(self.repo))
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", "runner")
        return _git(self.repo, "log", "-1", "--format=%H", "--",
                    "runner/ec2/cloud_runner.py", "runner/ec2/bootstrap_agents.sh",
                    "runner/ec2/update_runner.sh")

    def stamp(self, sha: str, committed_at: int = 1) -> None:
        (self.home / "build-info.json").write_text(
            json.dumps({"sha": sha, "committed_at": committed_at})
        )

    def expect(self, sha: str) -> None:
        """What the control plane says this runner SHOULD be running."""
        self.api_body.write_text(json.dumps(
            [{"id": RUNNER_ID, "name": "cloud-ec2-1", "expected_code_sha": sha}]
        ))

    def busy(self, count: int, age_seconds: float = 0.0) -> None:
        (self.home / "in-flight").write_text(
            json.dumps({"count": count, "at": time.time() - age_seconds})
        )

    @property
    def installed(self) -> str:
        target = self.home / "cloud_runner.py"
        return target.read_text() if target.exists() else ""

    @property
    def restarted(self) -> bool:
        return self.restart_log.exists()

    # -- run it --
    def run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), *args], capture_output=True, text=True,
            env={
                "PATH": f"{self.bin}:/usr/bin:/bin",
                "HOME": str(self.root),
                "RUNNER_HOME": str(self.home),
                "CANOPY_WEB_REPO_DIR": str(self.repo),
                "STATE_FILE": str(self.root / "state.json"),
                "RESTART_CMD": str(self.bin / "fake-restart"),
                "RUNNERS_FILE": str(self.root / "no-runners.json"),
                **self.env(),
            },
        )


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def test_a_runner_machines_own_runner_list_is_never_read(box, tmp_path, monkeypatch):
    """The suite also runs ON runner machines, whose list of runners the script reads by default:
    with it, every single-runner test here would run as that machine's several runners."""
    machine = tmp_path / "machine-etc"
    machine.mkdir()
    (machine / "runners.json").write_text(json.dumps({"box": "real", "runners": []}))
    default = "/etc/canopy-runner"
    assert default in SCRIPT.read_text()
    script = tmp_path / "update_runner.sh"
    script.write_text(SCRIPT.read_text().replace(default, str(machine)))
    monkeypatch.setitem(globals(), "SCRIPT", script)
    sha = box.seed_repo(GOOD_RUNNER)
    box.stamp(sha)
    box.expect(sha)
    out = box.run("--check")
    assert out.stdout.startswith("current"), out.stdout + out.stderr


# --- the four verdicts ------------------------------------------------------
def test_current_when_the_stamp_matches_the_deployed_sha(box):
    sha = box.seed_repo(GOOD_RUNNER)
    box.stamp(sha)
    box.expect(sha)
    out = box.run("--check")
    assert out.stdout.startswith("current"), out.stdout
    assert out.returncode == 0


def test_stale_when_they_differ_and_nothing_is_in_flight(box):
    sha = box.seed_repo(GOOD_RUNNER)
    box.stamp("0" * 40)
    box.expect(sha)
    assert box.run("--check").stdout.startswith("stale")


def test_busy_while_a_turn_is_in_flight(box):
    sha = box.seed_repo(GOOD_RUNNER)
    box.stamp("0" * 40)
    box.expect(sha)
    box.busy(count=1)
    assert box.run("--check").stdout.startswith("busy")


def test_a_stale_marker_does_not_read_as_busy(box):
    # THE case auto-update exists for: a daemon that stopped writing the marker is
    # stopped, wedged or crash-looping — not busy. Treating it as busy would leave
    # exactly the broken boxes un-rescuable, forever.
    sha = box.seed_repo(GOOD_RUNNER)
    box.stamp("0" * 40)
    box.expect(sha)
    box.busy(count=4, age_seconds=600)
    assert box.run("--check").stdout.startswith("stale")


def test_unknown_when_the_box_has_no_stamp(box):
    box.expect(box.seed_repo(GOOD_RUNNER))
    assert box.run("--check").stdout.startswith("unknown")


def test_unknown_when_the_server_expects_nothing(box):
    # A dev image bakes in no expectation. Empty means UNKNOWN, never "different".
    box.stamp("abc123")
    box.expect("")
    assert box.run("--check").stdout.startswith("unknown")


def test_unknown_when_this_runner_is_not_in_the_fleet_list(box):
    # Retired, or invisible to this token. Reinstalling would not fix either.
    box.stamp("abc123")
    box.api_body.write_text(json.dumps([{"id": "someone-else", "expected_code_sha": "x" * 40}]))
    assert box.run("--check").stdout.startswith("unknown")


def test_unknown_when_the_control_plane_is_unreachable(box):
    box.stamp("abc123")
    box._write_stub("curl", "exit 7\n")
    out = box.run("--check")
    assert out.stdout.startswith("unknown")
    assert out.returncode == 0


# --- installing -------------------------------------------------------------
def test_stale_and_idle_installs_the_expected_sha_and_restarts(box):
    box.stamp("0" * 40)
    sha = box.seed_repo("#!/usr/bin/env python3\nprint('shipped')\n")
    box.expect(sha)

    out = box.run()
    assert out.returncode == 0, out.stderr
    assert "print('shipped')" in box.installed
    assert box.restarted
    assert "canopy-runner.service" in box.restart_log.read_text()

    stamped = json.loads((box.home / "build-info.json").read_text())
    assert stamped["sha"] == sha
    assert stamped["ref"] == sha
    # Re-stamped means the very next check reads `current` — without it the box
    # would reinstall and restart every 30 minutes, forever.
    assert box.run("--check").stdout.startswith("current")


def test_current_installs_nothing(box):
    sha = box.seed_repo(GOOD_RUNNER)
    box.stamp(sha)
    box.expect(sha)
    box.run()
    assert box.installed == ""
    assert not box.restarted


def test_busy_installs_nothing(box):
    sha = box.seed_repo(GOOD_RUNNER)
    box.stamp("0" * 40)
    box.expect(sha)
    box.busy(count=2)
    box.run()
    assert box.installed == ""
    assert not box.restarted


def test_it_refuses_to_install_a_file_that_does_not_parse(box):
    # systemd's ExecStart points straight at this file: a truncated or broken copy
    # is a box that will not boot. Better to stay stale than to install that.
    box.stamp("0" * 40)
    (box.home / "cloud_runner.py").write_text("# the working runner\n")
    sha = box.seed_repo("def broken(:\n  syntax error\n")
    box.expect(sha)

    out = box.run()
    assert "REFUSING" in out.stdout
    assert box.installed == "# the working runner\n"
    assert not box.restarted
    assert not (box.home / "cloud_runner.py.new").exists()


def test_github_unreadable_is_retried_not_refused(box):
    # Main could not be read this tick: survivable and self-correcting, so log it
    # and wait for the next cycle rather than shouting every 30 minutes.
    box.stamp("0" * 40)
    box.expect(box.seed_repo(GOOD_RUNNER))
    _git(box.repo, "remote", "set-url", "origin", str(box.root / "gone"))
    out = box.run()
    assert "will retry" in out.stdout
    assert box.installed == "" and not box.restarted
    assert _decision(box)["verdict"] == "failed"


# --- only commits on main ---------------------------------------------------
#
# canopy-web names the sha; the box decides whether it is runner code. Only a
# commit on canopy-web's main is: anything else is refused, the running code
# stays, and the refusal is the tick's decision (reported as the `update` check).
def _decision(box) -> dict:
    return json.loads((box.home / "update-last.json").read_text())


def _off_main(box, source: str, ref: str = "refs/pull/7/head") -> str:
    """A commit the clone can resolve but main does not contain (a PR head)."""
    main = _git(box.repo, "rev-parse", "HEAD")
    _git(box.repo, "checkout", "-q", "--detach")
    (box.repo / "runner" / "ec2" / "cloud_runner.py").write_text(source)
    _git(box.repo, "commit", "-qam", "not on main")
    sha = _git(box.repo, "rev-parse", "HEAD")
    _git(box.repo, "update-ref", ref, sha)
    _git(box.repo, "checkout", "-q", main)
    return sha


def test_a_commit_that_is_not_on_main_is_refused(box):
    box.seed_repo(GOOD_RUNNER)
    (box.home / "cloud_runner.py").write_text("# the working runner\n")
    box.stamp("0" * 40)
    box.expect(_off_main(box, "#!/usr/bin/env python3\nprint('not from main')\n"))

    out = box.run()
    assert out.returncode == 0, out.stderr
    assert "REFUSING" in out.stdout and "not on canopy-web's main" in out.stdout
    assert box.installed == "# the working runner\n"
    assert not box.restarted
    assert json.loads((box.home / "build-info.json").read_text())["sha"] == "0" * 40
    assert _decision(box)["verdict"] == "refused"


def test_a_sha_main_does_not_have_anywhere_is_refused(box):
    box.seed_repo(GOOD_RUNNER)
    box.stamp("0" * 40)
    box.expect("f" * 40)
    out = box.run()
    assert "REFUSING" in out.stdout
    assert not box.restarted
    assert _decision(box)["verdict"] == "refused"


@pytest.mark.parametrize("named", [
    "+refs/pull/7/head:refs/remotes/origin/main",   # a refspec, not a commit
    "--upload-pack=touch pwned",                     # an option, not a commit
    "main",                                          # a branch name
    "ABCDEF" + "0" * 34,                             # not lower-case hex
])
def test_what_is_not_a_commit_id_is_refused_and_never_fetched(box, named):
    box.seed_repo(GOOD_RUNNER)
    main = _git(box.repo, "rev-parse", "HEAD")
    off = _off_main(box, "#!/usr/bin/env python3\nprint('x')\n")
    box.stamp("0" * 40)
    box.expect(named)
    out = box.run()
    assert "REFUSING" in out.stdout and "not a full commit id" in out.stdout
    assert not box.restarted
    assert _git(box.repo, "rev-parse", "origin/main") == main != off
    assert not (box.root / "pwned").exists()
    assert _decision(box)["verdict"] == "refused"


def test_the_updater_fetches_only_main_never_the_named_sha(box):
    box.stamp("0" * 40)
    box.expect(box.seed_repo(GOOD_RUNNER))
    gitlog = box.root / "git.log"
    box._write_stub("git", f'[ "$1" = "-C" ] && echo "$*" >> "{gitlog}"\nexec /usr/bin/git "$@"\n')
    assert box.run().returncode == 0
    fetches = [ln for ln in gitlog.read_text().splitlines() if " fetch " in ln]
    assert fetches
    assert all(ln.endswith("origin +refs/heads/main:refs/remotes/origin/main") for ln in fetches), fetches


def test_a_shallow_clone_deepens_main_to_find_an_older_deployed_sha(box):
    deployed = box.seed_repo("#!/usr/bin/env python3\nprint('deployed')\n")
    box.seed_repo(GOOD_RUNNER)          # main moved on since
    upstream = box.repo
    box.repo = box.root / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{upstream}", str(box.repo)], check=True)
    box.stamp("0" * 40)
    box.expect(deployed)
    out = box.run()
    assert out.returncode == 0, out.stderr
    assert "print('deployed')" in box.installed
    assert _decision(box)["verdict"] == "installed"


# --- the read-only rule -----------------------------------------------------
def test_the_updater_never_writes_to_the_control_plane(box):
    # A heartbeat from this second process would stamp the runner ONLINE and
    # overwrite the provenance the real daemon reports — forging liveness for a
    # daemon that may be dead. It must only ever GET.
    box.stamp("0" * 40)
    box.expect(box.seed_repo(GOOD_RUNNER))
    box.run()
    calls = box.curl_log.read_text()
    assert "runners/" in calls
    assert "-X POST" not in calls and "--data" not in calls and "-d " not in calls
    assert "heartbeat" not in calls


# --- deliberate overrides ---------------------------------------------------
def test_ref_installs_something_else_on_purpose(box):
    sha = box.seed_repo("#!/usr/bin/env python3\nprint('branch build')\n")
    box.stamp("0" * 40)
    box.expect("0" * 40)  # the server thinks this box is current
    out = box.run("--ref", sha)
    assert out.returncode == 0, out.stderr
    assert "print('branch build')" in box.installed
    assert box.restarted


# --- the credentials refresh runs under the RUNNER'S env ----------------------
#
# canopy-runner.service loads runner.env; canopy-runner-update.service does not.
# So the --credentials-only pass — whose whole purpose is to pick up a credential
# set in canopy-web — ran with no GOG_KEYRING_PASSWORD and no CANOPY_TOKEN, saw
# every mailbox as dead, and re-reported that to the control plane every 30 min
# ("no gog token anywhere" for an agent, seconds before the service start reads
# its vault AND its canopy-web token).
def test_the_credentials_refresh_sees_the_runners_env(box):
    (box.home / "runner.env").write_text(
        "CANOPY_BASE_URL=https://labs.example/canopy\nCANOPY_TOKEN=tok\n"
        "GOG_KEYRING_PASSWORD=kp\n"
    )
    sha = box.seed_repo(GOOD_RUNNER)   # seed FIRST — it rewrites bootstrap_agents.sh
    seen = box.root / "bootstrap-env.txt"
    stub = box.repo / "runner" / "ec2" / "bootstrap_agents.sh"
    stub.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "args=$*" "CANOPY_TOKEN=${{CANOPY_TOKEN:-}}" '
        f'"GOG_KEYRING_PASSWORD=${{GOG_KEYRING_PASSWORD:-}}" > "{seen}"\n'
    )
    stub.chmod(0o755)
    box.stamp(sha)
    box.expect(sha)          # current → nothing to install, refresh still runs
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert seen.exists(), "the credentials-only pass did not run"
    lines = seen.read_text().splitlines()
    assert "args=--credentials-only" in lines
    assert "CANOPY_TOKEN=tok" in lines, "no token → no vault config, no canopy-web token"
    assert "GOG_KEYRING_PASSWORD=kp" in lines, "no keyring password → every mailbox reads as dead"


def test_a_moved_box_calls_its_new_address_not_runner_envs(box):
    # runner.env is re-rendered from the stack parameter (the OLD address) on every
    # start; the runner records a move in base_url.override. The timer must read
    # the override too, or it calls the address canopy has left every 30 minutes.
    (box.home / "base_url.override").write_text("https://new.example\n")
    sha = box.seed_repo(GOOD_RUNNER)
    seen = box.root / "bootstrap-env.txt"
    stub = box.repo / "runner" / "ec2" / "bootstrap_agents.sh"
    stub.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "CANOPY_BASE_URL=${{CANOPY_BASE_URL:-}}" '
        f'"CANOPY_WEB_API_URL=${{CANOPY_WEB_API_URL:-}}" > "{seen}"\n'
    )
    stub.chmod(0o755)
    box.stamp(sha)
    box.expect(sha)
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert "https://new.example/api/harness/runners/" in box.curl_log.read_text()
    assert "labs.example" not in box.curl_log.read_text()
    lines = seen.read_text().splitlines()
    assert "CANOPY_BASE_URL=https://new.example" in lines
    assert "CANOPY_WEB_API_URL=https://new.example" in lines


# If runner.env's CANOPY_TOKEN (a person's PAT) is revoked, every expected_sha read
# comes back empty — "unknown", so the box stops updating — and the refresh's roster
# read is refused, so only the AGENT_SLUGS fallback is refreshed. The box's own
# runner token (shared by cloud_runner.py) comes first.
def _share_token(box, token: str, expires_in: float) -> None:
    (box.home / "runner-token.json").write_text(
        json.dumps({"access_token": token, "expires_at": time.time() + expires_in}))


def _record_refresh_token(box) -> pathlib.Path:
    seen = box.root / "bootstrap-env.txt"
    stub = box.repo / "runner" / "ec2" / "bootstrap_agents.sh"
    stub.write_text("#!/bin/bash\n"
                    f'printf "%s\\n" "CANOPY_TOKEN=${{CANOPY_TOKEN:-}}" > "{seen}"\n')
    stub.chmod(0o755)
    return seen


def test_the_updater_reads_as_the_box_when_it_has_a_runner_token(box):
    sha = box.seed_repo(GOOD_RUNNER)
    seen = _record_refresh_token(box)
    box.stamp(sha)
    box.expect(sha)
    _share_token(box, "crt_box", 3600)
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert "Bearer crt_box" in box.curl_log.read_text()
    assert "Bearer tok" not in box.curl_log.read_text()
    assert "CANOPY_TOKEN=crt_box" in seen.read_text().splitlines()


def test_an_expired_runner_token_falls_back_to_runner_envs(box):
    sha = box.seed_repo(GOOD_RUNNER)
    seen = _record_refresh_token(box)
    box.stamp(sha)
    box.expect(sha)
    _share_token(box, "crt_old", 30)   # inside the 120 s margin: treated as gone
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert "Bearer tok" in box.curl_log.read_text()
    assert "CANOPY_TOKEN=tok" in seen.read_text().splitlines()


def test_an_override_that_is_not_https_is_ignored(box):
    (box.home / "base_url.override").write_text("http://evil.example\n")
    sha = box.seed_repo(GOOD_RUNNER)
    box.stamp(sha)
    box.expect(sha)
    box.run("--check")
    assert "https://labs.example/canopy/api/harness/runners/" in box.curl_log.read_text()


def test_every_run_moves_origin_main_so_the_shim_runs_the_newest_updater(box):
    # fetch_commit fetches the deployed commit BY SHA, which leaves origin/main
    # where it was — and origin/main is what the shim runs. cloud-ec2-2 ran a
    # a stale updater because of it.
    upstream = box.root / "upstream"
    subprocess.run(["git", "clone", "-q", str(box.repo), str(upstream)], check=True)
    _git(upstream, "checkout", "-q", "-B", "main")  # CI's git may default to master
    _git(box.repo, "remote", "set-url", "origin", str(upstream))
    _git(box.repo, "fetch", "-q", "origin")
    (upstream / "marker").write_text("new\n")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-q", "-m", "newer main")
    newest = _git(upstream, "rev-parse", "HEAD")
    box.run()
    assert _git(box.repo, "rev-parse", "origin/main") == newest


# --- the updater itself ships by deploy -------------------------------------
#
# The shim reads update_runner.sh from the clone's origin/main WITHOUT fetching;
# origin/main only moves when the install path runs, and that only happens when a
# SHA_PATHS file changes. With update_runner.sh absent from the list, an updater-
# only change never reaches a box (merged, and the next tick still runs the
# old script). The two lists — here and in deploy-labs.yml — must agree, and both
# must name the updater.
def test_the_updater_is_in_both_sha_path_lists_and_they_agree():
    script = SCRIPT.read_text()
    m = re.search(r'^SHA_PATHS=\((.*)\)$', script, re.M)
    assert m, "SHA_PATHS not found in update_runner.sh"
    script_paths = re.findall(r'"([^"]+)"', m.group(1))
    workflow = (SCRIPT.parent.parent.parent / ".github" / "workflows" / "deploy-labs.yml").read_text()
    m2 = re.search(r'^\s*PATHS="([^"]+)"', workflow, re.M)
    assert m2, "cloud_sha PATHS not found in deploy-labs.yml"
    workflow_paths = m2.group(1).split()
    assert script_paths == workflow_paths, "the script and the deploy compute the sha over different files"
    assert "runner/ec2/update_runner.sh" in script_paths, "an updater-only change must be a deploy"


def test_a_change_to_the_updater_alone_moves_the_deployed_sha(box):
    before = box.seed_repo(GOOD_RUNNER)
    (box.repo / "runner" / "ec2" / "update_runner.sh").write_text("#!/bin/bash\n# changed\n")
    _git(box.repo, "add", "-A")
    _git(box.repo, "commit", "-q", "-m", "updater only")
    after = _git(box.repo, "log", "-1", "--format=%H", "--",
                 "runner/ec2/cloud_runner.py", "runner/ec2/bootstrap_agents.sh",
                 "runner/ec2/update_runner.sh")
    assert after != before


# --- the box's own credential (keyless runners) -------------------------------
#
# If the owner's PAT in runner.env is revoked, the daemon carries on with its
# device-key runner token; a script that kept GETting with the PAT would read 401 as
# `unknown` and install nothing while the daemon nudges it every ten minutes.
KEYLESS_RUNNER = (
    "#!/usr/bin/env python3\n"
    "print('import-time noise that must never read as a token')\n"
    "BASE_URL = ''\n"
    "_RUNNER_TOKEN = {'raw': ''}\n"
    "def _log(msg):\n"
    "    print(msg)\n"
    "def _exchange_device_proof(runner_id):\n"
    "    _log('keyless: signed in')\n"
    f"    if runner_id != {RUNNER_ID!r} or not BASE_URL.startswith('https://'):\n"
    "        return False\n"
    "    _RUNNER_TOKEN['raw'] = 'crt_box'\n"
    "    return True\n"
)


def _only_accepts(box, token: str) -> None:
    """canopy-web refusing every bearer but `token` (curl -f exits 22 on a 401)."""
    box._write_stub(
        "curl",
        f'echo "$@" >> "{box.curl_log}"\n'
        f'case "$*" in *"Bearer {token}"*) cat "{box.api_body}" ;; *) exit 22 ;; esac\n',
    )


def test_a_revoked_pat_does_not_stall_a_box_with_an_approved_device_key(box):
    (box.home / "cloud_runner.py").write_text(KEYLESS_RUNNER)
    box.stamp("0" * 40)
    sha = box.seed_repo(GOOD_RUNNER)
    box.expect(sha)
    _only_accepts(box, "crt_box")
    assert box.run("--check").stdout.startswith(f"stale expected={sha}")
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert "i am the new runner" in box.installed
    assert box.restarted


def test_no_device_key_falls_back_to_the_pat(box):
    # An installed runner that predates keyless (or a key not yet approved).
    (box.home / "cloud_runner.py").write_text(GOOD_RUNNER)
    box.stamp("abc123")
    box.expect("f" * 40)
    _only_accepts(box, "tok")
    assert box.run("--check").stdout.startswith("stale")


def test_an_unknown_verdict_says_why(box):
    (box.home / "cloud_runner.py").write_text(KEYLESS_RUNNER)
    box.stamp("abc123")
    box.expect("f" * 40)
    _only_accepts(box, "nobody")
    out = box.run("--check")
    assert out.stdout.startswith("unknown")
    assert "unknown because" in out.stderr
    assert "runner token" in out.stderr and "CANOPY_TOKEN" in out.stderr
    assert "crt_box" not in out.stdout + out.stderr, "a token must never reach the journal"


def test_the_credentials_refresh_mints_a_token_when_the_daemon_shared_none(box):
    sha = box.seed_repo(GOOD_RUNNER)
    (box.home / "cloud_runner.py").write_text(KEYLESS_RUNNER)
    seen = box.root / "bootstrap-env.txt"
    stub = box.repo / "runner" / "ec2" / "bootstrap_agents.sh"
    stub.write_text(f'#!/bin/bash\nprintf "%s\\n" "CANOPY_TOKEN=${{CANOPY_TOKEN:-}}" > "{seen}"\n')
    stub.chmod(0o755)
    box.stamp(sha)
    box.expect(sha)
    _only_accepts(box, "crt_box")
    assert box.run().returncode == 0
    assert "CANOPY_TOKEN=crt_box" in seen.read_text().splitlines()


# --- a machine of several runners --------------------------------------------
#
# One install for every runner, deferred while ANY runner has a turn in flight, every
# `canopy-runner@*` restarted (and the KMS broker), and each runner's credentials
# refreshed AS that runner.

class RunnersBox(Box):
    RUNNERS = ("dimagi", "agent-eva")

    def __init__(self, tmp_path: pathlib.Path):
        super().__init__(tmp_path)
        self.etc = tmp_path / "etc"
        self.etc.mkdir()
        runners = []
        for i, uid in enumerate(self.RUNNERS):
            home = tmp_path / "home" / f"cu-{uid}"
            (home / ".canopy-runner").mkdir(parents=True)
            (home / ".canopy-cloud-runner.json").write_text(json.dumps({"runner_id": RUNNER_ID}))
            (home / ".canopy-runner" / "runner-token.json").write_text(json.dumps(
                {"access_token": f"crt_{uid}", "expires_at": time.time() + 3600}))
            src = home / ".canopy-runner" / "src" / "runner" / "ec2"
            src.mkdir(parents=True)
            (src / "bootstrap_agents.sh").write_text(
                f'#!/bin/bash\necho "$CANOPY_TOKEN $1" > "{home}/refreshed-with"\n')
            (src / "bootstrap_agents.sh").chmod(0o755)
            kind, agent = ("agent", "eva") if uid.startswith("agent-") else ("tree", "")
            (self.etc / f"{uid}.env").write_text(
                f"CANOPY_RUNNER_INSTANCE={uid}\nCANOPY_SERVES_KIND={kind}\nCANOPY_SERVES_AGENT={agent}\nHOME={home}\n")
            runners.append({"id": uid, "user": f"cu-{uid}", "home": str(home), "uid": 2001 + i})
        (self.etc / "runners.json").write_text(json.dumps({"box": "cloud-ec2-9", "runners": runners}))
        (self.etc / "box.env").write_text(
            "CANOPY_BASE_URL=https://labs.example/canopy\nRUNNERS=tree:dimagi,agent:eva\n")
        self.systemctl_log = tmp_path / "systemctl.log"
        self._write_stub("fake-systemctl", f'echo "$*" >> "{self.systemctl_log}"\n')
        self.as_runner_log = tmp_path / "as-runner.log"
        # Records its argv, then runs the command as runuser would (minus the user).
        self._write_stub("fake-as-runner", f'echo "$*" | tr "\\n" " " >> "{self.as_runner_log}"; echo >> "{self.as_runner_log}"\nshift 2\nexec "$@"\n')

    def home_of(self, uid: str) -> pathlib.Path:
        return self.root / "home" / f"cu-{uid}"

    def busy_runner(self, uid: str, count: int, age_seconds: float = 0.0) -> None:
        (self.home_of(uid) / ".canopy-runner" / "in-flight").write_text(
            json.dumps({"count": count, "at": time.time() - age_seconds}))

    def run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), *args], capture_output=True, text=True,
            env={"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.root),
                 "RUNNER_HOME": str(self.home), "CANOPY_WEB_REPO_DIR": str(self.repo),
                 "RESTART_CMD": str(self.bin / "fake-restart"), "RUNNERS_FILE": str(self.etc / "runners.json"),
                 "BOX_ENV_FILE": str(self.etc / "box.env"), "RUNNER_ETC": str(self.etc),
                 "AS_RUNNER": str(self.bin / "fake-as-runner"),
                 "SYSTEMCTL": str(self.bin / "fake-systemctl"),
                 **self.env()})


@pytest.fixture
def runners_box(tmp_path):
    return RunnersBox(tmp_path)


def test_runners_one_install_restarts_every_runner_and_the_broker(runners_box):
    runners_box.stamp("0" * 40)
    sha = runners_box.seed_repo("#!/usr/bin/env python3\nprint('shipped to every runner')\n")
    runners_box.expect(sha)
    out = runners_box.run()
    assert out.returncode == 0, out.stderr
    assert "shipped to every runner" in runners_box.installed
    restarted = runners_box.restart_log.read_text()
    assert "canopy-runner@*.service" in restarted and "canopy-kms-broker.service" in restarted
    # Root's setup first, so what the new code sets up is in place before its runners start.
    assert runners_box.systemctl_log.read_text().splitlines() == ["restart canopy-runners.service"]
    # It read the fleet list with a RUNNER's own token, never a PAT.
    assert "Bearer crt_dimagi" in runners_box.curl_log.read_text()


def test_runners_every_runner_in_flight_defers_the_install(runners_box):
    runners_box.stamp("0" * 40)
    runners_box.expect(runners_box.seed_repo(GOOD_RUNNER))
    runners_box.busy_runner("dimagi", 2)
    runners_box.busy_runner("agent-eva", 1)
    assert runners_box.run("--check").stdout.startswith("busy")
    assert runners_box.run().returncode == 0
    assert not runners_box.restarted
    # A runner whose marker went stale is not busy (it is the one to rescue).
    runners_box.busy_runner("agent-eva", 3, age_seconds=600)
    assert runners_box.run("--check").stdout.startswith("stale")


def _restarts(box) -> list[str]:
    return box.restart_log.read_text().splitlines() if box.restarted else []


def test_runners_one_busy_runner_does_not_hold_back_an_idle_one(runners_box):
    # An idle runner must not sit for hours on a stale canopy because its
    # neighbour on the machine always has a turn in flight.
    runners_box.stamp("0" * 40)
    sha = runners_box.seed_repo(GOOD_RUNNER)
    runners_box.expect(sha)
    runners_box.busy_runner("dimagi", 1)
    assert runners_box.run("--check").stdout.startswith("stale")
    out = runners_box.run()
    assert out.returncode == 0, out.stderr
    assert runners_box.installed == GOOD_RUNNER
    # Only the idle runner; never root's setup (every runner Requires it) or the broker.
    assert _restarts(runners_box) == ["canopy-runner@agent-eva.service"]
    assert not runners_box.systemctl_log.exists()
    assert (runners_box.home / "restart-owed").read_text().split() == ["dimagi"]
    # The busy runner's credentials are left alone; the idle one's are refreshed.
    assert not (runners_box.home_of("dimagi") / "refreshed-with").exists()
    assert (runners_box.home_of("agent-eva") / "refreshed-with").exists()


def test_runners_an_owed_runner_restarts_on_the_first_tick_it_is_idle(runners_box):
    runners_box.stamp("0" * 40)
    runners_box.expect(runners_box.seed_repo(GOOD_RUNNER))
    runners_box.busy_runner("dimagi", 1)
    runners_box.run()
    runners_box.restart_log.unlink()
    # Still busy: nothing.
    runners_box.run()
    assert not runners_box.restarted
    # dimagi idle, eva (already on the new code) now busy: only dimagi restarts,
    # and root's setup stays owed with no runner left on the old bytes.
    runners_box.busy_runner("dimagi", 0)
    runners_box.busy_runner("agent-eva", 1)
    assert runners_box.run("--check").stdout.startswith("current")
    runners_box.run()
    assert _restarts(runners_box) == ["canopy-runner@dimagi.service"]
    assert not runners_box.systemctl_log.exists()
    assert (runners_box.home / "restart-owed").read_text().split() == []
    # The whole box idle: root's setup, every runner and the broker, once.
    runners_box.restart_log.unlink()
    runners_box.busy_runner("agent-eva", 0)
    runners_box.run()
    assert "canopy-runner@*.service" in runners_box.restart_log.read_text()
    assert runners_box.systemctl_log.read_text().splitlines() == ["restart canopy-runners.service"]
    assert not (runners_box.home / "restart-owed").exists()
    runners_box.restart_log.unlink()
    runners_box.run()
    assert not runners_box.restarted


def test_runners_each_refreshes_its_credentials_as_itself(runners_box):
    sha = runners_box.seed_repo(GOOD_RUNNER)
    runners_box.stamp(sha)
    runners_box.expect(sha)
    assert runners_box.run().returncode == 0
    lines = runners_box.as_runner_log.read_text().splitlines()
    assert len(lines) == 2
    for uid, line in zip(runners_box.RUNNERS, lines):
        assert line.startswith(f"cu-{uid} -- env -i CANOPY_RUNNER_INSTANCE={uid}")
        # The token never rides the command line (visible in /proc/<pid>/cmdline)…
        assert "crt_" not in line
        # …the runner's own process read it from its own file.
        assert (runners_box.home_of(uid) / "refreshed-with").read_text().strip() == \
            f"crt_{uid} --credentials-only"


# --- needrestart ------------------------------------------------------------
# Ubuntu's unattended-upgrades runs needrestart, which restarts every service
# using an upgraded library. It restarted canopy-runner.service 25 minutes into a
# turn on cloud-ec2-2 (failure investigation 7) and killed it. This updater
# refuses to restart a busy runner; needrestart does not check, so it is told to
# skip every canopy unit. Boxes already up never re-run cloud-init, so the
# updater is what lays the rule down — on every tick, legacy box and several-runner box alike.
NEEDRESTART_RULE = "$nrconf{override_rc}->{qr(^canopy-)} = 0;"


def test_every_tick_tells_needrestart_to_skip_every_canopy_unit(box):
    sha = box.seed_repo(GOOD_RUNNER)
    box.stamp(sha)
    box.expect(sha)
    box.busy(count=1)  # mid-turn is exactly when it matters
    assert box.run().returncode == 0
    assert NEEDRESTART_RULE in box.needrestart_conf.read_text()


def test_a_box_of_runners_gets_the_same_rule(runners_box):
    assert runners_box.run().returncode == 0
    assert NEEDRESTART_RULE in runners_box.needrestart_conf.read_text()


def test_the_rule_matches_the_runner_the_runners_and_the_broker():
    pattern = re.search(r"qr\((.*?)\)", NEEDRESTART_RULE).group(1)
    for unit in ("canopy-runner.service", "canopy-runner@dimagi.service",
                 "canopy-runners.service", "canopy-kms-broker.service", "canopy-pair.service"):
        assert re.search(pattern, unit), unit
    assert not re.search(pattern, "irqbalance.service")


def test_an_older_narrower_rule_is_replaced(box):
    # A hand-written `qr(^canopy-runner)` misses the broker, whose restart takes
    # every runner's KMS calls down with it.
    box.needrestart_conf.write_text("$nrconf{override_rc}->{qr(^canopy-runner)} = 0;\n")
    box.run()
    assert NEEDRESTART_RULE in box.needrestart_conf.read_text()


def test_the_rule_is_written_once(box):
    box.run()
    box.needrestart_conf.write_text(NEEDRESTART_RULE + "\n# untouched\n")
    box.run()
    assert "# untouched" in box.needrestart_conf.read_text()


def test_check_mode_writes_nothing(box):
    box.run("--check")
    assert not box.needrestart_conf.exists()


def test_a_box_without_needrestart_is_left_alone(box):
    box.needrestart_conf.parent.rmdir()
    assert box.run().returncode == 0
    assert not box.needrestart_conf.exists()


def test_a_failed_write_never_fails_the_tick(box):
    box.needrestart_conf.parent.chmod(0o500)
    try:
        out = box.run()
    finally:
        box.needrestart_conf.parent.chmod(0o755)
    assert out.returncode == 0
    assert "could not write" in out.stdout + out.stderr


# --- gcloud -----------------------------------------------------------------
# An agent (gshubdesk) reads a Google Cloud project with its own service account,
# so every box carries the gcloud binary. Root's tick is the one place that can
# install it on a box of several runners, where no runner user has sudo.
def _gcloud_installs(box) -> int:
    return len(box.gcloud_log.read_text().splitlines()) if box.gcloud_log.exists() else 0


def test_a_tick_installs_gcloud_when_the_box_lacks_it(box):
    out = box.run()
    assert out.returncode == 0
    assert box.gcloud.exists()
    assert "gcloud installed" in out.stdout + out.stderr


def test_a_box_of_runners_gets_gcloud_too(runners_box):
    assert runners_box.run().returncode == 0
    assert runners_box.gcloud.exists()


def test_gcloud_is_installed_once(box):
    box.run()
    box.run()
    assert _gcloud_installs(box) == 1


def test_a_volume_short_of_space_skips_the_install(box):
    box.disk_avail_kb.write_text(str(2 * 1024 * 1024))
    out = box.run()
    assert out.returncode == 0
    assert _gcloud_installs(box) == 0
    assert "only 2048 MB free" in out.stdout + out.stderr


def test_a_big_volume_at_the_disk_warning_still_gets_gcloud(box):
    # cloud-ec2-2: 80% full of 145 GB is still ~30 GB free.
    box.disk_pct.write_text("80")
    box.disk_avail_kb.write_text(str(30 * 1024 * 1024))
    assert box.run().returncode == 0
    assert _gcloud_installs(box) == 1


def test_a_failed_gcloud_install_never_fails_the_tick(box):
    box.gcloud_fails.write_text("")
    out = box.run()
    assert out.returncode == 0
    assert "could not install gcloud" in out.stdout + out.stderr


def test_check_mode_installs_no_gcloud(box):
    box.run("--check")
    assert _gcloud_installs(box) == 0


def test_new_boxes_get_gcloud_from_the_template():
    text = (SCRIPT.parent / "runner.cfn.yaml").read_text()
    assert "apt-get install -y google-cloud-cli" in text


# --- node -------------------------------------------------------------------
# A box kept the Node line it was born with: runner.cfn.yaml installed it once and
# nothing moved it. The tick moves a box behind the fleet's line, so a Node bump
# reaches boxes already up.
def _node_installs(box) -> int:
    return len(box.node_log.read_text().splitlines()) if box.node_log.exists() else 0


def test_a_box_behind_the_line_is_moved_to_it(box):
    box.node_major.write_text("22")
    out = box.run()
    assert out.returncode == 0
    assert box.node_major.read_text().strip() == "24"
    assert "node 22 -> 24" in out.stdout + out.stderr


def test_a_box_of_runners_is_moved_too(runners_box):
    runners_box.node_major.write_text("22")
    assert runners_box.run().returncode == 0
    assert runners_box.node_major.read_text().strip() == "24"


def test_a_box_on_or_ahead_of_the_line_is_left_alone(box):
    for major in ("24", "26"):
        box.node_major.write_text(major)
        assert box.run().returncode == 0
    assert _node_installs(box) == 0


def test_a_failed_node_install_never_fails_the_tick(box):
    box.node_major.write_text("22")
    box.node_fails.write_text("")
    out = box.run()
    assert out.returncode == 0
    assert "could not move node 22 to 24" in out.stdout + out.stderr


def test_check_mode_moves_no_node(box):
    box.node_major.write_text("22")
    box.run("--check")
    assert _node_installs(box) == 0


def test_the_tick_and_the_template_agree_on_the_line():
    """One line for new boxes and old: a bump in one place only would leave the
    fleet split, new boxes on one major and every box already up on another."""
    import re
    tick = re.search(r'NODE_MAJOR="\$\{NODE_MAJOR:-(\d+)\}"', SCRIPT.read_text())
    template = re.findall(r"deb\.nodesource\.com/setup_(\d+)\.x", (SCRIPT.parent / "runner.cfn.yaml").read_text())
    assert tick and template and set(template) == {tick.group(1)}
    assert "apt-get install -y -qq google-cloud-cli" in SCRIPT.read_text()


def test_new_boxes_get_the_same_rule_from_the_template():
    text = (SCRIPT.parent / "runner.cfn.yaml").read_text()
    assert "path: /etc/needrestart/conf.d/50-canopy-runner.conf" in text
    assert NEEDRESTART_RULE in text
    assert NEEDRESTART_RULE in SCRIPT.read_text()


# --- what no runner cleans --------------------------------------------------
# Each runner sweeps only its own files while its `disk` check measures the whole
# volume, so it can warn at 89% while every sweep frees 0 MB: space in a
# single-runner-era user's home, and /tmp owned by users no runner may delete. Root's tick is the one place that sees all of it.
TMP_RULE = "D /tmp 1777 root root 3d"


def test_every_tick_ages_tmp_out_whoever_owns_it(box):
    assert box.run().returncode == 0
    assert TMP_RULE in box.tmpfiles_conf.read_text().splitlines()
    # Idempotent: a second tick leaves the file as it is.
    before = box.tmpfiles_conf.stat().st_mtime_ns
    assert box.run().returncode == 0
    assert box.tmpfiles_conf.stat().st_mtime_ns == before


def test_check_mode_lays_no_tmp_rule(box):
    assert box.run("--check").returncode == 0
    assert not box.tmpfiles_conf.exists()


def _legacy_caches(home: pathlib.Path) -> list[pathlib.Path]:
    caches = [home / ".claude/plugins/cache/ace/ace/0.1", home / ".cache/uv/x",
              home / ".cache/ms-playwright/chromium", home / ".npm/_cacache/y"]
    for c in caches:
        c.mkdir(parents=True)
        (c / "blob").write_text("x" * 100)
    return caches


def _legacy_work(home: pathlib.Path) -> list[pathlib.Path]:
    keep = [home / "work/gwdata/items.jsonl", home / ".ssh/authorized_keys",
            home / ".claude/settings.json", home / ".claude/plugins/installed_plugins.json"]
    for k in keep:
        k.parent.mkdir(parents=True, exist_ok=True)
        k.write_text("keep")
    return keep


def test_a_box_of_runners_drops_the_pre_runners_users_caches_and_keeps_its_work(runners_box):
    caches, work = _legacy_caches(runners_box.legacy_home), _legacy_work(runners_box.legacy_home)
    out = runners_box.run()
    assert out.returncode == 0, out.stderr
    for c in caches:
        assert not c.exists(), c
    for k in work:
        assert k.read_text() == "keep", k
    assert "removed" in out.stdout + out.stderr


def test_the_caches_stay_while_that_user_runs_something(runners_box):
    caches = _legacy_caches(runners_box.legacy_home)
    runners_box.legacy_busy.write_text("")
    assert runners_box.run().returncode == 0
    assert all(c.exists() for c in caches)


def test_a_box_without_runners_keeps_its_own_users_caches(box):
    # There the "legacy" user IS the runner.
    caches = _legacy_caches(box.legacy_home)
    assert box.run().returncode == 0
    assert all(c.exists() for c in caches)


def test_every_tick_starts_a_measurement_of_the_disk_and_does_not_wait_for_it(box):
    sha = box.seed_repo(GOOD_RUNNER)
    box.stamp(sha)
    box.expect(sha)
    (box.home / "cloud_runner.py").write_text(GOOD_RUNNER)
    box.systemd_run_fails.write_text("")      # one still running holds the unit's name
    assert box.run().returncode == 0
    (line,) = box.systemd_run_log.read_text().splitlines()
    assert "--unit=canopy-disk-usage" in line and "IOSchedulingClass=idle" in line
    assert line.endswith(f"{box.home}/cloud_runner.py --measure-disk") and "--wait" not in line
    box.run("--check")
    assert len(box.systemd_run_log.read_text().splitlines()) == 1


# --- handing off instead of waiting for idle ------------------------------------
# A daemon run by its supervisor hands its turns to the next one (cloud_runner.py
# "turns that outlive the daemon"): a busy box installs at once, signals the
# supervisor (SIGHUP) instead of restarting the unit, and its turns keep running.

def _supervisor(dir_: pathlib.Path, bin_: pathlib.Path) -> subprocess.Popen:
    """A live process whose command line names cloud_runner.py, recorded as the
    supervisor of `dir_`; and a `kill` stub that, like the real one, makes a new
    daemon appear in supervisor.json."""
    proc = subprocess.Popen(["python3", "-c", "import time; time.sleep(60)", "cloud_runner.py"])
    (dir_ / "supervisor.json").write_text(json.dumps(
        {"pid": proc.pid, "daemon_pid": 1, "daemon_started_at": 1, "handoff": 1}))
    kill_log = dir_ / "kill.log"
    (bin_ / "fake-kill").write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{kill_log}"\n'
        f"python3 - \"{dir_ / 'supervisor.json'}\" <<'PY'\n"
        "import json, sys\n"
        "d = json.load(open(sys.argv[1])); d['daemon_started_at'] = 2; d['daemon_pid'] = 2\n"
        "json.dump(d, open(sys.argv[1], 'w'))\n"
        "PY\n")
    (bin_ / "fake-kill").chmod(0o755)
    return proc


def _handoff_marker(path: pathlib.Path, count: int, pinned: int) -> None:
    path.write_text(json.dumps({"count": count, "pinned": pinned, "handoff": 1, "at": time.time()}))


def _run_handoff(box, *args):
    env_extra = {"KILL_CMD": str(box.bin / "fake-kill"), "HANDOFF_POLL": "1", "HANDOFF_WAIT": "5"}
    orig = box.env
    box.env = lambda: {**orig(), **env_extra}
    try:
        return box.run(*args)
    finally:
        box.env = orig


def test_a_busy_box_whose_daemon_hands_off_installs_now(box):
    sup = _supervisor(box.home, box.bin)
    try:
        box.stamp("0" * 40)
        sha = box.seed_repo("#!/usr/bin/env python3\nprint('handed off')\n")
        box.expect(sha)
        _handoff_marker(box.home / "in-flight", count=2, pinned=0)
        assert _run_handoff(box, "--check").stdout.startswith("stale")
        out = _run_handoff(box)
        assert out.returncode == 0, out.stderr
        assert "print('handed off')" in box.installed
        # The supervisor was signalled; the UNIT was not restarted (that kills the turns).
        assert (box.home / "kill.log").read_text().split() == ["-HUP", str(sup.pid)]
        assert not box.restarted
        decision = json.loads((box.home / "update-last.json").read_text())
        assert decision["verdict"] == "installed" and "handed off" in decision["detail"]
        assert decision["to"] == sha
        assert "handoff done" in out.stdout
    finally:
        sup.kill()


def test_a_turn_that_cannot_be_handed_off_still_waits_and_says_why(box):
    sup = _supervisor(box.home, box.bin)
    try:
        box.stamp("0" * 40)
        box.expect(box.seed_repo(GOOD_RUNNER))
        _handoff_marker(box.home / "in-flight", count=2, pinned=1)
        assert _run_handoff(box, "--check").stdout.startswith("busy")
        _run_handoff(box)
        assert box.installed == "" and not (box.home / "kill.log").exists()
        decision = json.loads((box.home / "update-last.json").read_text())
        assert decision["verdict"] == "deferred" and "1 of 2" in decision["detail"]
        assert "pinned" in decision["detail"]
    finally:
        sup.kill()


def test_idle_only_opts_back_into_waiting_for_an_idle_box(box):
    sup = _supervisor(box.home, box.bin)
    try:
        box.stamp("0" * 40)
        box.expect(box.seed_repo(GOOD_RUNNER))
        _handoff_marker(box.home / "in-flight", count=1, pinned=0)
        (box.home / "update-idle-only").write_text("")
        assert _run_handoff(box, "--check").stdout.startswith("busy")
        _run_handoff(box)
        assert box.installed == ""
        assert "idle-only" in json.loads((box.home / "update-last.json").read_text())["detail"]
    finally:
        sup.kill()


def test_a_dead_supervisor_is_no_handoff(box):
    # A marker that says "handoff" from a daemon whose supervisor is gone: the old
    # rule (wait for idle) — a SIGHUP to a recycled pid would hit someone else.
    box.stamp("0" * 40)
    box.expect(box.seed_repo(GOOD_RUNNER))
    _handoff_marker(box.home / "in-flight", count=1, pinned=0)
    (box.home / "supervisor.json").write_text(json.dumps({"pid": 999999, "handoff": 1}))
    assert box.run("--check").stdout.startswith("busy")


def test_runners_a_busy_runner_that_hands_off_takes_the_code_at_once(runners_box):
    dimagi = runners_box.home_of("dimagi") / ".canopy-runner"
    sup = _supervisor(dimagi, runners_box.bin)
    try:
        runners_box.stamp("0" * 40)
        runners_box.expect(runners_box.seed_repo(GOOD_RUNNER))
        _handoff_marker(dimagi / "in-flight", count=1, pinned=0)
        out = _run_handoff(runners_box)
        assert out.returncode == 0, out.stderr
        # eva (idle) restarts; dimagi (busy) hands off; nobody is owed but root's setup.
        assert _restarts(runners_box) == ["canopy-runner@agent-eva.service"]
        assert (dimagi / "kill.log").read_text().split() == ["-HUP", str(sup.pid)]
        assert (runners_box.home / "restart-owed").read_text().split() == []
        assert not runners_box.systemctl_log.exists()
        decision = json.loads((runners_box.home / "update-last.json").read_text())
        assert "dimagi handed off" in decision["detail"]
    finally:
        sup.kill()


# --- browser libraries --------------------------------------------------------
# An agent's Playwright cannot launch on a box without these: its own driver dies
# on a missing libatomic.so.1 before any browser starts.
def test_a_box_missing_browser_libraries_gets_just_those(box):
    box.libs_missing.write_text("libatomic1\nlibatk1.0-0t64\n")
    out = box.run()
    assert out.returncode == 0
    assert box.libs_log.read_text().split() == ["libatomic1", "libatk1.0-0t64"]
    assert "browser libraries installed (2:" in out.stdout + out.stderr


def test_a_box_with_every_browser_library_installs_nothing(box):
    assert box.run().returncode == 0
    assert not box.libs_log.exists()


def test_a_failed_browser_library_install_never_fails_the_tick(box):
    box.libs_missing.write_text("libatomic1\n")
    box.libs_fails.write_text("")
    out = box.run()
    assert out.returncode == 0
    assert "could not install browser libraries (libatomic1)" in out.stdout + out.stderr


def test_check_mode_installs_no_browser_libraries(box):
    box.libs_missing.write_text("libatomic1\n")
    box.run("--check")
    assert not box.libs_log.exists()


def test_the_list_carries_the_playwright_driver_dependency():
    """libatomic1 is the one Playwright's chromium list leaves out, and the one whose
    absence kills the driver itself."""
    assert "BROWSER_LIBS=(libatomic1" in SCRIPT.read_text()
