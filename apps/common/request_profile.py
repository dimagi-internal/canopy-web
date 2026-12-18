"""Profile one in N requests to chosen routes, and log where a SLOW one spent its CPU.

`SLOW_REQUEST` (apps/common/request_timing.py) says how much of a request was the
database and how much was this thread's CPU. When the CPU is the bigger share and a
fixture cannot reproduce it (prod's data has shapes a test does not), this says which
functions: a `SLOW_PROFILE` line with the request's route template and its top functions
by cumulative and by self time.

Off unless asked: `CANOPY_PROFILE_EVERY` (default 0) profiles every Nth request whose
path contains `CANOPY_PROFILE_MATCH` (default `/vault-keeper`). A profiled request runs
slower (cProfile costs per call), so its `SLOW_REQUEST` line says `profiled=1` and a
measurement leaves it out.

What the line carries is code identity only: `file:line(function)`, the file relative to
`apps/` or `site-packages/` (or the standard library), with a time and a call count. A
profile records no argument, local or return value, and nothing from the request beyond
its route template (`log_redact.path_template`) reaches it.
"""
from __future__ import annotations

import cProfile
import itertools
import logging
import os
import pstats
import threading

logger = logging.getLogger("canopy.slow_requests")

#: Profile every Nth matching request; 0 is off.
EVERY = int(os.environ.get("CANOPY_PROFILE_EVERY", "0") or 0)
#: Which requests are eligible: their path contains this.
MATCH = os.environ.get("CANOPY_PROFILE_MATCH", "/vault-keeper")
#: How many of our own functions the cumulative list names (the library's — the ORM, the
#: driver — are left out of it: their cumulative time is ours, spent through them).
SHOWN = 25
#: How many functions each self-time list names.
SHOWN_SELF = 10

# Frames that wrap every request (the handler, middleware, the API framework, the profiler
# glue): at the top of every cumulative list, and saying nothing about this request.
_WRAPPERS = ("django/core/handlers/", "django/utils/deprecation.py", "asgiref/", "ninja/operation.py",
             "ninja/signature/", "apps/common/", "apps/events/audit.py", "apps/brain/lineage.py",
             "apps/workspaces/request_memo.py", "contextlib.py", "threading.py", "cProfile.py")

_counter = itertools.count(1)
_lock = threading.Lock()


def chosen(path: str) -> bool:
    """Is this request one to profile? Every `EVERY`th whose path matches."""
    if EVERY <= 0 or MATCH not in path:
        return False
    with _lock:
        return next(_counter) % EVERY == 0


def start() -> cProfile.Profile | None:
    """A running profiler on this thread, or None when one cannot run (another profiler
    already holds the thread: the request goes on unprofiled)."""
    prof = cProfile.Profile()
    try:
        prof.enable()
    except ValueError:
        return None
    return prof


def where(filename: str, line: int, func: str) -> str:
    """`agents/credentials/zk.py:338(prime)`: a function's identity, nothing else."""
    if filename == "~":  # a builtin: cProfile names it `<built-in method …>`
        return func.replace("<built-in method ", "{").replace("<method ", "{").rstrip(">") + "}"
    for marker in ("/site-packages/", "/apps/"):
        if marker in filename:
            rest = filename.rsplit(marker, 1)[1]
            return f"{'apps/' if marker == '/apps/' else ''}{rest}:{line}({func})"
    # The standard library or anything else: the file's own name is enough to find it.
    return f"{filename.rsplit('/', 1)[-1]}:{line}({func})"


def summary(prof: cProfile.Profile) -> tuple[str, str]:
    """(`cum=`, `self=`, `ownself=`) for a log line: the top functions by cumulative time
    (our code only: request wrappers and libraries left out), by self time (anything), and
    by self time among our code only, each `where=ms/calls`, `;`-joined."""
    stats = pstats.Stats(prof).stats  # {(file, line, func): (cc, nc, tottime, cumtime, callers)}
    rows = [(where(*key), nc, tt, ct) for key, (cc, nc, tt, ct, _) in stats.items()]

    def wrapper(name: str) -> bool:
        return any(w in name for w in _WRAPPERS) or "__call__" in name

    def library(key) -> bool:
        return key[0] == "~" or "/site-packages/" in key[0] or "/lib/python" in key[0]

    ours = [(where(*key), nc, tt, ct) for key, (cc, nc, tt, ct, _) in stats.items() if not library(key)]
    cum = sorted((r for r in ours if not wrapper(r[0])), key=lambda r: -r[3])[:SHOWN]
    own = sorted(rows, key=lambda r: -r[2])[:SHOWN_SELF]
    own_code = sorted(ours, key=lambda r: -r[2])[:SHOWN_SELF]
    return (";".join(f"{n}={ct * 1000:.1f}ms/{nc}" for n, nc, _, ct in cum),
            ";".join(f"{n}={tt * 1000:.1f}ms/{nc}" for n, nc, tt, _ in own),
            ";".join(f"{n}={tt * 1000:.1f}ms/{nc}" for n, nc, tt, _ in own_code))


def log(prof: cProfile.Profile, method: str, route: str, ms: float) -> None:
    """One `SLOW_PROFILE` line for a slow profiled request."""
    cum, own, own_code = summary(prof)
    logger.warning("SLOW_PROFILE %s %s ms=%d cum=%s self=%s ownself=%s", method, route, ms, cum, own, own_code)
