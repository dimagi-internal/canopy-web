"""The CI burst (deploy/ci-burst): isolation, and that it always ends.

What is pinned is what would cost money or safety silently: the machines gaining a role, an inbound rule or
a route to our networks; jobs left pointing at machines that are gone; a burst that never stops.
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ci_burst", ROOT / "deploy/ci-burst/burst.py")
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
JIT, T0 = "QUJD" * 1200, 1_800_000_000.0


class _Cfn(yaml.SafeLoader):
    pass


def _tag(loader, tag, node):
    if isinstance(node, yaml.ScalarNode):
        return f"!{tag} {node.value}"
    return {tag: loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode) else "..."}


_Cfn.add_multi_constructor("!", _tag)


class World:
    """canopy's record, AWS and GitHub, with the app's own rule that a finished burst never comes back."""

    def __init__(self, status="requested", machines=3, hours=1):
        self.t, self.log = T0, []
        self.b = dict(status=status, machines=machines, hours=hours, repos="labs, web", until=T0 + hours * 3600)
        self.up, self.registered, self.routed, self.n = {}, {}, False, 0
        self.jobs, self.boots, self.canopy_down, self.over, self.launch_error = 0, True, False, False, None
        self.strangers, self.down, self.github_down = [], None, False
        self.restart()

    def restart(self):
        self.controller = c.Controller(self, self, self.github, now=lambda: self.t)

    def github(self, repos):
        self.repos = c.chosen(repos, {"GITHUB_TOKEN": "t"})
        return self

    # canopy
    def burst(self):
        if self.canopy_down:
            raise OSError("down")
        if self.over or self.b["status"] in ("done", "failed"):
            raise c.Over
        return dict(self.b)

    def act(self, action, **values):
        self.burst()
        self.log.append(action)
        self.b.update({"mark_running": {"status": "running"},
                       "mark_ending": {"status": "winding_down", "ending_at": c.iso(self.t)}}.get(action, {}), **values)

    # AWS
    def may_launch(self):
        return self.t < self.b["until"]

    def list(self):
        return list(self.up.values())

    def launch(self, repo, name, user_data):
        assert self.may_launch(), "a launch after the approved time"
        if self.launch_error:
            raise RuntimeError(self.launch_error)
        self.up[name] = {"id": name, "repo": repo}

    def terminate(self, ids):
        assert self.github_down or not self.routed, "machines ended while jobs were still being sent to them"
        for i in ids:
            self.up.pop(i)

    # GitHub
    def route(self, on):
        if self.github_down:
            raise RuntimeError("labs: HTTP 401")
        if on:
            assert self.boots and self.up, "jobs sent here with no machine online"
        self.routed = on

    def release(self):
        return "2.3.4", "a" * 64

    def open_to_strangers(self):
        return self.strangers

    def new_runner(self, repo):
        self.n += 1
        r = {"id": self.n, "name": f"ci-burst-{self.n:010x}", "busy": False, "repo": repo}
        self.registered[self.n] = r
        return {"runner": r, "encoded_jit_config": JIT}

    def runners(self):
        return [{**r, "status": "online" if self.boots and r["repo"] != self.down and r["name"] in self.up else "offline"} for r in self.registered.values()]

    def forget(self, repo, i):
        self.registered.pop(i, None)

    def waiting(self):
        return {"labs": self.jobs, "web": 0}

    def go(self, seconds, step=15):
        """As `main` does it, canopy's restarts included."""
        for _ in range(int(seconds / step)):
            try:
                if not self.controller.tick():
                    self.restart()
            except (OSError, RuntimeError):
                pass
            self.t += step

    def gone(self):
        return not self.up and not self.registered and not self.routed


def test_a_burst_starts_runs_for_its_time_and_leaves_nothing():
    w = World()
    w.go(60)
    assert w.b["status"] == "running" and w.routed and len(w.up) == 3
    w.go(3600 + 120)
    assert w.b["status"] == "done" and w.gone()
    assert 110 < w.b["machine_minutes"] < 200


def test_a_finished_machine_is_replaced():
    w = World()
    w.go(60)
    w.up.popitem()
    w.go(30)
    assert len(w.up) == 3


def test_winding_down_takes_no_new_jobs_and_waits_for_the_ones_it_has():
    w = World()
    w.go(60)
    w.jobs = 2
    w.b.update(status="winding_down", ending_at=c.iso(w.t))
    w.go(300)
    assert not w.routed and w.b["status"] == "winding_down" and w.up
    w.jobs = 0
    w.go(60)
    assert w.b["status"] == "done" and w.gone()


def test_a_job_left_waiting_when_the_time_is_up_is_not_waited_for_forever():
    w = World()
    w.go(60)
    w.jobs = 1
    w.t = w.b["until"] + 5
    w.b.update(status="winding_down", ending_at=c.iso(w.t))
    w.up.clear()
    w.go(120)
    assert w.b["status"] == "done" and "re-run" in w.b["message"] and w.gone()


def test_a_dead_github_token_never_keeps_the_machines_on():
    w = World()
    w.go(60)
    w.github_down = True
    w.b.update(status="winding_down", ending_at=c.iso(w.t))
    w.go(c.WIND_DOWN_S + 60)
    assert w.b["status"] == "failed" and "CI_HEAVY_RUNNER" in w.b["message"] and not w.up


def test_a_restart_carries_on():
    w = World()
    w.go(60)
    before = set(w.up)
    w.restart()
    w.go(60)
    assert set(w.up) == before and w.b["status"] == "running" and w.routed


def test_winding_down_gives_up_on_a_job_that_never_ends():
    w = World()
    w.go(60)
    w.jobs = 1
    w.b.update(status="winding_down", ending_at=c.iso(w.t))
    w.go(c.WIND_DOWN_S + 60)
    assert w.b["status"] == "done" and "re-run" in w.b["message"] and w.gone()


def test_machines_that_never_come_online_get_no_jobs_and_are_ended():
    w = World()
    w.boots = False
    w.go(c.START_S + 60)
    assert w.b["status"] == "failed" and "mark_running" not in w.log and w.gone()


def test_a_launch_that_fails_is_shown_and_leaves_no_runner_registered():
    w = World()
    w.launch_error = "AWS says no"
    w.go(30)
    assert "AWS says no" in w.b["message"] and not w.registered
    w.go(c.START_S)
    assert w.b["status"] == "failed" and "AWS says no" in w.b["message"]


def test_jobs_go_back_to_github_when_it_will_not_give_them_to_us():
    w = World()
    w.go(60)
    w.jobs = 5
    w.go(c.STUCK_S + 420)
    assert w.b["status"] == "failed" and w.gone()


def test_a_burst_ends_on_time_even_if_canopy_is_down():
    w = World()
    w.go(60)
    w.canopy_down = True
    w.go(1800)
    assert w.up and w.routed
    w.go(1800)
    assert w.gone()


def test_when_canopy_takes_the_burst_away_everything_goes():
    w = World()
    w.go(60)
    w.over = True
    w.go(15)
    assert w.gone()


def test_an_oversized_burst_is_refused():
    big = World(machines=500)
    big.go(20)
    assert big.b["status"] == "failed" and not big.n


def test_each_repo_needs_its_own_token():
    got = c.chosen("connect-labs, canopy-web", {"GITHUB_TOKEN_CONNECT_LABS": "a", "GITHUB_TOKEN_CANOPY_WEB": "b"})
    assert {k: v["token"] for k, v in got.items()} == {"connect-labs": "a", "canopy-web": "b"}
    with pytest.raises(ValueError, match="canopy-web .save it as GITHUB_TOKEN_CANOPY_WEB"):
        c.chosen("connect-labs canopy-web", {"GITHUB_TOKEN_CONNECT_LABS": "a"})
    for bad in ("", "a/../b", "x;y"):
        with pytest.raises(ValueError):
            c.chosen(bad, {"GITHUB_TOKEN": "t"})
    w = World()
    w.b["repos"] = "../x"
    w.go(15)
    assert w.b["status"] == "failed" and not w.n


def test_no_jobs_are_sent_until_every_repo_has_a_machine():
    w = World()
    w.down = "web"
    w.go(120)
    assert w.b["status"] == "requested" and not w.routed
    w.down = None
    w.go(30)
    assert w.b["status"] == "running" and w.routed


def test_machines_are_divided_by_share_and_every_repo_gets_one():
    repos = {"labs": {"share": 16}, "web": {"share": 12}}
    assert c.split(28, repos) == {"labs": 16, "web": 12}
    assert c.split(2, repos) == {"labs": 1, "web": 1}
    assert all(sum(c.split(n, repos).values()) == n for n in range(2, 61))


def test_a_repo_open_to_strangers_gets_no_machines():
    w = World()
    w.strangers = ["web"]
    w.go(30)
    assert w.b["status"] == "failed" and "web" in w.b["message"] and not w.n


def test_one_repos_dead_token_does_not_strand_the_others_jobs():
    done = []

    def call(method, url, token, body=None):
        if token == "dead":
            raise c.HttpFailed(url, 401)
        done.append((method, url))
    gh = c.GitHub("org", {"a": {"token": "dead"}, "b": {"token": "ok"}}, call=call)
    with pytest.raises(RuntimeError, match="a: "):
        gh.route(False)
    assert done == [("DELETE", "https://api.github.com/repos/org/b/actions/variables/CI_HEAVY_RUNNER")]


def test_the_machines_are_isolated():
    res = yaml.load((ROOT / "deploy/ci-burst/stack.cfn.yaml").read_text(), _Cfn)["Resources"]
    assert "SecurityGroupIngress" not in res["Sg"]["Properties"]
    assert not {r["Type"] for r in res.values()} & {"AWS::EC2::VPCPeeringConnection", "AWS::EC2::VPCEndpoint",
                                                    "AWS::IAM::InstanceProfile", "AWS::EC2::SecurityGroupIngress"}
    data = res["Template"]["Properties"]["LaunchTemplateData"]
    assert "IamInstanceProfile" not in data and "KeyName" not in data
    assert data["InstanceInitiatedShutdownBehavior"] == "terminate"
    assert data["SecurityGroupIds"] == ["!Ref Sg"] and "NetworkInterfaces" not in data


def test_each_role_does_one_thing_and_only_canopys_approved_job_gets_it():
    res = yaml.load((ROOT / "deploy/ci-burst/stack.cfn.yaml").read_text(), _Cfn)["Resources"]
    actions = {}
    for name in ("StartRole", "DestroyRole"):
        role = res[name]["Properties"]
        [trust] = role["AssumeRolePolicyDocument"]["Statement"]
        assert "${CanopyRole}" in trust["Principal"]["AWS"]
        assert trust["Condition"] == {"StringEquals": {"sts:SourceIdentity": "canopy-app-dimagi-github-ci"}}
        rules = role["Policies"][0]["PolicyDocument"]["Statement"]
        actions[role["RoleName"]] = {r["Action"] for r in rules}
        assert all(r["Resource"] != "*" or r["Action"].startswith("ec2:Describe") for r in rules)
    assert actions == {"ci-burst": {"ec2:DescribeSubnets", "ec2:RunInstances", "ec2:CreateTags", "ssm:GetParameters"},
                       "ci-burst-destroy": {"ec2:DescribeInstances", "ec2:TerminateInstances"}}
    assert {r["Type"] for r in res.values()} & {"AWS::Lambda::Function", "AWS::SecretsManager::Secret"} == set()


def test_the_boot_script_renders_and_powers_off_whatever_happens():
    text = c.boot_script(JIT, 225, "2.3.4", "a" * 64)
    assert "@JITCONFIG@" not in text and "@MINUTES@" not in text
    assert text.index('shutdown -P "+225"') < text.index("trap 'shutdown -c; shutdown -P now' EXIT") < text.index("apt-get")
    subprocess.run(["bash", "-n"], input=text, text=True, check=True)
    with pytest.raises(ValueError):
        c.boot_script("x'; rm -rf /", 225, "2.3.4", "a" * 64)


# ---- as canopy runs it --------------------------------------------------------------------------

FAKE_AWS = """#!{python}
import json, os, sys
from pathlib import Path
home = Path(os.environ["HOME"])
args = sys.argv[1:]
data = Path(args[args.index("--user-data") + 1][7:]).read_text() if "--user-data" in args else ""
with (home / "calls").open("a") as f:
    f.write(json.dumps({{"args": args, "key": os.environ["AWS_ACCESS_KEY_ID"], "data": data[:12]}}) + "\\n")
if args[1] == "describe-subnets":
    print(json.dumps({{"Subnets": [{{"SubnetId": "subnet-b"}}, {{"SubnetId": "subnet-a"}}]}}))
elif args[1] == "run-instances" and "m7a.xlarge" in args:
    sys.exit("An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: none")
elif args[1] == "run-instances" and "denied" in str(args):
    sys.exit("An error occurred (UnauthorizedOperation) when calling the RunInstances operation: no")
elif args[1] == "describe-instances":
    print(json.dumps({{"Reservations": [{{"Instances": [{{"InstanceId": "i-1", "Tags": [{{"Key": "repo", "Value": "labs"}}]}}]}}]}}))
"""


@pytest.fixture()
def aws(tmp_path, monkeypatch):
    import sys
    fake = tmp_path / "aws"
    fake.write_text(FAKE_AWS.replace("\\\\n", "\\n").format(python=sys.executable))
    fake.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    real = c.subprocess.run
    monkeypatch.setattr(c.subprocess, "run", lambda argv, **kw: real([str(fake), *argv[1:]], **kw))
    keys = lambda k: {"AccessKeyId": k, "SecretAccessKey": "s3cret", "SessionToken": "t", "Expiration": "2099-01-01T00:00:00Z"}
    doc = {"aws": {"ci-burst": keys("START"), "ci-burst-destroy": keys("END")}}
    m = c.Machines(c.Aws(lambda: doc))
    m.doc, m.calls = doc, lambda: [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    return m


def test_machines_start_and_end_with_the_right_role_and_no_secret_on_the_command_line(aws):
    aws.launch("labs", "ci-burst-00000000aa", "#!/bin/bash the-secret")
    assert aws.list() == [{"id": "i-1", "repo": "labs"}]
    aws.terminate(["i-1"])
    calls = aws.calls()
    assert [(x["args"][1], x["key"]) for x in calls] == [
        ("describe-subnets", "START"), ("run-instances", "START"), ("run-instances", "START"), ("run-instances", "START"),
        ("describe-instances", "END"), ("terminate-instances", "END")]
    assert "m7i.xlarge" in calls[3]["args"] and calls[3]["data"] == "#!/bin/bash "
    assert "the-secret" not in str([x["args"] for x in calls]) and "s3cret" not in str(calls)


def test_a_refusal_by_aws_is_said_at_once_and_a_closed_role_starts_nothing(aws):
    with pytest.raises(c.AwsFailed) as e:
        aws.launch("denied", "ci-burst-00000000aa", "x")
    assert e.value.code == "UnauthorizedOperation"
    del aws.doc["aws"]["ci-burst"]
    assert not aws.may_launch()
    with pytest.raises(c.AwsFailed, match="no longer open"):
        aws.launch("labs", "ci-burst-00000000aa", "x")


def test_the_record_is_reached_with_the_runs_own_token(tmp_path):
    f = tmp_path / "canopy-run.json"
    f.write_text(json.dumps({"url": "https://c/rec", "token": "one", "aws": {}, "secrets": {}}))
    seen = []

    def call(method, url, token, body=None, header=""):
        seen.append((method, url, token, header))
        if url.endswith("gone"):
            raise c.HttpFailed("x", 404)
        return {"data": {"status": "running"}, "access_until": c.iso(T0)}
    canopy = c.Canopy(c.Access(f), call=call)
    assert canopy.burst() == {"status": "running", "until": T0}
    f.write_text(json.dumps({"url": "https://c/rec", "token": "two", "aws": {}, "secrets": {}}))
    canopy.act("report")
    f.unlink()
    with pytest.raises(c.Over):
        canopy.act("gone")
    assert seen[0] == ("GET", "https://c/rec", "one", "X-Canopy-App-Job")
    assert [s[2] for s in seen] == ["one", "two", "two"]


def test_it_does_nothing_outside_an_approved_run(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CANOPY_JOB_TOKENS", str(tmp_path))
    assert c.main() == 1 and "approved job" in capsys.readouterr().out


def test_canopy_is_told_how_to_run_it():
    job = yaml.safe_load((ROOT / ".canopy/jobs.yaml").read_text())["jobs"]["ci-burst"]
    assert (ROOT / job["run"][1]).exists() and c.RUN_S < job["timeout_minutes"] * 60
    app = json.loads((ROOT / "deploy/ci-burst/app/manifest.json").read_text())["jobs"]["burst"]
    assert app["job"] == "ci-burst" and app["aws"] == {"while_approved": [c.START_ROLE], "until_done": [c.END_ROLE]}


def test_the_app_offers_no_more_than_the_program_allows():
    fields = json.loads((ROOT / "deploy/ci-burst/app/manifest.json").read_text())["collections"]["burst"]["fields"]
    assert (fields["machines"]["max"], fields["hours"]["max"]) == (c.MAX_MACHINES, c.MAX_HOURS) == (28, 8)
    page = (ROOT / "deploy/ci-burst/app/pages/bursts.jsx").read_text()
    offered = page.split('label="Machines"')[1].split("/>")[0]
    assert max(int(n) for n in re.findall(r"value: '(\d+)'", offered)) == c.MAX_MACHINES
