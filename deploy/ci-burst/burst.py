"""One CI burst: the job the canopy app "GitHub CI" starts once a workspace owner approves it.

canopy runs this on one of its machines (.canopy/jobs.yaml) and restarts it while the burst is on. It keeps
no state of its own: the burst's record in the app, AWS and GitHub are the state, so a restart carries on.
What it may use is in $CANOPY_JOB_TOKENS/canopy-run.json, which canopy refreshes and takes away at the end:
the record's address and token, the GitHub tokens, and two AWS roles. The one that starts machines goes when
the approved time is up; the one that ends them stays until everything is down.

Order that must hold: jobs are routed here only once a machine is online, and routed back to GitHub
BEFORE anything is torn down. A job sent to a label nobody serves waits for up to a day.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from itertools import zip_longest
from pathlib import Path

ORG, REGION = "dimagi-internal", "us-east-1"
LABEL, VARIABLE, TAG = "ci-burst", "CI_HEAVY_RUNNER", "ci-burst"
TYPES = ("m7a.xlarge", "m7i.xlarge", "m6a.xlarge", "m6i.xlarge")   # 4 vCPU / 16 GB, like GitHub's
MAX_MACHINES, MAX_HOURS = 16, 8    # at once; about $4.50 an hour if all are up. The app's form has the same limits
START_S, WIND_DOWN_S, STUCK_S, STEP_S = 15 * 60, 45 * 60, 4 * 60, 15
BOOT_S = 8 * 60       # a machine takes about 75 seconds to come online; one still absent after this is replaced
UNSERVED_S = 10 * 60  # jobs waiting this long with no machine online go back to GitHub
RUN_S = 15 * 60     # then hand over to a fresh start: often, so every burst does it, and not only the long ones that must
LOOK_S = 55          # between looks at GitHub: each costs a call for every run that is on, from a person's 5,000 an hour
AT_ONCE = 4          # machines started side by side; each takes about 4 seconds
START_ROLE, END_ROLE = "ci-burst", "ci-burst-destroy"
SPARE = 1             # machines each repo keeps ready beyond its jobs
IDLE_S = 3 * 60       # one with nothing to do for this long, beyond the spare, is ended
OLD = "GitHub did not answer for every repo, so the numbers of machines and jobs are from an earlier look."


class HttpFailed(RuntimeError):
    def __init__(self, what: str, status: int, detail: str = ""):
        super().__init__(f"{what}: HTTP {status} {detail[:300]}")
        self.status = status


class Over(Exception):
    """canopy no longer gives this burst anything: it ended, or the app was switched off."""


def http(method: str, url: str, token: str, body: dict | None = None, header: str = "Authorization"):
    req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "ci-burst",
        **({header: f"Bearer {token}" if header == "Authorization" else token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raise HttpFailed(f"{method} {url.split('?')[0]}", e.code, e.read().decode(errors="replace")) from None


class GitHub:
    """The repos that opted in, each through its own admin's token: {repo: token}.

    A token works only on the repos its maker chose, and is opened from the locked vault for this burst alone. It carries GitHub's repository "Administration"
    permission, the only one that manages a repo's runners, so this class is the whole of what is done with it:
    runners, one variable, and reads. The calls count against that person's GitHub limit (5,000 an hour).
    """
    API = "https://api.github.com"
    WORKFLOW = "ci.yml"   # the one workflow whose jobs opt in, in every repo

    def __init__(self, org: str, repos: dict[str, str], call=http):
        self.org, self.repos, self.call = org, repos, call

    def __call__(self, method: str, repo: str, path: str, body: dict | None = None):
        return self.call(method, f"{self.API}/repos/{self.org}/{repo}/actions/{path}", self.repos[repo], body)

    def pages(self, repo: str, path: str, key: str) -> list[dict]:
        rows: list[dict] = []
        for page in range(1, 11):
            got = self("GET", repo, f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")[key]
            rows += got
            if len(got) < 100:
                break
        return rows

    def route(self, on: bool) -> None:
        """Every repo is tried even if one fails: one expired token must not strand another repo's jobs."""
        failed = []
        for repo in self.repos:
            try:
                if not on:
                    self._ignore(404, "DELETE", repo, f"variables/{VARIABLE}")
                elif self._ignore(409, "POST", repo, "variables", {"name": VARIABLE, "value": LABEL}):
                    self("PATCH", repo, f"variables/{VARIABLE}", {"name": VARIABLE, "value": LABEL})
            except Exception as e:  # noqa: BLE001 -- raised below, with the others
                failed.append(f"{repo}: {e}")
        if failed:
            raise RuntimeError("could not change where jobs go. " + "; ".join(failed))

    def _ignore(self, status: int, *call) -> bool:
        try:
            self(*call)
            return False
        except HttpFailed as e:
            if e.status != status:
                raise
            return True

    def open_to_strangers(self) -> list[str]:
        """Repos where some outside pull request could run without a yes, and so reach a machine of ours."""
        return [r for r in self.repos if self("GET", r, "permissions/fork-pr-contributor-approval")
                .get("approval_policy") != "all_external_contributors"]

    def runners(self, repo: str) -> list[dict]:
        return [{**r, "repo": repo} for r in self.pages(repo, "runners", "runners") if r["name"].startswith(f"{LABEL}-")]

    def forget(self, repo: str, runner_id: int) -> None:
        self._ignore(404, "DELETE", repo, f"runners/{runner_id}")

    def waiting(self, repo: str) -> int:
        """The jobs asking for our label that no machine has taken. A call for each run that is on."""
        runs = {r["id"] for s in ("queued", "in_progress")
                for r in self.pages(repo, f"workflows/{self.WORKFLOW}/runs?status={s}", "workflow_runs")}
        return sum(j["status"] == "queued" and LABEL in j["labels"]
                   for run in runs for j in self.pages(repo, f"runs/{run}/jobs", "jobs"))

    def new_runner(self, repo: str) -> dict:
        return self("POST", repo, "runners/generate-jitconfig", {
            "name": f"{LABEL}-{uuid.uuid4().hex[:10]}", "runner_group_id": 1, "labels": [LABEL], "work_folder": "work"})

    def release(self) -> tuple[str, str]:
        """The current runner program's version and checksum."""
        refused = None
        for token in self.repos.values():
            try:
                rel = self.call("GET", f"{self.API}/repos/actions/runner/releases/latest", token)
                break
            except HttpFailed as e:   # one repo's dead token must not stop the others' machines
                refused = e
        else:
            raise refused or RuntimeError("no repo to ask with")
        version = rel["tag_name"].lstrip("v")
        asset = next(a for a in rel["assets"] if a["name"] == f"actions-runner-linux-x64-{version}.tar.gz")
        digest = (asset.get("digest") or "").removeprefix("sha256:")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise RuntimeError(f"GitHub gave no checksum for runner {version}")
        return version, digest


def divide(total: int, waiting: dict[str, int], busy: dict[str, int], spare: int) -> dict[str, int]:
    """How many machines each repo should have now: its running jobs, its waiting ones and `spare`, at most `total`
    in all. A machine serves one repo only, so when they do not all fit, the repo furthest short gets the next
    one, but every repo keeps its spare: a queue in one never shuts another out."""
    want = {r: max(spare, busy[r]) for r in waiting}
    need = {r: busy[r] + n + spare for r, n in waiting.items()}
    while sum(want.values()) < total and (short := [r for r in want if want[r] < need[r]]):
        want[max(short, key=lambda r: need[r] - want[r])] += 1
    return want


def chosen(names: str, secrets: dict[str, str]) -> tuple[dict[str, str], str]:
    """The repos a burst names that have a token (GITHUB_TOKEN_<REPO>, else a shared GITHUB_TOKEN), and what is
    wrong with the rest, "" if nothing. Both, because a burst already on must still take the good repos' jobs back."""
    repos, missing = {}, []
    for name in dict.fromkeys(re.split(r"[\s,]+", (names or "").strip())):
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", name) or name in (".", ".."):
            return {}, "Pick at least one repo." if not name else f"{name!r} is not a repo's name."
        own = "GITHUB_TOKEN_" + re.sub(r"[^A-Z0-9]", "_", name.upper())
        token = secrets.get(own) or secrets.get("GITHUB_TOKEN")
        if token:
            repos[name] = token
        else:
            missing.append(f"{name} (save it as {own})")
    return repos, f"No GitHub token is saved for {', '.join(missing)}." if missing else ""


class Access:
    """What canopy lets this run use, as of now; the last copy once the file is gone."""

    def __init__(self, path: Path):
        self.path, self.doc = path, json.loads(path.read_text())

    def __call__(self) -> dict:
        try:
            self.doc = json.loads(self.path.read_text())
        except (OSError, ValueError):
            pass
        return self.doc


class Canopy:
    """The one record this burst is: read it, and act on it as the app's `controller`."""

    def __init__(self, access, call=http):
        self.access, self.call = access, call

    def _go(self, method: str, path: str = "", body: dict | None = None) -> dict:
        a = self.access()
        try:
            got = self.call(method, a["url"] + path, a["token"], body, header="X-Canopy-App-Job")
        except HttpFailed as e:
            if e.status == 404:
                raise Over from None
            raise
        return {**got["data"], "until": ts(got["access_until"])}

    def burst(self) -> dict:
        return self._go("GET")

    def act(self, action: str, **values) -> dict:
        return self._go("POST", f"/actions/{action}", {"input": values})


class AwsFailed(RuntimeError):
    def __init__(self, text: str):
        super().__init__(" ".join(text.split())[-300:])
        found = re.search(r"error occurred \((\w+)\)", text)
        self.code = found[1] if found else ""


class Aws:
    """`aws ec2`, as one of this run's roles. No secret is put on a command line."""

    def __init__(self, access):
        self.access = access

    def may(self, role: str) -> bool:
        keys = self.access()["aws"].get(role)
        return bool(keys) and ts(keys["Expiration"]) > time.time() + 30

    def __call__(self, role: str, *args: str) -> dict:
        keys = self.access()["aws"].get(role)
        if not keys:
            raise AwsFailed(f"the role {role} is no longer open to this burst")
        res = subprocess.run(["aws", "ec2", *args, "--output", "json"], capture_output=True, text=True, timeout=90, env={
            "PATH": f"/usr/local/bin:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": os.environ.get("HOME", "/tmp"),
            "AWS_REGION": REGION, "AWS_PAGER": "", "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_ACCESS_KEY_ID": keys["AccessKeyId"], "AWS_SECRET_ACCESS_KEY": keys["SecretAccessKey"],
            "AWS_SESSION_TOKEN": keys["SessionToken"]})
        if res.returncode:
            raise AwsFailed(res.stderr)
        return json.loads(res.stdout) if res.stdout.strip() else {}


class Machines:
    def __init__(self, aws):
        self.aws, self.subnets = aws, None

    def may_launch(self) -> bool:
        return self.aws.may(START_ROLE)

    def list(self) -> list[dict]:
        got = self.aws(END_ROLE, "describe-instances", "--filters", f"Name=tag:{TAG},Values=runner",
                       "Name=instance-state-name,Values=pending,running")
        rows = []
        for i in (i for r in got["Reservations"] for i in r["Instances"]):
            tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
            rows.append({"id": i["InstanceId"], "repo": tags.get("repo", ""), "name": tags.get("Name", ""),
                         "since": ts(i.get("LaunchTime"))})
        return rows

    def launch(self, repo: str, name: str, user_data: str) -> None:
        if self.subnets is None:
            got = self.aws(START_ROLE, "describe-subnets", "--filters", f"Name=tag:{TAG},Values=network")
            self.subnets = sorted(n["SubnetId"] for n in got["Subnets"])
        tags = f"Tags=[{{Key=Name,Value={name}}},{{Key={TAG},Value=runner}},{{Key=repo,Value={repo}}}]"
        first, last = int(name[-2:], 16), None
        with tempfile.NamedTemporaryFile("w", suffix=".sh") as f:   # 0600; aws reads and encodes it
            f.write(user_data)
            f.flush()
            for kind in TYPES:
                for k in range(len(self.subnets)):
                    try:
                        self.aws(START_ROLE, "run-instances", "--count", "1", "--instance-type", kind,
                                 "--launch-template", "LaunchTemplateName=ci-burst,Version=$Latest",
                                 "--subnet-id", self.subnets[(first + k) % len(self.subnets)],
                                 "--user-data", f"file://{f.name}", "--tag-specifications",
                                 f"ResourceType=instance,{tags}", f"ResourceType=volume,{tags}")
                        return
                    except AwsFailed as e:
                        if e.code not in ("InsufficientInstanceCapacity", "Unsupported"):
                            raise
                        last = e
        raise RuntimeError("AWS has no 4-core machines free right now") from last

    def terminate(self, ids: list[str]) -> None:
        if ids:
            self.aws(END_ROLE, "terminate-instances", "--instance-ids", *ids)


def boot_script(jit: str, minutes: int, version: str, sha256: str) -> str:
    text = (Path(__file__).parent / "boot.sh").read_text()
    for name, value, shape in (("JITCONFIG", jit, r"[A-Za-z0-9+/=_-]+"), ("MINUTES", str(minutes), r"[1-9]\d*"),
                               ("VERSION", version, r"[\d.]+"), ("SHA256", sha256, r"[0-9a-f]{64}")):
        if not re.fullmatch(shape, value):
            raise ValueError(f"unexpected {name} for the boot script")
        text = text.replace(f"@{name}@", value)
    if len(text.encode()) > 16384:
        raise ValueError("the boot script is over EC2's 16 KB limit")
    return text


def ts(text: str | None) -> float:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() if text else 0.0


def iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Controller:
    """`github` makes the GitHub side from the record's repos, and says what is wrong with them, "" if nothing."""

    def __init__(self, canopy: Canopy, machines: Machines, github, now=time.time):
        self.canopy, self.machines, self.github, self.now = canopy, machines, github, now
        self.gh, self.until, self._release = None, None, None
        self.idle: dict[str, float] = {}   # a machine with nothing to do: since when
        self.jobs: dict[str, int] = {}     # by repo, running and waiting: what the last look counted
        self.listed: dict[str, str] = {}   # the machines AWS last listed: {name: repo}
        self.routed = False   # whether THIS process has sent jobs here; a fresh one says it again

    def tick(self) -> int:
        """One look and one step. Seconds until the next, or 0 when there is nothing left to do."""
        try:
            b = self.canopy.burst()
        except Over:
            return self.abandon()
        except Exception as e:  # noqa: BLE001 -- canopy is down: carry on, but never past the approved time
            print("cannot read canopy:", e)
            return self.abandon() if self.until and self.now() > self.until else STEP_S
        self.until = b["until"]
        if self.gh is None:
            self.gh, wrong = self.github(b.get("repos") or "")
            if wrong:
                if b["status"] != "requested":
                    wrong += f" Delete the {VARIABLE} variable in that repo's Actions settings, or its jobs will wait."
                return self.end("failed", wrong)
        step = {"requested": self.requested, "running": self.running, "winding_down": self.winding_down}.get(b["status"])
        return step(b) if step else self.abandon()

    def abandon(self) -> int:
        if self.gh is not None:
            print(self.unroute() or "jobs are back on GitHub")
        self.clear()
        return 0

    def unroute(self) -> str:
        """Jobs back to GitHub; what went wrong, if anything did. It never keeps the machines from being ended."""
        try:
            self.gh.route(False)
            return ""
        except Exception as e:  # noqa: BLE001
            return f"{e}. Delete the {VARIABLE} variable in that repo's Actions settings, or its jobs will wait."

    def clear(self) -> None:
        self.machines.terminate([m["id"] for m in self.machines.list()])
        for r in self.look(jobs=False)[1] if self.gh else []:   # GitHub drops one we miss itself, in a day
            try:
                self.gh.forget(r["repo"], r["id"])
            except Exception as e:  # noqa: BLE001 -- it refuses while it still thinks the runner is busy
                print("could not remove a runner from GitHub's list:", e)

    def end(self, status: str, message: str) -> int:
        """`finish` comes last: canopy locks everything the moment it is said."""
        wrong = self.unroute()
        self.clear()
        self.canopy.act("report", machines_up=0, online=0, busy=0)
        self.canopy.act("finish", status="failed" if wrong else status, message=f"{wrong} {message}".strip()[:500],
                        finished_at=iso(self.now()))
        return 0

    def look(self, jobs: bool = True) -> tuple[dict[str, int], list[dict], str]:
        """Jobs waiting by repo, our runners, and what went wrong. A repo GitHub would not answer for is left out
        of the first, and never hides another. Jobs are read first: one taken in between counts twice, not never."""
        waiting, runners, wrong = {}, [], []
        for repo in self.gh.repos:
            try:
                n = self.gh.waiting(repo) if jobs else 0
                runners += self.gh.runners(repo)
                waiting[repo] = n
            except Exception as e:  # noqa: BLE001 -- shown on the page, and tried again at the next look
                print(f"look, {repo}:", e)
                wrong.append(f"{repo}: {e}")
        return waiting, runners, " ".join(wrong)

    def fill(self, want: dict[str, int], total: int, ends: float) -> tuple[int, str]:
        """Launch what is missing, never past `total`: how many machines are up or coming, and what went wrong.
        A repo that cannot get a machine never keeps another from getting its own."""
        have = self.machines.list()
        self.listed = {m["name"]: m["repo"] for m in have}
        up, wrong = len(have), {}
        minutes = max(5, int((ends + WIND_DOWN_S - self.now()) / 60))
        short = [[repo] * (n - sum(m["repo"] == repo for m in have)) for repo, n in want.items()]
        todo = [repo for turn in zip_longest(*short) for repo in turn if repo]   # in turns: none waits for another's
        todo = todo[:max(0, total - up)]
        with ThreadPoolExecutor(AT_ONCE) as pool:
            while todo:
                now, todo = todo[:AT_ONCE], todo[AT_ONCE:]
                for repo, made in [(repo, pool.submit(self.start_one, repo, minutes)) for repo in now]:
                    try:
                        made.result()
                        up += 1
                    except Exception as e:  # noqa: BLE001 -- shown on the page, and tried again at the next look
                        print(f"start, {repo}:", e)
                        wrong[repo] = f"{repo}: {e}"
                todo = [repo for repo in todo if repo not in wrong]
        return up, " ".join(wrong.values())

    def replace_gone(self, b: dict) -> None:
        """Between two looks at GitHub: a machine AWS no longer lists has done its job, so start the one that takes its
        place now, for the jobs the last look counted. AWS is asked, and not GitHub, whose calls are limited."""
        before, self.listed = self.listed, {m["name"]: m["repo"] for m in self.machines.list()}
        gone = [repo for name, repo in before.items() if name not in self.listed and repo in self.jobs]
        for repo in gone:
            self.jobs[repo] = max(0, self.jobs[repo] - 1)
        if gone:
            total = int(b["machines"])
            self.fill(divide(total, self.jobs, dict.fromkeys(self.jobs, 0), SPARE), total, b["until"])

    def drop_idle(self, want: dict[str, int], runners: list[dict]) -> None:
        """End machines a repo no longer has jobs for: they cost money, and may hold a place another repo needs.
        GitHub is told first, and refuses for one that has just been given a job."""
        have = self.machines.list()
        ids = {m["name"]: m["id"] for m in have}
        free = [r for r in runners if r["status"] == "online" and not r["busy"] and r["name"] in ids]
        self.idle = {r["name"]: self.idle.get(r["name"], self.now()) for r in free}
        extra = {repo: sum(m["repo"] == repo for m in have) - n for repo, n in want.items()}
        for r in free:
            if extra.get(r["repo"], 0) > 0 and self.now() - self.idle[r["name"]] >= IDLE_S:
                try:
                    self.gh.forget(r["repo"], r["id"])
                except Exception as e:  # noqa: BLE001 -- busy after all: leave it
                    print("kept a machine GitHub would not let go:", e)
                    continue
                self.machines.terminate([ids[r["name"]]])
                extra[r["repo"]] -= 1

    def start_one(self, repo: str, minutes: int) -> None:
        self._release = self._release or self.gh.release()
        made = self.gh.new_runner(repo)
        try:
            self.machines.launch(repo, made["runner"]["name"], boot_script(made["encoded_jit_config"], minutes, *self._release))
        except BaseException:
            self.gh.forget(repo, made["runner"]["id"])
            raise

    def drop_hung(self, runners: list[dict]) -> None:
        """End machines GitHub has listed as offline since they started: each holds a place and costs money.
        One that GitHub does not list has had its job and is powering off."""
        dead = {r["name"] for r in runners if r["status"] != "online" and not r["busy"]}
        self.machines.terminate([m["id"] for m in self.machines.list()
                                 if m["name"] in dead and self.now() - m["since"] > BOOT_S])

    def send_jobs_here(self, runners: list[dict]) -> bool:
        """Route jobs to our machines, once every repo has one online. True once that is so."""
        if not self.routed and {r["repo"] for r in runners if r["status"] == "online"} >= set(self.gh.repos):
            self.gh.route(True)
            self.routed = True
        return self.routed

    @staticmethod
    def told(wrong: str, unseen: str) -> str:
        """What went wrong, for the page."""
        return " ".join(filter(None, [OLD if unseen else "", wrong, unseen]))[:400]

    @staticmethod
    def seen(runners: list[dict], waiting: dict[str, int] | None, unseen: str) -> dict:
        """What a look at GitHub counted. Nothing when some repo did not answer: the page keeps the last whole count
        (and `OLD` says so), because a part of it reads as machines lost and jobs gone."""
        if unseen:
            return {}
        return {"online": sum(r["status"] == "online" for r in runners), "busy": sum(r["busy"] for r in runners),
                **({} if waiting is None else {"waiting": sum(waiting.values())})}

    def report(self, b: dict, up: int, **more) -> None:
        """Numbers for the page."""
        seen = ts(b.get("seen_at"))
        was = b.get("machines_up") or 0   # the time since the last look cost what was up then, not what is up now
        spent = (b.get("machine_minutes") or 0) + (was * (self.now() - seen) / 60 if seen else 0)
        self.canopy.act("report", machines_up=up, machine_minutes=round(spent, 1), seen_at=iso(self.now()), **more)

    # one method per status

    def ends(self, b: dict) -> float:
        """When jobs stop coming here: a little before the approved time, while a waiting job can still get a machine."""
        return b["until"] - min(15 * 60, b["hours"] * 900)

    def requested(self, b: dict) -> int:
        hours, want, repos = b["hours"], int(b["machines"]), self.gh.repos
        if not (0 < hours <= MAX_HOURS and len(repos) <= want <= MAX_MACHINES):
            return self.end("failed", f"Ask for {len(repos)} to {MAX_MACHINES} machines and up to {MAX_HOURS} hours.")
        if self.now() - (b["until"] - hours * 3600) > min(START_S, hours * 1800):
            return self.end("failed", "Not every repo had a machine online in time, so no jobs were sent to them. "
                            + (b.get("message") or ""))
        try:
            if not self.machines.list() and (risky := self.gh.open_to_strangers()):
                return self.end("failed", f"Outside pull requests can run without approval in {', '.join(risky)}. "
                                "Change that in the repo's Actions settings first.")
            up, wrong = self.fill(dict.fromkeys(repos, SPARE), want, b["until"])   # more once jobs come
            _, runners, unseen = self.look(jobs=False)
            self.drop_hung(runners)
            ready = self.send_jobs_here(runners)
        except Exception as e:  # noqa: BLE001 -- shown on the page; retried until START_S
            print("start:", e)
            self.canopy.act("report", message=self.told(str(e) or type(e).__name__, ""))
            return STEP_S
        if ready:
            self.canopy.act("mark_running", started_at=iso(self.now()), ends_at=iso(self.ends(b)))
        self.report(b, up, message=self.told(wrong, unseen), **self.seen(runners, None, unseen))
        return STEP_S

    def running(self, b: dict) -> int:
        if self.now() >= self.ends(b):
            self.canopy.act("mark_ending")
            return STEP_S
        if self.routed and self.now() - ts(b.get("seen_at")) < LOOK_S:
            self.replace_gone(b)
            return STEP_S
        waiting, runners, unseen = self.look()
        try:
            self.drop_hung(runners)
            busy = self.busy(waiting, runners)
            self.jobs = {repo: n + busy[repo] for repo, n in waiting.items()}
            want = divide(int(b["machines"]), waiting, busy, SPARE)
            self.drop_idle(want, runners)
            up, wrong = self.fill(want, int(b["machines"]), b["until"])
            # A fresh start cannot know that jobs still come here: canopy may have ended the last one early.
            self.send_jobs_here(runners)
        except Exception as e:  # noqa: BLE001 -- said on the page; the burst still ends on time
            print("run:", e)
            self.canopy.act("report", message=self.told(str(e) or type(e).__name__, unseen),
                            **self.seen(runners, waiting, unseen))
            return STEP_S
        limits, before = self.stuck(waiting, runners), dict(re.findall(r"(\S+)=([^\s,]+)", b.get("stuck_since") or ""))
        since = {repo: before.get(repo) or iso(self.now()) for repo in limits}   # each repo's own wait
        if late := [repo for repo, most in limits.items() if self.now() - ts(since[repo]) > most]:
            return self.end("failed", f"No machine of ours took the jobs waiting in {', '.join(late)}, so new jobs went "
                            f"back to GitHub's. Cancel and re-run any job still queued. {wrong} {unseen}".strip())
        self.report(b, up, message=self.told(wrong, unseen), **self.seen(runners, waiting, unseen),
                    stuck_since=", ".join(f"{repo}={at}" for repo, at in since.items()))
        return STEP_S

    @staticmethod
    def busy(repos, runners: list[dict]) -> dict[str, int]:
        return {repo: sum(r["busy"] for r in runners if r["repo"] == repo) for repo in repos}

    @staticmethod
    def stuck(waiting: dict[str, int], runners: list[dict]) -> dict[str, int]:
        """Repos with jobs waiting and none running here, and how long that may last: longer with no machine
        online, when new ones may be on their way."""
        out = {}
        for repo, n in waiting.items():
            mine = [r for r in runners if r["repo"] == repo]
            if n and not any(r["busy"] for r in mine):
                out[repo] = STUCK_S if any(r["status"] == "online" for r in mine) else UNSERVED_S
        return out

    def winding_down(self, b: dict) -> int:
        late = self.now() - ts(b.get("ending_at")) > WIND_DOWN_S
        if wrong := self.unroute():
            if late:
                return self.end("done", "The machines are gone.")
            self.canopy.act("report", message=wrong[:400])
            return STEP_S
        waiting, runners, unseen = self.look()
        if unseen and not late:   # not knowing is not the same as nothing left
            self.canopy.act("report", message=self.told("", unseen))
            return STEP_S
        busy = self.busy(waiting, runners)
        left = sum(waiting.values()) + sum(busy.values())
        # Past the approved time nothing new can start, so a job no machine here will take is not waited for.
        alone = left and not self.machines.may_launch() and not any(x["status"] == "online" for x in runners)
        quiet = 0 if left and not alone else int(b.get("quiet") or 0) + 1
        if late or quiet >= 2:   # twice: a job can be between "queued" and "busy" at the moment we look
            return self.end("done", "Everything is shut down." + (
                f" {left} jobs were still waiting or running; cancel and re-run them." if left else ""))
        total = int(b["machines"])
        up, wrong = (self.fill(divide(total, waiting, busy, 0), total, self.now()) if self.machines.may_launch()
                     else (len(self.machines.list()), ""))
        self.report(b, up, quiet=quiet, message=wrong[:400], **self.seen(runners, waiting, unseen))
        return 2 * STEP_S


def main(now=time.time, sleep=time.sleep) -> int:
    folder = os.environ.get("CANOPY_JOB_TOKENS", "")
    if not folder or not (path := Path(folder) / "canopy-run.json").exists():
        print("This runs only as the GitHub CI app's approved job, in canopy.")
        return 1
    access = Access(path)

    def github(names: str) -> tuple[GitHub, str]:
        repos, wrong = chosen(names, access()["secrets"])
        return GitHub(ORG, repos), wrong
    c = Controller(Canopy(access), Machines(Aws(access)), github)
    until = now() + RUN_S
    while now() < until:
        try:
            wait = c.tick()
        except Over:
            continue   # the next look clears up
        except Exception as e:  # noqa: BLE001 -- one bad answer never ends a burst's only watcher
            print(f"{type(e).__name__}: {e}", flush=True)
            wait = STEP_S
        if not wait:
            return 0
        sleep(wait)
    print("handing over to a fresh start")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    sys.exit(main())
