"""The CI burst (deploy/ci-burst): isolation, and that it always ends.

What is pinned is what would cost money or safety silently: the machines gaining a role, an inbound rule or
a route to our networks; jobs left pointing at machines that are gone; a burst that never stops.
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"deploy/ci-burst/{name}.py")
    module = sys.modules[name] = importlib.util.module_from_spec(spec)   # watch.py imports burst by its name
    spec.loader.exec_module(module)
    return module


c, watch = load("burst"), load("watch")
JIT, T0 = "QUJD" * 1200, 1_800_000_000.0


class _Cfn(yaml.SafeLoader):
    pass


def _tag(loader, tag, node):
    if isinstance(node, yaml.ScalarNode):
        return f"!{tag} {node.value}"
    return {tag: loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode) else "..."}


_Cfn.add_multi_constructor("!", _tag)


class Broken(BaseException):
    """A rule of the burst was broken. Not an Exception, so the controller cannot swallow it."""


class World:
    """canopy's record, AWS and GitHub, with the app's own rule that a finished burst never comes back."""

    def __init__(self, status="requested", machines=3, hours=1):
        self.t, self.log = T0, []
        self.b = dict(status=status, machines=machines, hours=hours, repos="labs, web", until=T0 + hours * 3600)
        self.up, self.registered, self.routed, self.n = {}, {}, False, 0
        self.jobs, self.boots, self.canopy_down, self.over, self.launch_error = 0, True, False, False, None
        self.strangers, self.down, self.github_down = [], None, False
        self.secrets, self.hung, self.look_error, self.aws_error = {"GITHUB_TOKEN": "t"}, set(), None, None
        self.web_jobs, self.looks, self.lock, self.starts = 0, 0, threading.Lock(), []
        self.restart()

    def restart(self):
        self.controller = c.Controller(self, self, self.github, now=lambda: self.t)

    def github(self, repos):
        self.repos, wrong = c.chosen(repos, self.secrets)
        return self, wrong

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
        if self.aws_error:
            raise RuntimeError(self.aws_error)
        return list(self.up.values())

    def launch(self, repo, name, user_data):
        if not self.may_launch():
            raise Broken("a launch after the approved time")
        if self.launch_error and self.launch_error[0] in (repo, "*"):
            raise RuntimeError(self.launch_error[1])
        self.up[name] = {"id": name, "repo": repo, "name": name, "since": self.t}

    def terminate(self, ids):
        can_get_jobs = {r["name"] for r in self.registered.values()} & set(self.up)
        if self.routed and not self.github_down and (set(ids) & can_get_jobs) - self.hung:
            raise Broken("working machines ended while jobs were still being sent to them")
        for i in ids:
            self.up.pop(i)

    # GitHub
    def route(self, on):
        if self.github_down:
            raise RuntimeError("labs: HTTP 401")
        if on:
            if not (self.boots and self.up):
                raise Broken("jobs sent here with no machine online")
        self.routed = on

    def release(self):
        return "2.3.4", "a" * 64

    def open_to_strangers(self):
        return self.strangers

    def new_runner(self, repo):
        with self.lock:   # machines are started side by side
            self.n += 1
            r = {"id": self.n, "name": f"ci-burst-{self.n:010x}", "busy": False, "repo": repo}
            self.registered[self.n] = r
            self.starts.append(repo)
        return {"runner": r, "encoded_jit_config": JIT}

    def runners(self, repo):
        if self.look_error and repo == "labs":
            raise RuntimeError(self.look_error)
        return [{**r, "status": "online" if self.boots and repo != self.down and r["name"] in self.up
                 and r["name"] not in self.hung else "offline"} for r in self.registered.values() if r["repo"] == repo]

    def busy(self, *names):
        for r in self.registered.values():
            r["busy"] = r["name"] in names

    def of(self, repo):
        return [m["name"] for m in self.up.values() if m["repo"] == repo]

    def forget(self, repo, i):
        if self.registered.get(i, {}).get("busy") and not self.b["status"] == "done":
            raise RuntimeError("HTTP 422: the runner is running a job")
        self.registered.pop(i, None)

    def waiting(self, repo):
        self.looks += 1
        return self.jobs if repo == "labs" else self.web_jobs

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
    assert w.b["status"] == "running" and w.routed and len(w.up) == 2   # one for each repo until jobs come
    w.go(3600 + 120)
    assert w.b["status"] == "done" and w.gone()
    assert 80 < w.b["machine_minutes"] < 130
    assert w.b["machines_up"] == w.b["online"] == 0   # the record does not go on showing the last look


def test_the_cost_counts_the_machines_that_were_up_not_the_ones_just_started():
    w = World(machines=16, hours=3)
    w.go(120)
    before, w.web_jobs = w.b["machine_minutes"], 50
    w.go(60)
    assert w.b["machines_up"] == 16 and w.b["machine_minutes"] - before < 4   # 2 were up before this; 16 would be 5 or more


def test_a_machine_is_set_up_as_githubs_are_before_it_takes_a_job():
    """With /tmp in memory, browser tests that pass on GitHub's machines hang on ours."""
    boot = (ROOT / "deploy/ci-burst/boot.sh").read_text()
    for step in ("mask tmp.mount", "umount -l /tmp", "!= tmpfs ]", "hard nofile 65536", "ulimit -n 65536", "max_user_watches=655360", "= 65536 ]"):
        assert boot.index(step) < boot.index("run.sh")
    assert "--jitconfig" not in boot and "ACTIONS_RUNNER_INPUT_JITCONFIG" in boot   # a job's own `pgrep -f` would match it
    assert boot.index("!= tmpfs ]") < boot.index("apt-get")   # Docker and the downloads use the /tmp the jobs get


def test_a_finished_machine_is_replaced():
    w = World()
    w.go(60)
    w.up.popitem()
    w.go(75)
    assert len(w.of("labs")) == len(w.of("web")) == 1


def finish(w, *names):
    """These machines had their job and are gone, from AWS and from GitHub."""
    for name in names:
        w.up.pop(name)
    w.registered = {i: r for i, r in w.registered.items() if r["name"] not in names}


def full(machines=8):
    """A burst at its limit, with jobs waiting in both repos, just after a look at GitHub."""
    w = World(machines=machines, hours=3)
    w.go(60)
    w.jobs = w.web_jobs = 20
    w.go(75)
    assert len(w.up) == machines
    while c.ts(w.b["seen_at"]) != w.t - 15:
        w.go(15)
    return w


def test_a_finished_machine_is_replaced_at_the_next_step_without_asking_github():
    w = full()
    looks = w.looks
    finish(w, *w.of("labs")[:2], w.of("web")[0])
    w.go(15)
    assert len(w.up) == 8 and w.looks == looks   # a look reads every run, from a person's hourly limit


def test_machines_that_finish_are_not_replaced_when_no_job_is_left_for_others():
    w = World(machines=8, hours=3)
    w.go(60)
    w.jobs = 3
    w.go(75)
    w.jobs, taken = 0, w.of("labs")[:3]
    w.busy(*taken)
    w.go(60)
    while c.ts(w.b["seen_at"]) != w.t - 15:
        w.go(15)
    made = w.n
    finish(w, *taken)
    w.go(30)
    assert w.n == made and len(w.of("labs")) == 1   # the spare is still there


def test_a_repo_github_did_not_answer_for_gets_no_guesses_between_looks():
    w = full()
    w.look_error = "HTTP 502"
    w.go(60)
    made = w.starts.count("labs")
    finish(w, *w.of("labs")[:2])
    w.go(15)
    assert w.starts.count("labs") == made


def test_machines_start_side_by_side_in_turns_and_never_more_than_asked_for():
    w = World(machines=9, hours=3)
    w.go(60)
    w.starts.clear()
    w.jobs = w.web_jobs = 20
    at_once, most, real = [], [], w.launch

    def slow(*args):
        at_once.append(1)
        most.append(len(at_once))
        time.sleep(0.02)
        at_once.pop()
        real(*args)
    w.launch = slow
    w.go(75)
    assert len(w.up) == 9 and 1 < max(most) <= c.AT_ONCE
    assert abs(w.starts[:4].count("labs") - w.starts[:4].count("web")) == 0   # neither repo waits for the other's


def test_a_repo_whose_machines_will_not_start_is_not_tried_for_every_one():
    w = World(machines=16, hours=3)
    w.go(60)
    w.starts.clear()
    w.launch_error, w.jobs, w.web_jobs = ("labs", "no capacity"), 20, 20
    w.controller.tick()
    w.t += 60
    w.starts.clear()
    w.controller.tick()
    assert w.starts.count("labs") <= c.AT_ONCE and len(w.of("web")) == 8 and w.b["message"].count("no capacity") == 1


def test_short_waits_that_move_between_repos_do_not_end_a_burst_that_works():
    """One timer for all repos added their waits up, and ended a burst in which no repo waited long."""
    w = World()
    w.go(60)
    for _ in range(4):      # one of the two always waits, neither for longer than two minutes
        w.jobs, w.web_jobs = 1, 0
        w.go(120)
        w.jobs, w.web_jobs = 0, 1
        w.go(120)
    assert w.b["status"] == "running" and w.routed


def test_one_repo_that_waits_too_long_ends_the_burst_whatever_the_others_do():
    w = World()
    w.go(60)
    w.jobs = 1
    for i in range(6):
        w.web_jobs = i % 2
        w.go(60)
    assert w.b["status"] == "failed" and "waiting in labs," in w.b["message"] and w.gone()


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
    w.launch_error = ("*", "AWS says no")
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


def test_a_burst_canopy_took_away_and_gave_back_sends_jobs_here_again():
    w = World()
    w.go(60)
    w.over = True
    w.go(15)
    assert w.gone()
    w.over = False
    w.go(120)
    assert w.b["status"] == "running" and len(w.up) == 2 and w.routed


def test_a_token_gone_at_a_restart_takes_jobs_back_before_ending_the_machines():
    w = World()
    w.go(60)
    w.secrets = {"GITHUB_TOKEN_LABS": "t"}
    w.restart()
    w.go(15)   # World.terminate fails the test if jobs still come here
    assert w.b["status"] == "failed" and not w.up and not w.routed
    assert "GITHUB_TOKEN_WEB" in w.b["message"] and "CI_HEAVY_RUNNER" in w.b["message"]


def test_jobs_go_back_when_no_machine_can_be_started_for_them():
    w = World(hours=3)
    w.go(60)
    w.launch_error, w.jobs = ("*", "no capacity"), 5
    w.up.clear()
    w.go(c.UNSERVED_S - 60)
    assert w.b["status"] == "running" and "no capacity" in w.b["message"]
    w.go(300)
    assert w.b["status"] == "failed" and w.gone() and "no capacity" in w.b["message"]


def test_one_repos_failed_launch_does_not_keep_the_others_from_theirs():
    w = World()
    w.go(60)
    w.launch_error = ("labs", "no capacity")
    w.up.clear()
    w.go(90)
    assert {m["repo"] for m in w.up.values()} == {"web"} and "labs: no capacity" in w.b["message"]
    w.launch_error = None
    w.go(90)
    assert len(w.up) == 2 and w.b["message"] == ""


def test_a_machine_that_hangs_while_starting_is_replaced_and_a_busy_one_is_not():
    w = World(hours=3)
    w.go(60)
    [hung], [busy] = w.of("labs"), w.of("web")
    w.hung = {hung, busy}
    w.busy(busy)   # GitHub lost sight of it mid-job
    w.go(c.BOOT_S - 90)
    assert hung in w.up
    w.go(180)
    assert hung not in w.up and busy in w.up and len(w.of("labs")) == 1


def test_when_github_stops_answering_the_page_says_so_and_the_burst_ends_on_time():
    w = World()
    w.go(60)
    w.look_error = "HTTP 401 Bad credentials"
    w.go(120)
    assert "401" in w.b["message"] and w.t - c.ts(w.b["seen_at"]) <= 75 and w.up
    w.go(3600)
    assert not w.routed and w.b["status"] == "winding_down"


def test_an_oversized_burst_is_refused():
    big = World(machines=500)
    big.go(20)
    assert big.b["status"] == "failed" and not big.n
    most = World(machines=c.MAX_MACHINES, hours=c.MAX_HOURS)
    most.go(60)
    most.web_jobs = 99
    most.go(75)
    assert most.b["status"] == "running" and len(most.up) == c.MAX_MACHINES


def test_one_job_watches_the_whole_burst_and_hands_over_without_a_gap():
    """A look that says there is nothing left to do ends the job, and canopy would start it again."""
    w = World(hours=4)
    first = w.controller
    w.go(c.RUN_S)
    assert w.controller is first
    before = set(w.up)
    w.restart()   # canopy's fresh start after the hand-over
    w.go(1800)
    assert set(w.up) == before and w.routed and w.log.count("mark_running") == 1
    w.go(4 * 3600)
    assert w.b["status"] == "done" and w.gone()


def test_each_repo_needs_its_own_token():
    got, wrong = c.chosen("connect-labs, canopy-web", {"GITHUB_TOKEN_CONNECT_LABS": "a", "GITHUB_TOKEN_CANOPY_WEB": "b"})
    assert got == {"connect-labs": "a", "canopy-web": "b"} and not wrong
    got, wrong = c.chosen("connect-labs canopy-web", {"GITHUB_TOKEN_CONNECT_LABS": "a"})
    assert list(got) == ["connect-labs"] and "canopy-web (save it as GITHUB_TOKEN_CANOPY_WEB)" in wrong
    for bad in ("", "a/../b", "x;y"):
        assert c.chosen(bad, {"GITHUB_TOKEN": "t"})[0] == {} and c.chosen(bad, {"GITHUB_TOKEN": "t"})[1]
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


def test_machines_go_where_the_jobs_are_and_a_queue_in_one_repo_never_shuts_another_out():
    assert c.divide(16, {"labs": 0, "web": 0}, {"labs": 0, "web": 0}, 1) == {"labs": 1, "web": 1}
    assert c.divide(16, {"labs": 4, "web": 0}, {"labs": 0, "web": 2}, 1) == {"labs": 5, "web": 3}
    assert c.divide(16, {"labs": 0, "web": 90}, {"labs": 0, "web": 0}, 1) == {"labs": 1, "web": 15}
    assert c.divide(6, {"labs": 9, "web": 9}, {"labs": 0, "web": 0}, 1) == {"labs": 3, "web": 3}
    assert c.divide(16, {"labs": 1, "web": 0}, {"labs": 2, "web": 1}, 0) == {"labs": 3, "web": 1}


def test_machines_follow_the_jobs_up_to_the_limit_and_go_when_there_are_none():
    w = World(machines=8, hours=3)
    w.go(60)
    w.web_jobs = 20
    w.go(75)
    assert len(w.up) == 8 and len(w.of("labs")) == 1
    w.web_jobs = 0
    w.busy(*w.of("web")[:3])
    w.go(c.IDLE_S - 60)
    assert len(w.up) == 8   # not at once: a job may be on its way
    w.go(180)
    assert len(w.of("web")) == 4 and len(w.of("labs")) == 1 and w.routed   # three at work and one ready
    assert {r["name"] for r in w.registered.values() if r["busy"]} <= set(w.up)


def test_an_idle_machine_makes_room_for_the_repo_whose_jobs_wait():
    w = World(machines=4, hours=3)
    w.go(60)
    w.jobs = 9
    w.go(75)
    assert len(w.of("labs")) == 3
    w.jobs, w.web_jobs = 0, 9
    w.busy(*w.of("web"))
    w.go(c.IDLE_S + 150)
    assert len(w.of("web")) == 3 and len(w.of("labs")) == 1 and len(w.up) == 4


def test_a_machine_just_given_a_job_is_not_ended_as_idle():
    w = World(machines=4, hours=3)
    w.go(60)
    w.jobs = 9
    w.go(75)
    w.jobs = 0
    real, taken = w.runners, w.of("labs")
    w.busy(*taken)                                                                 # GitHub gave them jobs after
    w.runners = lambda repo: [{**r, "busy": False} for r in real(repo)]            # it answered that they were idle
    w.go(c.IDLE_S + 150)
    assert set(taken) <= set(w.up)


def test_an_aws_error_mid_burst_is_shown_and_does_not_stop_the_burst():
    w = World(hours=3)
    w.go(60)
    w.aws_error = "AWS is not answering"
    w.go(90)
    assert "AWS is not answering" in w.b["message"] and w.routed
    w.aws_error = None
    w.go(90)
    assert w.b["message"] == "" and w.b["status"] == "running"


def test_an_aws_error_does_not_leave_the_page_with_an_old_count_of_machines():
    w = World(hours=3)
    w.go(120)
    assert w.b["online"] > 0
    w.registered.clear()     # every machine was lost, and AWS will not say so or start others
    w.jobs, w.aws_error = 5, "AWS is not answering"
    w.go(90)
    assert w.b["status"] == "running" and (w.b["online"], w.b["busy"]) == (0, 0) and w.b["waiting"] > 0


def test_when_aws_and_one_repo_do_not_answer_the_last_known_numbers_stay_and_are_called_old():
    w = World(machines=8, hours=3)
    w.go(60)
    w.jobs, w.web_jobs = 10, 2
    w.go(75)
    w.busy(w.of("labs")[0], w.of("web")[0])
    w.go(75)
    known = {k: w.b[k] for k in ("online", "busy", "waiting", "machines_up")}
    assert known == {"online": 8, "busy": 2, "waiting": 12, "machines_up": 8}
    for w.look_error, w.aws_error in (("HTTP 502", "AWS is not answering"), ("HTTP 502", None)):
        w.go(90)
        assert {k: w.b[k] for k in known} == known and w.b["status"] == "running"
        assert w.b["message"].startswith(c.OLD) and "labs: HTTP 502" in w.b["message"]
        assert w.aws_error is None or w.aws_error in w.b["message"]
    w.look_error = None
    w.go(90)
    assert w.b["message"] == "" and w.b["online"] == 8


def test_the_page_promises_no_machines_when_something_went_wrong():
    """After an AWS error `machines_up` is from an earlier look, so what it leaves over is not "starting"."""
    page = (ROOT / "deploy/ci-burst/app/pages/bursts.jsx").read_text()
    assert "const starting = b.message ? 0 : Math.max(" in page
    assert "{b.message ? '' : starting ?" in page and "requested: b.message ?" in page
    w = World(hours=3)
    w.go(60)
    w.list = lambda: (_ for _ in ()).throw(TimeoutError())     # an error with no words of its own
    w.go(90)
    assert "TimeoutError" in w.b["message"]


def test_the_page_shows_the_machines_that_are_up_beside_those_asked_for():
    page = (ROOT / "deploy/ci-burst/app/pages/bursts.jsx").read_text()
    assert '<Stat label="Machines up" value={`${up} of ${b.machines}`}' in page and "const up = b.online || 0" in page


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
    gh = c.GitHub("org", {"a": "dead", "b": "ok"}, call=call)
    with pytest.raises(RuntimeError, match="a: "):
        gh.route(False)
    assert done == [("DELETE", "https://api.github.com/repos/org/b/actions/variables/CI_HEAVY_RUNNER")]


def test_one_repos_dead_token_does_not_stop_the_others_machines():
    def call(method, url, token, body=None):
        if token == "dead":
            raise c.HttpFailed(url, 401)
        return {"tag_name": "v2.3.4", "assets": [{"name": "actions-runner-linux-x64-2.3.4.tar.gz", "digest": "sha256:" + "a" * 64}]}
    assert c.GitHub("org", {"a": "dead", "b": "ok"}, call=call).release() == ("2.3.4", "a" * 64)
    with pytest.raises(c.HttpFailed):
        c.GitHub("org", {"a": "dead"}, call=call).release()


def test_a_runner_program_without_a_checksum_is_never_used():
    for digest in (None, "", "sha256:abc", "md5:" + "a" * 64):
        rel = {"tag_name": "v2.3.4", "assets": [{"name": "actions-runner-linux-x64-2.3.4.tar.gz", "digest": digest}]}
        with pytest.raises(RuntimeError, match="no checksum"):
            c.GitHub("org", {"a": "t"}, call=lambda *a, rel=rel: rel).release()


def test_only_jobs_waiting_for_our_machines_are_counted_once_each():
    jobs = {1: [("queued", "ci-burst"), ("queued", "ubuntu-latest"), ("in_progress", "ci-burst")],
            2: [("queued", "ci-burst"), ("completed", "ci-burst")]}

    def call(method, url, token, body=None):
        if "/runs?" in url:   # run 1 moves from queued to in progress between the two reads
            return {"workflow_runs": [{"id": 1}] if "status=queued" in url else [{"id": 1}, {"id": 2}]}
        run = int(re.search(r"/runs/(\d+)/jobs", url)[1])
        return {"jobs": [{"status": s, "labels": [label]} for s, label in jobs[run]]}
    assert c.GitHub("org", {"a": "t"}, call=call).waiting("a") == 2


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
    print(json.dumps({{"Reservations": [{{"Instances": [{{"InstanceId": "i-1", "LaunchTime": "2027-01-15T08:00:00+00:00", "Tags": [{{"Key": "repo", "Value": "labs"}}, {{"Key": "Name", "Value": "n"}}]}}]}}]}}))
"""


@pytest.fixture()
def aws(tmp_path, monkeypatch):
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
    assert aws.list() == [{"id": "i-1", "repo": "labs", "name": "n", "since": T0}]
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
    assert c.RUN_S > 5 * 60   # canopy takes a shorter run for a failed one, and waits longer each time to start it again


def test_a_handover_keeps_the_machines_and_where_jobs_go():
    w = World(machines=4, hours=2)
    w.go(120)
    at_work = w.of("web")[0]
    w.busy(at_work)
    w.go(120)
    up, made = set(w.up), w.n
    for _ in range(3):
        w.restart()
        w.t += 30   # canopy's gap before the next start
        w.go(60)
        assert w.routed and w.b["status"] == "running"
        assert at_work in w.up and set(w.up) == up and w.n == made   # the job goes on, and nothing is replaced


    app = json.loads((ROOT / "deploy/ci-burst/app/manifest.json").read_text())["jobs"]["burst"]
    assert app["job"] == "ci-burst" and app["aws"] == {"while_approved": [c.START_ROLE], "until_done": [c.END_ROLE]}


def test_the_app_offers_no_more_than_the_program_allows():
    fields = json.loads((ROOT / "deploy/ci-burst/app/manifest.json").read_text())["collections"]["burst"]["fields"]
    assert (fields["machines"]["max"], fields["hours"]["max"]) == (c.MAX_MACHINES, c.MAX_HOURS) == (16, 8)
    page = (ROOT / "deploy/ci-burst/app/pages/bursts.jsx").read_text()
    offered = page.split('label="At most, machines at once"')[1].split("/>")[0]
    assert max(int(n) for n in re.findall(r"value: '(\d+)'", offered)) == c.MAX_MACHINES


def test_only_the_strictest_github_setting_counts_as_closed_to_strangers():
    said = {"a": {"approval_policy": "all_external_contributors"}, "b": {"approval_policy": "first_time_contributors"},
            "d": {"approval_policy": "first_time_contributors_new_to_github"}, "e": {}}
    gh = c.GitHub("org", dict.fromkeys(said, "t"), call=lambda m, url, *a: said[url.split("/")[5]])
    assert gh.open_to_strangers() == ["b", "d", "e"]


def test_jobs_are_sent_here_whether_or_not_the_variable_is_already_there_and_taken_back_twice():
    there, writes = {"a": "old"}, []

    def call(method, url, token, body=None):
        repo = url.split("/")[5]
        if (method == "POST" and repo in there) or (method == "DELETE" and repo not in there):
            raise c.HttpFailed(url, 409 if method == "POST" else 404)
        writes.append((method, repo))
        there.pop(repo) if method == "DELETE" else there.update({repo: body["value"]})
    gh = c.GitHub("org", {"a": "t", "b": "t"}, call=call)
    gh.route(True)
    assert there == {"a": c.LABEL, "b": c.LABEL} and writes == [("PATCH", "a"), ("POST", "b")]
    gh.route(False)
    gh.route(False)
    assert there == {}


# ---- noticing that one is needed ----------------------------------------------------------------

def look(monkeypatch, tmp_path, runs, started=True, fail=None):
    """One look at GitHub: {(repo, run's status, its age): [(job's status, label, age)]}. What was pressed, and GitHub's calls."""
    calls, pressed, ids = [], [], {i: (key, jobs) for i, (key, jobs) in enumerate(runs.items())}

    def call(method, url, token, body=None):
        calls.append(url)
        assert method == "GET" and not token
        if fail:
            raise c.HttpFailed(url, fail)
        if got := re.search(r"/runs/(\d+)/jobs", url):
            return {"jobs": [{"status": s, "labels": [label], "created_at": c.iso(T0 - age)}
                             for s, label, age in ids[int(got[1])][1]]}
        return {"workflow_runs": [{"id": i, "created_at": c.iso(T0 - age)} for i, ((repo, s, age), _) in ids.items()
                                  if f"/{repo}/" in url and f"status={s}&" in url]}

    def press(method, url, token, body, header):
        pressed.append((method, url, token, header))
        return {"started": started}
    (tmp_path / "canopy-login.json").write_text(json.dumps(
        {"url": "https://c/api/job-access", "header": "X-Canopy-Job", "token": "t", "may": {"read_mail": [], "run_now": [7]}}))
    monkeypatch.setenv("CANOPY_JOB_TOKENS", str(tmp_path))
    assert watch.main(["labs", "web"], call=call, press=press, now=lambda: T0) == 0
    return pressed, calls


HELD = ("queued", "ubuntu-latest", 200)


def test_a_real_queue_has_an_agent_ask_for_a_burst(monkeypatch, tmp_path, capsys):
    pressed, _ = look(monkeypatch, tmp_path, {("labs", "queued", 200): [HELD] * 6, ("web", "in_progress", 400): [HELD] * 4})
    assert pressed == [("POST", "https://c/api/job-access/schedules/7/run-now", "t", "X-Canopy-Job")]
    look(monkeypatch, tmp_path, {("labs", "queued", 200): [HELD] * 10}, started=False)
    assert "already on it" in capsys.readouterr().out


def test_short_or_few_waits_and_a_burst_that_is_on_ask_for_nothing(monkeypatch, tmp_path):
    for runs in ({}, {("labs", "queued", 200): [HELD] * 9},
                 {("labs", "in_progress", 400): [("queued", "ubuntu-latest", 100)] * 30},
                 {("labs", "queued", 200): [HELD] * 9 + [("in_progress", "ubuntu-latest", 200)] * 9},
                 {("labs", "queued", 200): [("queued", "ci-burst", 200)] + [HELD] * 20}):
        assert look(monkeypatch, tmp_path, runs)[0] == []


def test_a_look_stays_within_what_github_allows_without_a_login(monkeypatch, tmp_path, capsys):
    many = {(repo, status, age): [] for repo in ("labs", "web") for status in ("queued", "in_progress") for age in range(200, 220)}
    assert len(look(monkeypatch, tmp_path, many)[1]) * 6 <= 60    # every 10 minutes
    assert look(monkeypatch, tmp_path, {}, fail=403)[0] == [] and "limit" in capsys.readouterr().out
    with pytest.raises(c.HttpFailed):
        look(monkeypatch, tmp_path, {}, fail=404)   # a repo that is gone is a broken watch, and fails out loud


def test_a_blip_at_github_is_tried_again_and_no_credential_is_sent(monkeypatch):
    sent, answers = [], [c.HttpFailed("x", 502), {"ok": 1}]

    def once(method, url, token, body=None):
        sent.append(token)
        if isinstance(answer := answers.pop(0), Exception):
            raise answer
        return answer
    monkeypatch.setattr(watch, "http", once)
    assert watch.unsigned("GET", "u", "secret", sleep=lambda s: None) == {"ok": 1} and sent == ["", ""]


def test_the_watch_runs_as_canopy_starts_it():
    job = yaml.safe_load((ROOT / ".canopy/jobs.yaml").read_text())["jobs"]["ci-burst-watch"]
    done = subprocess.run([sys.executable, *job["run"][1:]], cwd=ROOT, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert done.returncode == 1 and "Run now" in done.stdout and not done.stderr   # its imports work; it has no login here
