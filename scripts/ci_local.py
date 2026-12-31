"""Run here what the pull request checks and the merge queue will run for this branch.

    uv run --extra dev python scripts/ci_local.py          # the parts this branch needs, numbered
    uv run --extra dev python scripts/ci_local.py 3        # run part 3; each fits a 10-minute command
    uv run --extra dev python scripts/ci_local.py 3 -n 2   # on a busy machine: two test workers, not CI's four

`.github/workflows/ci.yml` is the one definition: this reads its jobs, answers their `if:` conditions for
the commits not on main, and runs the same shell of the same steps. So a step added there runs here with no
edit, and one only GitHub can run must be named in `ONLY_IN_CI` with the reason (tests/test_ci_local.py).

A part runs all its steps even after one fails, so one run names everything that is wrong. Only its steps of a
second (`AT_ONCE`) run before it waits for other test runs, and it ends there when one fails. CI's tests run
on PostgreSQL, and so do they here once `scripts/test_postgres.sh --setup` has made one. Without it they run on
SQLite, which says nothing about row locks, column lengths or types.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import pre_push  # noqa: E402
from scripts.guards import lock_path, machine_turn, one_at_a_time  # noqa: E402 — the path above finds it

#: The check the ruleset requires; what it needs is what decides a merge.
GATE = "test-backend-gate"
PR, QUEUE = "pull_request", "merge_group"
#: Jobs and steps that cannot run here, and why.
ONLY_IN_CI = {
    "Browser specs (${{ matrix.suite }})": "a browser against PostgreSQL",
    "Turn broker": "a throwaway machine with systemd, as root",
    "Job broker": "a throwaway machine with systemd, as root",
    "Runner on Windows": "a Windows machine",
}
#: Run here only where `POSTGRES` is set up.
MIGRATIONS, CONTRACT = "Run the migration tests", "The published schema of each route this PR changed"
ONLY_ON_POSTGRES = {MIGRATIONS, CONTRACT}
POSTGRES = "scripts/test_postgres.sh"
#: Steps that only prepare GitHub's machine; `_prepare` does what is needed here.
SETUP = {"Set up Python", "Sync dependencies", "Install dependencies", "Start PostgreSQL for the changed test files"}
#: Steps long enough to be parts of their own: how many. The backend suite is `backend_parts`.
PARTS = {"Guard tests": 2, "The test files this PR changed, or that read a doc it changed": 1,
         "The tests about the code this PR changed": 1, CONTRACT: 1, MIGRATIONS: 1}
#: Steps that take a second and import nothing of the project: run before the part waits its turn.
AT_ONCE = {"Lint (ruff — pyflakes)", "dimagi-canopy needs a version bump when its source changes",
           "Published packages need a version bump when their source changes"}
BACKEND = "Run pytest"
#: The whole frontend suite, and into how many: one process running all of it can outgrow node's memory.
VITEST, VITEST_PARTS = "npm run test", 3
ON_POSTGRES = "--ds=config.settings.pgtest --reuse-db --migrations "
#: What a pull request's merge commit was made on; a branch has its base instead.
MERGED_ONTO = "HEAD^1"
#: Step settings that name CI's database or a cache shared by the whole machine.
NOT_HERE = {"DATABASE_URL", "PG_TEST_SOCKET", "PYTHONPYCACHEPREFIX", "GH_TOKEN"}
#: What a step gets of this machine's settings. The rest stays out: an agent's turn holds logins and
#: settings GitHub's machine has not, and a test that finds them behaves otherwise than in CI.
KEPT = re.compile(r"PATH|HOME|USER|LOGNAME|SHELL|LANG|LC_\w+|TERM|TZ|TMPDIR|XDG_\w+|UV_\w+|npm_config_\w+"
                  r"|NODE_EXTRA_CA_CERTS|SSL_CERT_\w+|(?:https?|no)_proxy", re.I)


@contextlib.contextmanager
def _locks_kept(root: Path):
    """A package's `uv run` may rewrite its uv.lock, which is no part of this branch's work."""
    before = {p: p.read_bytes() for p in root.glob("[prs]*/*/uv.lock")}
    try:
        yield
    finally:
        for path, was in before.items():
            if path.read_bytes() != was:
                path.write_bytes(was)


@dataclass(frozen=True)
class Step:
    job: str
    name: str
    run: str
    cwd: str
    env: dict[str, str]
    id: str = ""
    databases: int | None = None  # on PostgreSQL, with a database for each of so many test workers


def evaluate(expression: str, context: dict[str, object]):
    """A GitHub expression, as far as ci.yml uses them. A name it does not know is empty, as in GitHub."""
    def python(part: str) -> str:
        part = re.sub(r"\b[a-z_]+(?:\.[\w-]+)+", lambda m: f"_of({m[0]!r})", part)
        return re.sub(r"!(?!=)", " not ", part.replace("&&", " and ").replace("||", " or "))

    quoted = re.split(r"('[^']*')", expression)
    code = "".join(p if i % 2 else python(p) for i, p in enumerate(quoted)).strip()
    return eval(code, {"__builtins__": {}}, {  # noqa: S307 — this repository's own workflow file
        "_of": lambda name: context.get(name, ""), "fromJSON": json.loads, "always": lambda: True})


def _filled(text: object, context: dict[str, object]) -> str:
    return re.sub(r"\$\{\{(.+?)\}\}", lambda m: str(evaluate(m[1], context)), str(text), flags=re.S)


def _wanted(condition: object, context: dict[str, object]) -> bool:
    text = str(condition if condition is not None else "true").strip()
    text = text[3:-2].strip() if text.startswith("${{") else text
    return text == "true" or bool(evaluate(text, context))


def workflow(root: Path = ROOT) -> dict:
    return yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]


def jobs_of(event: str, jobs: dict) -> dict:
    """The jobs the required check waits for, on this event."""
    return {key: jobs[key] for key in jobs[GATE]["needs"]
            if _wanted(jobs[key].get("if"), {"github.event_name": event})}


def answers_for(key: str, job: dict, context: dict[str, object]) -> dict[str, object]:
    """What the jobs that need this one read of it."""
    return {f"needs.{key}.outputs.{name}": _filled(value, context) for name, value in (job.get("outputs") or {}).items()}


def steps_of(job: dict, context: dict[str, object]) -> list[Step]:
    """The job's shell steps that would run, in order."""
    return [Step(job["name"], s["name"], _filled(s["run"], context), s.get("working-directory", "."),
                 {k: _filled(v, context) for k, v in (s.get("env") or {}).items()}, s.get("id", ""))
            for s in job["steps"] if "run" in s and _wanted(s.get("if"), context)]


def decided_by(job: dict) -> set[str]:
    """The steps whose answers choose the others."""
    return set(re.findall(r"steps\.(\w+)\.outputs", json.dumps([s.get("if", "") for s in job["steps"]])))


def _shell(step: Step, base: str, root: Path, *, quiet: bool = False) -> tuple[int, dict[str, str]]:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp, "output")
        out.touch()
        env = {**{k: v for k, v in os.environ.items() if KEPT.fullmatch(k)}, **{k: v for k, v in step.env.items() if k not in NOT_HERE},
               "CI": "true", "CI_SCOPE_BASE": base, "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(Path(tmp, "summary"))}
        on = [] if step.databases is None else [str(root / POSTGRES), "--run", str(step.databases)]
        code = subprocess.run([*on, "bash", "-e", "-c", step.run], cwd=root / step.cwd, env=env,
                              stdout=subprocess.DEVNULL if quiet else None).returncode
        return code, dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)


def postgres_here(root: Path = ROOT) -> bool:
    script = root / POSTGRES
    return script.is_file() and subprocess.run([script, "--is-set-up"], capture_output=True).returncode == 0


def plan(base: str, root: Path = ROOT, postgres: bool = False) -> tuple[list[tuple[str, list[Step]]], dict[str, str]]:
    """(the parts: a title and its steps; what only CI runs: its name and what it needs)."""
    parts: list[tuple[str, list[Step]]] = []
    only_ci: dict[str, str] = {}
    seen: set[object] = set()
    jobs = workflow(root)
    needs: dict[str, object] = {}
    for event in (PR, QUEUE):
        for key, job in jobs_of(event, jobs).items():
            if "uses" in job:
                if _wanted(job.get("if"), {"github.event_name": event, **needs}):
                    only_ci[job["name"]] = ONLY_IN_CI[job["name"]]
                continue
            context: dict[str, object] = {"github.event_name": event, "github.event.pull_request.base.sha": base,
                                          "matrix.shard": 1}
            choosers = decided_by(job)
            for chooser in (s for s in job["steps"] if s.get("id") in choosers and "run" in s):
                for step in steps_of({**job, "steps": [chooser]}, context):  # one may use the answers before it
                    code, answers = _shell(step, base, root, quiet=True)
                    if code:
                        sys.exit(f"ci_local: `{step.name}` of `{job['name']}` failed, so what CI would run is unknown")
                    context |= {f"steps.{step.id}.outputs.{k}": v for k, v in answers.items()}
            needs |= answers_for(key, job, context)
            if job["name"] in ONLY_IN_CI:
                if steps_of({**job, "steps": [s for s in job["steps"] if s.get("id") not in choosers]}, context):
                    only_ci[job["name"].partition(" (")[0]] = ONLY_IN_CI[job["name"]]
                continue
            together: list[Step] = []
            alone: list[tuple[str, list[Step]]] = []
            for step in steps_of(job, context):
                if step.id in choosers or step.name in SETUP or seen & {step.name, (step.cwd, step.run)}:
                    continue  # a step both events have runs once
                seen |= {step.name, (step.cwd, step.run)}
                if step.name in ONLY_ON_POSTGRES and not postgres:
                    only_ci[step.name] = f"PostgreSQL: {POSTGRES} --setup"
                    continue
                n = PARTS.get(step.name)
                if step.name == BACKEND:
                    n = 2 * int(str(context["steps.scope.outputs.backend_shards"]))
                if step.run == VITEST:
                    n = VITEST_PARTS
                if n is None:
                    together.append(step)
                for i in range(1, (n or 0) + 1):
                    title = {BACKEND: "Backend suite"}.get(step.name, step.name)
                    if step.run == VITEST:
                        mine = replace(step, run=f"{VITEST} -- --shard={i}/{n}")
                    else:
                        mine = step if n == 1 else replace(step, env={**step.env, "PYTEST_SHARD": f"{i}/{n}"})
                    alone.append((title if n == 1 else f"{title}, {i} of {n}", [mine]))
            if together:
                parts.append((job["name"], together))
            parts += alone
    return parts, only_ci


def here(step: Step, base: str, workers: int | None = None, postgres: bool = False) -> Step:
    """The step on this machine: its own PostgreSQL or SQLite, no report file, and as many workers as asked."""
    postgres = postgres and (ON_POSTGRES in step.run or step.name == CONTRACT)
    run = re.sub(r"--junitxml=\S+", "", step.run.replace(MERGED_ONTO, base))
    run = run if postgres else run.replace(ON_POSTGRES, "")
    if workers:
        run = re.sub(r"(?<=\s-n )(?:\d+|auto|logical)\b", str(workers), run)
    spread = re.search(r"\s-n (\d+)", run)
    return replace(step, run=run, databases=(int(spread[1]) if spread else 0) if postgres else None,
                   env={**step.env, **({"VITEST_MAX_WORKERS": str(workers)} if workers else {})})


def _prepare(steps: list[Step], root: Path) -> None:
    if not any(s.cwd == "frontend" for s in steps) or "npm ci" in steps[0].run:
        return
    lock, installed = root / "frontend/package-lock.json", root / "frontend/node_modules/.package-lock.json"
    if not installed.exists() or installed.stat().st_mtime < lock.stat().st_mtime:
        subprocess.run(["npm", "ci", "--ignore-scripts"], cwd=root / "frontend", check=True)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("part", nargs="?", type=int, help="the part to run; none lists them")
    parser.add_argument("-n", "--workers", type=int, help="test workers, instead of CI's number")
    args = parser.parse_args(argv)
    pre_push.install()
    base = _git("merge-base", "origin/main", "HEAD")
    if _git("status", "--porcelain"):
        print("Uncommitted changes do not count towards what is chosen: commit first.", file=sys.stderr)
    if base == _git("rev-parse", "HEAD"):
        sys.exit("Nothing here is ahead of origin/main.")
    postgres = postgres_here()
    parts, only_ci = plan(base, postgres=postgres)
    if args.part is None:
        for i, (title, steps) in enumerate(parts, 1):
            print(f"{i:>3}  {title}" + (f": {', '.join(s.name for s in steps)}" if len(steps) > 1 else ""))
        for name, needs in only_ci.items():
            print(f"  -  {name}: only in CI (needs {needs})")
        print("The database tests run on " + ("this machine's PostgreSQL." if postgres else
              f"SQLite here; for PostgreSQL, as in CI: {POSTGRES} --setup"))
        return 0
    if not 1 <= args.part <= len(parts):
        sys.exit(f"There is no part {args.part}: 1 to {len(parts)}.")
    title, steps = parts[args.part - 1]
    failed: list[str] = []

    def go(some: list[Step]) -> None:
        for step in some:
            print(f"\n== {step.name}", flush=True)
            if _shell(here(step, base, args.workers, postgres), base, ROOT)[0]:
                failed.append(step.name)

    go([s for s in steps if s.name in AT_ONCE])
    if failed:
        print(f"\nFAILED: {', '.join(failed)} (the rest of part {args.part} of {len(parts)}, {title}, has not run)")
        return 1
    what = f"ci_local.py {args.part} ({title})"
    with one_at_a_time(lock_path(), what), machine_turn(what), _locks_kept(ROOT):
        started = time.monotonic()
        _prepare(steps, ROOT)
        go([s for s in steps if s.name not in AT_ONCE])
    took = f"part {args.part} of {len(parts)}, {title}, {time.monotonic() - started:.0f}s, any wait for its turn not counted"
    print(f"\n{'FAILED: ' + ', '.join(failed) if failed else 'Passed'} ({took})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
