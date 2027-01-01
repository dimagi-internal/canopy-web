"""The repository's quick rules, checked before a push leaves this machine.

    uv run --extra dev python scripts/pre_push.py     # by hand; git runs it by itself before each push

Git takes no hooks from a repository, so a fresh clone has none. The first test run in a clone puts this one
in its `.git/hooks` (`install`, called by conftest.py and scripts/ci_local.py), unless there is a
pre-push hook already or `core.hooksPath` is set. `git push --no-verify` goes past it.

It runs the lint, the guards that take seconds, the docs' own checks, the version of a published package, the
frontend's API types after a backend change and the changed frontend tests with late answers, all as CI does. A
changed access rule is named, since its pull request needs a review in its text, but stops nothing. The slow guards
are left to scripts/guards.py and CI. Git names the commits it pushes, and the version, the size limits, the time limits and the access
rules are read from those; by hand, from the branch checked out. A commit that holds another version of a limit's guard file than the
folder is left to CI for that limit. The rest reads the files in the folder, so it runs only
when the commit checked out is among those pushed. What takes a second (the lint, the package version, the size limits, bare time limits in changed
tests, the access rules) does not wait for other test runs on the machine, and an error there stops the push at once. A push never waits longer than `TURN` and
`allowed`: on a busy machine what has not finished by then is named and the push goes on. The guards about the changed files go first, but for those with a database, which pytest puts before all others.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import access_review, ci_scope, gen_api_types, guards  # noqa: E402 — the path above finds them

#: An agent's command is cut off after two minutes unless its machine gives more (`allowed`), and a push is one.
LIMIT = 80
#: The most it takes where a command may run longer: agents often put a limit of 200 s on a push themselves.
MOST = 150
#: What the lint and then the wait for another test run on the machine take at most; with the limit still inside the
#: command's own.
TURN = 30
#: A guard file that takes longer than this in CI (tests/fixtures/shard_weights.json) is not a quick one.
QUICK = 3
#: Takes a second, so it runs before the wait.
LINT = {"Lint": [sys.executable, "-m", "ruff", "check", ".", "--quiet", "--select", "F", "--ignore", "F403,F405"]}
#: In the hook as it was put there before. Each checkout's first test run replaced a hook that has it with its own, and
#: older checkouts still do, for all worktrees at once. So HOOK is without it, and they leave it alone.
MARKER = "canopy-web: scripts/pre_push.py"
#: Published to npm: a change to their source needs a new version (ci.yml, "Published packages need a version bump").
PUBLISHED = ("canopy-ui", "canopy-client")
#: More changed frontend test files than this would not finish within LIMIT: CI runs them.
LATE = 10
#: What it ends with to stop the push. Any other end lets it go: a rule broke, not uv or the network.
REFUSED = 9
#: A branch from before this script has nothing to run. `--pushed`: git gives the hook the pushed refs on its stdin.
HOOK = f"""#!/bin/sh
# Put here by canopy-web's first test run (`install` in scripts/pre_push.py).
[ -f scripts/pre_push.py ] && command -v uv >/dev/null || exit 0
uv run --quiet --extra dev python scripts/pre_push.py --pushed
[ $? -ne {REFUSED} ]
"""


def _git(*args: str, cwd: Path = ROOT, strip: bool = True) -> str:
    # In a hook, git names its own repository in the environment; what runs here finds it from the folder.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    said = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
                          errors="surrogateescape", check=False).stdout
    return said.strip() if strip else said


def install(root: Path = ROOT) -> bool:
    """Put the hook into this clone, once. True when it was put there now."""
    if os.environ.get("CI") or os.name == "nt":
        return False
    try:
        # Neither for a folder that is no clone (an archive, a container) or a machine without git.
        where = "" if _git("config", "core.hooksPath", cwd=root) else _git("rev-parse", "--git-path", "hooks/pre-push", cwd=root)
    except OSError:
        return False
    if not where or not (root / ".git").exists():
        return False
    hook = root / where
    if hook.exists() and MARKER not in hook.read_text(errors="replace"):
        return False
    try:
        hook.parent.mkdir(parents=True, exist_ok=True)
        # Whole or not at all: test workers and other sessions may be here at once.
        new = hook.with_name(f"pre-push.{os.getpid()}")
        new.write_text(HOOK)
        new.chmod(0o755)
        new.replace(hook)
    except OSError:
        return False
    return True


def allowed() -> int:
    """Seconds the checks may take. canopy's cloud machines give a command 270 s (`BASH_DEFAULT_TIMEOUT_MS`, which Claude
    Code reads), and beside another session's tests the guards need more than LIMIT."""
    given = os.environ.get("BASH_DEFAULT_TIMEOUT_MS", "")
    # The rest is for TURN, for the push itself and to spare.
    return max(LIMIT, min(MOST, int(given) // 1000 - 75)) if given.isdecimal() else LIMIT


def quick_guards(root: Path = ROOT, changed: list[str] = ()) -> list[str]:
    """The guards that take seconds: those about a `changed` file first, by its name, so a run cut short had them."""
    weights = json.loads((root / "tests/fixtures/shard_weights.json").read_text())
    names = {Path(f).name for f in changed} - {"__init__.py", "models.py", "api.py", "services.py"}

    def about(f: str) -> bool:
        return f in changed or any(name in (root / f).read_text(encoding="utf-8") for name in names)

    # Then the longest first, or one worker is left with them at the end while the others have nothing to do.
    return sorted((f for f in guards.guard_files(root) if weights.get(f, 0) <= QUICK),
                  key=lambda f: (not about(f), -weights.get(f, QUICK)))


def unbumped(base: str, changed: list[str], root: Path = ROOT, head: str = "HEAD") -> list[str]:
    """The published packages whose source changed while their version did not."""
    def version(at: str, path: str) -> str:
        text = _git("show", f"{at}:{path}", cwd=root)
        return json.loads(text)["version"] if text else ""

    out = []
    for package in PUBLISHED:
        folder = f"frontend/packages/{package}"
        if any(f.startswith(f"{folder}/src/") for f in changed):
            now = version(head, f"{folder}/package.json")
            if now and now == version(base, f"{folder}/package.json"):
                out.append(f"{folder}/package.json: src changed but the version is still {now}. Raise it.")
    return out


def _other_rule(rule, files: list[str], root: Path, head: str) -> bool:
    """Whether `head` holds another version of this guard file than the folder, and then says that CI checks `files`.

    The folder's limits would be the wrong ones for it, and its own are code, which is not run here."""
    path = Path(rule.__file__)
    if not files or _git("show", f"{head}:tests/{path.name}", cwd=root, strip=False) == path.read_text(encoding="utf-8"):
        return False
    print(f"{', '.join(files)}: left to CI, as tests/{path.name} in the commit pushed is not the one in this folder.", file=sys.stderr)
    return True


def oversized(base: str, changed: list[str], root: Path = ROOT, head: str = "HEAD") -> list[str]:
    """The changed files over their size limit and longer than in `base`, with how much has to go. The limits are the
    tests' own, which say it too, but only after a minute."""
    from tests import test_claude_md_budget as docs
    from tests import test_runner_size as runner

    out = []
    for path in changed:
        if path == "CLAUDE.md":
            rule, most, unit = docs, docs.CEILING, "characters"
        elif re.fullmatch(r"docs/architecture/[^/]+\.md", path) and Path(path).name not in docs.TOPIC_DOC_ALLOWLIST:
            rule, most, unit = docs, docs.TOPIC_DOC_CEILING, "characters"
        elif path == runner.RUNNER.relative_to(ROOT).as_posix():
            rule, most, unit = runner, runner.MAX_LINES, "lines"
        else:
            continue
        if _other_rule(rule, [path], root, head):
            continue
        size = len if unit == "characters" else lambda text: len(text.splitlines())
        now = size(_git("show", f"{head}:{path}", cwd=root, strip=False))
        if now > most and now > size(_git("show", f"{base}:{path}", cwd=root, strip=False)):
            out.append(f"{path}: {now:,} {unit}, {now - most:,} over its limit of {most:,}. Move a subject to a file of its own "
                       "rather than cutting words.")
    return out


def tight_limits(changed: list[str], root: Path = ROOT, head: str = "HEAD") -> list[str]:
    """The changed tests that hold a busy machine to a few seconds. The rule is its guard's own, which a busy machine cuts off."""
    from tests import test_time_limits as rule

    out, files = [], list(filter(rule.COVERED.fullmatch, changed))
    for path in [] if _other_rule(rule, files, root, head) else files:
        try:
            lines = rule.tight_limits(_git("show", f"{head}:{path}", cwd=root, strip=False))
        except (SyntaxError, ValueError):  # the lint has the word
            continue
        out += [f"{path}:{line}: {rule.INSTEAD}" for line in lines]
    return out


def late_answers(changed: list[str], root: Path = ROOT) -> dict[str, list[str]]:
    """The changed frontend test files with every mock answering 300 ms late, where the frontend is installed."""
    files = [f.removeprefix("frontend/") for f in changed
             if re.fullmatch(r"frontend/.+\.test\.tsx?", f) and (root / f).exists()]
    if not 0 < len(files) <= LATE or not (root / "frontend/node_modules/.bin/vitest").exists():
        return {}
    script = 'cd frontend && VITEST_SLOW_MOCKS_MS=300 exec node_modules/.bin/vitest run --passWithNoTests "$@"'
    return {"The changed frontend tests, with answers 300 ms late": ["sh", "-c", script, "sh", *files]}


def api_types(changed: list[str]) -> dict[str, list[str]]:
    """The committed API types against the schema, when backend code or the types changed and node is here.

    Only stale types stop a push: not npx without a network."""
    may_move = re.compile(r"(?:apps|config)/(?!.*\btests/).+\.py|" + re.escape(gen_api_types.TYPES))
    if not any(may_move.fullmatch(f) for f in changed) or not shutil.which("npx"):
        return {}
    script = f'"$@"; [ $? -ne {gen_api_types.STALE} ]'
    return {"The frontend's API types": ["sh", "-c", script, "sh", sys.executable, "scripts/gen_api_types.py", "--check"]}


def workers(cores: int) -> int:
    """Test workers for the guards. Each loads the whole project first, 20 s of a core: on a machine with more to do than
    cores, four of them were cut off before any had run a test. There, one process and no worker."""
    load = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0
    return 0 if load > cores else max(1, min(4, cores) - 1)


def checks(base: str, changed: list[str], cores: int) -> dict[str, list[str]]:
    """What to run for these files once it is this push's turn: a name and its command."""
    new = [sys.executable, "scripts/ci_new_failures.py", base]
    files = quick_guards(changed=changed)
    if not ci_scope.needed(changed)["backend"]:
        from tests._outside import reads_outside

        files = [f for f in files if reads_outside(f)]
    return {
        "The docs' own checks": [*new, "--only-new-fail", "-q", "--no-header", *ci_scope.DOC_CHECKS],
        "The quick guards": [*new, "-v", "--no-header", "-n", str(workers(cores)), "--dist", "loadfile",
                             "--no-loadscope-reorder", "-m", "guard and not slow_guard and not needs_migrations", *files],
        **api_types(changed),
        **late_answers(changed),
    }


def review_needed(base: str, head: str = "HEAD") -> str:
    """What to say when the push changes an access rule: its pull request fails without a review in its text."""
    try:
        rules = access_review.compare(base, head)
    except (SystemExit, SyntaxError, ValueError) as exc:  # CI has the word
        return f"Could not tell whether an access rule changes ({type(exc).__name__}): run scripts/access_review.py."
    if not rules:
        return ""
    return "\n  ".join((
        "This changes an access rule, so the pull request's text needs a review section, or CI fails it:", *rules,
        "What it must say: uv run --extra dev python scripts/access_review.py (with --body <file> it checks the text).",
        "Until that review is back and in the text, don't queue it (`gh pr merge --auto`)."))


def _ended(how: str, said: str) -> set[str]:
    """The tests a verbose pytest run says ended `how`: "FAILED a.py::test" from its workers, "a.py::test FAILED" without."""
    return {a or b for a, b in re.findall(rf"{how} (\S+::\S+)|(\S+::\S+) {how}\b", said)}


def run(commands: dict[str, list[str]], limit: float | None = None, root: Path = ROOT) -> tuple[list[str], list[str]]:
    """Run them together. (those that failed, those the limit cut short)"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    logs = {name: Path(_git("rev-parse", "--absolute-git-dir", cwd=root), f"pre-push-{i}.log")
            for i, name in enumerate(commands)}
    limit = limit or allowed()
    started = time.monotonic()
    running = {}
    for name, command in commands.items():
        with open(logs[name], "w") as log:
            running[name] = subprocess.Popen(command, cwd=root, env=env, stdout=log, stderr=log,
                                             stdin=subprocess.DEVNULL, start_new_session=True)
    failed, unfinished = [], []
    try:
        for name, process in running.items():
            try:
                code = process.wait(max(0.1, limit - (time.monotonic() - started)))
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)  # its test workers too
                process.wait()
                said = logs[name].read_text(errors="replace")
                ran = len({test.split("::")[0] for test in _ended("PASSED", said)})
                unfinished.append(name + (f" ({ran} test file(s) done)" if ran else ""))
                if known := sorted(_ended("FAILED", said)):
                    failed.append(name)
                    print(f"\n== {name}, as far as they got", *known, sep="\n  ", file=sys.stderr)
                continue
            if code not in (0, 5):  # 5: no test to run
                failed.append(name)
                print(f"\n== {name}\n{logs[name].read_text(errors='replace')[-6000:]}", file=sys.stderr)
    finally:  # stopped itself (a limit on the push): what it started does not stay behind on the machine
        for process in running.values():
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
    return failed, unfinished


def pushed() -> dict[str, list[str]]:
    """The commits to check, each with its branches: those git says it pushes, or by hand the one checked out. A branch deleted (all
    zeros) and a tag are nothing CI would refuse."""
    if "--pushed" not in sys.argv[1:] or sys.stdin.isatty():
        return {"HEAD": []}
    here, out = _git("rev-parse", "HEAD"), {}
    for line in sys.stdin:
        _, commit, ref, _ = line.rsplit(maxsplit=3)  # the first may hold spaces: HEAD@{1 day ago}
        if ref.startswith("refs/heads/") and commit.strip("0"):
            out.setdefault("HEAD" if commit == here else commit, []).append(ref.removeprefix("refs/heads/"))
    return out


def main() -> int:
    pushes, elsewhere = {}, []  # commit -> where it left main, and the files changed since; branches not checked out
    for head, branches in pushed().items():
        base = _git("merge-base", "origin/main", head)
        # -z: git puts a name that is not ASCII in quotes otherwise.
        names = _git("diff", "--name-only", "--no-renames", "-z", f"{base}...{head}") if base else ""
        if names:
            pushes[head] = base, [name for name in names.split("\0") if name]
            elsewhere += branches if head != "HEAD" else []
    if not pushes:
        return 0
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # so that `run` ends what it started
    print("canopy-web: the quick rules, before the push (git push --no-verify goes past them)", file=sys.stderr, flush=True)
    if elsewhere:
        print(f"Not checked out here, so the lint and the guards are left to CI: {', '.join(elsewhere)}.", file=sys.stderr)
    began = started = time.monotonic()
    failed, unfinished = run(LINT, TURN) if "HEAD" in pushes else ([], [])
    for what, rule in (("Published packages need a new version", lambda head, base, changed: unbumped(base, changed, ROOT, head)),
                       ("A file is over its size limit", lambda head, base, changed: oversized(base, changed, ROOT, head)),
                       ("A test has a bare time limit", lambda head, base, changed: tight_limits(changed, ROOT, head))):
        if said := dict.fromkeys(line for head, push in pushes.items() for line in rule(head, *push)):
            failed.append(what)
            print(f"\n== {what}", *said, sep="\n  ", file=sys.stderr)
    for review in dict.fromkeys(filter(None, (review_needed(base, head) for head, (base, _) in pushes.items()))):
        print(f"\n{review}\n", file=sys.stderr, flush=True)
    if not failed and "HEAD" not in pushes:
        return 0
    if not failed:
        again = LINT if unfinished else {}  # cut off on a machine too busy for it: once more, beside the guards
        with guards.machine_turn("the push's check", most=max(0, TURN - (time.monotonic() - began))):
            started = time.monotonic()
            left = began + TURN + allowed() - started
            failed, unfinished = run({**again, **checks(*pushes["HEAD"], os.cpu_count() or 1)}, min(allowed(), max(1, left)))
    took = f"{time.monotonic() - started:.0f}s"
    if unfinished:
        print(f"Not finished in {took}: {', '.join(unfinished)}. Run scripts/guards.py, or wait for CI.",
              file=sys.stderr)
    if failed:
        print(f"Not pushed ({took}). CI would refuse it: {', '.join(failed)}.", file=sys.stderr)
        return REFUSED
    if not unfinished:
        print(f"The quick rules hold ({took}). Next: scripts/ci_local.py lists the rest of what CI runs.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
