"""Run the structural guards in one command that fits a cloud agent's 270-second wait.

`pytest -n 4 -m guard` spreads each file's tests over every worker, so each worker repeats that file's
sweep of the source, and every worker imports the whole suite to find the guards. This keeps a file on one
worker and hands pytest only the files that hold a guard.

    uv run python scripts/guards.py              # all of them, one worker per core
    uv run python scripts/guards.py --part 1/4   # a quarter of the files: on a busy machine, run 1/4 to 4/4,
                                                 # one after another
    uv run python scripts/guards.py -k tenancy   # anything else goes to pytest

Each run uses every core, so runs started together take turns: those of one checkout until the one before is
done, those of other checkouts and other users of the machine for a while (`MACHINE_WAIT`), then they share. One
that waits says so every half minute. A time limit you put on a command counts its waiting too, so start the parts one after another.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARK = re.compile(r"\bmark\.guard\b")


def guard_files(root: Path = ROOT) -> list[str]:
    """The test files that mark a guard, as paths from `root`."""
    found = (p for top in ("apps", "tests") for p in (root / top).rglob("test_*.py"))
    return sorted(str(p.relative_to(root)) for p in found if MARK.search(p.read_text(encoding="utf-8")))


def split_args(argv: list[str]) -> tuple[str, list[str]]:
    """Our `--part`, and everything else for pytest."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--part", default="1/1")
    known, extra = parser.parse_known_args(argv)
    return known.part, extra


def part_of(files: list[str], part: str) -> list[str]:
    """Part N of M of `files`; the M parts together hold each file once."""
    found = re.fullmatch(r"(\d+)/(\d+)", part)
    n, m = (int(found[1]), int(found[2])) if found else (0, 0)
    if not 1 <= n <= m:
        sys.exit(f"--part {part}: give N/M with N from 1 to M, e.g. --part 1/4")
    return files[n - 1::m]


def command(extra: list[str], cores: int, part: str = "1/1") -> list[str]:
    return [sys.executable, "-m", "pytest", "-n", str(cores), "--dist", "loadfile", "-m", "guard",
            *part_of(guard_files(), part), *extra]


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _ahead(held) -> str:
    """The run that holds the lock: what it is, its process and since when."""
    held.seek(0)
    try:
        run = json.loads(held.read())
        return f"{run['what']} (process {run['pid']}, started {time.time() - run['since']:.0f}s ago)"
    except (ValueError, KeyError, TypeError):  # it has the lock and has not written yet
        return "another run"


#: The longest a run waits for the machine's other test runs before it shares the cores with them: one that hangs,
#: or somebody who only holds the lock, must not stop everybody's.
MACHINE_WAIT = 90


def machine_lock(shared: Path = Path("/run/lock")) -> Path:
    """One lock for every checkout and user of this machine. Agents' sessions have a user and a /tmp each, so it is
    in the folder Linux keeps for this; elsewhere it is one per user."""
    return (shared if os.access(shared, os.W_OK) else Path(tempfile.gettempdir())) / "canopy-web-tests.lock"


def _open_shared(lock: Path):
    """The lock file, for any user to open. Linux refuses to "create" another user's file in a shared folder even
    where it may be written, so it is opened first and made only when it is not there."""
    try:
        return open(os.open(lock, os.O_RDWR), "r+")
    except FileNotFoundError:
        held = open(lock, "a+")
        os.chmod(lock, 0o666)
        return held


@contextlib.contextmanager
def machine_turn(what: str = "a run", say=_say, lock: Path | None = None, most: float = MACHINE_WAIT):
    """Wait, for `most` seconds, for the test runs of this machine's other checkouts and users."""
    try:
        import fcntl
        held = _open_shared(lock or machine_lock())
    except (ImportError, OSError):  # no lock to be had: share the cores
        yield
        return
    with held:
        began, said = time.monotonic(), False
        while True:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() - began >= most:
                    say(f"Another test run still has this machine after {most:.0f}s; {what} starts beside it and will be slow.")
                    break
                if not said:  # never what is in the file: another user wrote it
                    said = True
                    say(f"WAITING, nothing has run yet: another test run on this machine goes first. "
                        f"{what} starts when it ends, or in {most:.0f}s.")
                time.sleep(0.2)
        yield


@contextlib.contextmanager
def one_at_a_time(lock: Path, what: str = "a run", say=_say, every: float = 30):
    """Wait for this checkout's other test runs: together they finish later than in turn, or not at all."""
    try:
        import fcntl
    except ImportError:  # Windows has no flock: runs there share the cores
        yield
        return
    with open(lock, "a+") as held:
        began, said = time.monotonic(), None
        while True:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                waited = time.monotonic() - began
                if said is None or waited - said >= every:
                    said = waited
                    say(f"WAITING, nothing has run yet: {what} waits its turn behind {_ahead(held)}. "
                        f"Waited {waited:.0f}s so far.")
                time.sleep(0.2)
        if said is not None:
            say(f"Waited {time.monotonic() - began:.0f}s for its turn; {what} starts now.")
        held.truncate(0)
        held.write(json.dumps({"what": what, "pid": os.getpid(), "since": time.time()}))
        held.flush()
        yield


def lock_path(root: Path = ROOT) -> Path:
    """One lock per checkout and user, outside the repository."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(tempfile.gettempdir()) / f"canopy-web-guards-{uid}-{hashlib.sha256(str(root).encode()).hexdigest()[:12]}.lock"


if __name__ == "__main__":
    part, extra = split_args(sys.argv[1:])
    cmd = command(extra, os.cpu_count() or 1, part)
    with one_at_a_time(lock_path(), f"guards.py --part {part}"), machine_turn(f"guards.py --part {part}"):
        started = time.monotonic()
        code = subprocess.call(cmd, cwd=ROOT)
    _say(f"guards.py --part {part}: ran {time.monotonic() - started:.0f}s, its wait not counted")
    sys.exit(code)
