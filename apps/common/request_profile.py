"""Profile one in N requests to chosen routes, and log where a SLOW one spent its CPU.

`SLOW_REQUEST` (apps/common/request_timing.py) says how much of a request was the
database and how much was this thread's CPU. When the CPU is the bigger share and a
fixture cannot reproduce it (prod's data has shapes a test does not), this says which
functions: a `SLOW_PROFILE` line with the request's route template and its top functions
by cumulative and by self time.

Off unless asked: `CANOPY_PROFILE_EVERY` (default 0) profiles every Nth request whose
path contains `CANOPY_PROFILE_MATCH` (default `/vault-keeper`). A profiled request runs
slower (the sampler takes the GIL every few ms), so its `SLOW_REQUEST` line says `profiled=1` and a
measurement leaves it out.

The profile is of the request's OWN thread: a sampler reads that thread's stack every
`INTERVAL_S` (`sys._current_frames`). cProfile is not used: since Python 3.12 it records
every thread of the process (it rides `sys.monitoring`), so a request's profile carried
whatever ran beside it — a fleet tick, other requests — as if the request had run it.

What the line carries is code identity only: `file:line(function)`, the file relative to
`apps/` or `site-packages/` (or the standard library), with a time and a call count. A
profile records no argument, local or return value, and nothing from the request beyond
its route template (`log_redact.path_template`) reaches it.
"""
from __future__ import annotations

import itertools
import logging
import os
import sys
import threading
import time
from collections import Counter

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
#: How often the sampler reads the request thread's stack.
INTERVAL_S = 0.002

# Frames that wrap every request (the handler, middleware, the API framework, the profiler
# glue): at the top of every cumulative list, and saying nothing about this request.
_WRAPPERS = ("django/core/handlers/", "django/utils/deprecation.py", "asgiref/", "ninja/operation.py",
             "ninja/signature/", "apps/common/", "apps/events/audit.py", "apps/brain/lineage.py",
             "apps/workspaces/request_memo.py", "contextlib.py", "threading.py")

_counter = itertools.count(1)
_lock = threading.Lock()


def chosen(path: str) -> bool:
    """Is this request one to profile? Every `EVERY`th whose path matches."""
    if EVERY <= 0 or MATCH not in path:
        return False
    with _lock:
        return next(_counter) % EVERY == 0


class Sampler:
    """Reads one thread's stack every `INTERVAL_S` until `disable`: per function, the time
    it was on the stack (cumulative) and at its top (self), and how often it was seen."""

    def __init__(self, thread_id: int) -> None:
        self.thread_id = thread_id
        self.cum: Counter = Counter()
        self.own: Counter = Counter()
        self.seen: Counter = Counter()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="request-profile", daemon=True)

    def _run(self) -> None:
        last = time.monotonic()
        while not self._stop.wait(INTERVAL_S):
            frame = sys._current_frames().get(self.thread_id)
            now = time.monotonic()
            dt, last = now - last, now
            if frame is None:
                continue
            top, on_stack = None, set()
            while frame is not None:
                code = frame.f_code
                key = (code.co_filename, code.co_firstlineno, code.co_name)
                top = top or key
                on_stack.add(key)
                frame = frame.f_back
            self.own[top] += dt
            for key in on_stack:
                self.cum[key] += dt
                self.seen[key] += 1

    def enable(self) -> None:
        self._thread.start()

    def disable(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1)


def start() -> Sampler:
    """A sampler of the calling (request) thread, running."""
    sampler = Sampler(threading.get_ident())
    sampler.enable()
    return sampler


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


def summary(prof: Sampler) -> tuple[str, str, str]:
    """(`cum=`, `self=`, `ownself=`) for a log line: the top functions by time on the stack
    (our code only: request wrappers and libraries left out), by time at the top (anything),
    and by time at the top among our code only, each `where=ms/samples`, `;`-joined."""
    def wrapper(name: str) -> bool:
        return any(w in name for w in _WRAPPERS) or "__call__" in name

    def library(key) -> bool:
        return "/site-packages/" in key[0] or "/lib/python" in key[0] or key[0].startswith("<")

    def line(pairs) -> str:
        return ";".join(f"{where(*k)}={t * 1000:.1f}ms/{prof.seen[k]}" for k, t in pairs)

    ours = {k: t for k, t in prof.cum.items() if not library(k)}
    cum = sorted(((k, t) for k, t in ours.items() if not wrapper(where(*k))), key=lambda kt: -kt[1])[:SHOWN]
    own = sorted(prof.own.items(), key=lambda kt: -kt[1])[:SHOWN_SELF]
    own_code = sorted(((k, t) for k, t in prof.own.items() if not library(k)), key=lambda kt: -kt[1])[:SHOWN_SELF]
    return line(cum), line(own), line(own_code)


def log(prof: Sampler, method: str, route: str, ms: float) -> None:
    """One `SLOW_PROFILE` line for a slow profiled request."""
    cum, own, own_code = summary(prof)
    logger.warning("SLOW_PROFILE %s %s ms=%d cum=%s self=%s ownself=%s", method, route, ms, cum, own, own_code)
