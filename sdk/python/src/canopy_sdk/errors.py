"""A product tells canopy which errors it has: one line per kind of failure, never what a failure said.

The product groups its own errors and sends a summary every few minutes; canopy keeps one record per
problem and gives a new one to the agent responsible for the product::

    from canopy_sdk import errors
    from canopy_sdk.products import ProductClient

    client = ProductClient.from_host(host_config, "my-product")
    errors.install(client, release="4f2c1e9", root="/app")       # once, as the process starts

    errors.capture(exc)          # optional: an error your code handled and did not log
    errors.send_test_error()     # proves the connection, without making a problem

In Django call ``canopy_sdk.django.errors.install`` from ``AppConfig.ready`` instead.

WHAT IS CAUGHT, in web requests, background jobs and threads alike: everything logged at ERROR or
above, with the exception it was logged for (``exc_info``, or the one being handled when the line was
logged, so ``logger.error("...")`` inside an ``except`` counts), and an exception nothing handled.
Being refused is not a problem: Django's 404, 403 and bad requests are left out, and any class in
``ignore=``, also when a library logs one as an error (the product's own ``logger.error`` about one still
counts). One exception is counted once, however many times it is logged on its way up. In Django, a 5xx your
code returned without raising is counted under its status (``HTTP503``) at the view that answered.

WHAT IS SENT, and nothing else (``check_report`` is the contract, on both sides): the exception's
class, where in the code it happened, how often, when first and last, the code path of the latest
time (file, function, line), the release, a request id, an area of the product when you name one, and
what kind of process it was (``source``: one serving the site, a background worker, or a copy installed
on somebody's own machine).
Never the message, the log line, local variables, the request or who made it. A file that is not the
product's, a library's or Python's own is only ever ``other``.

It cannot break or slow the product: capturing only counts, in memory; a daemon thread sends; every
failure in here is swallowed; and canopy being away, or not having this route yet, means a slower
retry. A report goes out even when there were no errors, which is how canopy knows the product is
alive rather than silent; with a ``source``, that its website and its worker each are. An installed copy
reports only when it has errors: a closed laptop is not a stopped product.
"""
from __future__ import annotations

import atexit
import collections
import datetime as dt
import importlib.util
import logging
import os
import re
import sys
import sysconfig
import threading
import time
import traceback
import uuid
from collections.abc import Callable, Iterable, Mapping

logger = logging.getLogger("canopy_sdk.errors")

#: How often a running product reports, errors or none.
INTERVAL_SECONDS = 300
#: canopy says a product stopped after this long without a report: long enough for a deploy, or a few lost reports.
SILENT_AFTER_SECONDS = 6 * INTERVAL_SECONDS
#: A kind of error this process has not seen before does not wait for the interval.
NEW_PROBLEM_SECONDS = 15
#: The least time between two reports of one process.
MIN_GAP_SECONDS = 60
#: The longest wait after a report that did not arrive. Several tries fit in SILENT_AFTER_SECONDS, or canopy being
#: away for a while would make every healthy product look stopped once it is back.
MAX_BACKOFF_SECONDS = 2 * INTERVAL_SECONDS
#: What one report may hold.
MAX_PROBLEMS = 100
MAX_FRAMES = 25
MAX_COUNT = 10**9
#: How many requests with an error counted are remembered, so the 5xx one ends in is not counted as well.
MAX_REQUESTS = 1000
#: The class of an ERROR line logged with no exception behind it.
LOGGED_ERROR = "LoggedError"
#: The class of a test error: canopy notes that it arrived and makes no problem of it.
TEST_ERROR = "CanopyTestError"
#: What kind of process a report may come from: one that serves the site, one that works in the background, or a copy
#: installed on somebody's own machine (a CLI, a desktop app). There are many of those and they come and go, so canopy
#: takes their errors and concludes nothing from their silence.
WEB, WORKER, INSTALLED = "web", "worker", "installed"
SOURCES = (WEB, WORKER, INSTALLED)
#: Where a frame is when it is not in the product, a library or Python: named no further.
OTHER = "other"

# What each whole word may look like (`fullmatch`: `$` would let a final newline through). None can hold a sentence,
# an address or a long number.
TYPE = re.compile(r"(?=.{1,150}$)[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
FILE = re.compile(r"(?=.{1,200}$)(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9_./+-]*")
FUNCTION = re.compile(r"(?=.{1,150}$)[A-Za-z_<][A-Za-z0-9_.<>]*")
RELEASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:+-]{0,63}")
REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:=-]{3,99}")
REPORT_ID = re.compile(r"[a-f0-9]{32}")
AREA = re.compile(r"(?=.{1,64}$)[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_DIGITS = re.compile(r"\d{6,}")

REPORT_FIELDS = frozenset({"product", "report_id", "release", "source", "problems"})
PROBLEM_FIELDS = frozenset({"type", "file", "function", "line", "count", "first_at", "last_at", "area",
                            "request_id", "frames"})
PROBLEM_REQUIRED = PROBLEM_FIELDS - {"area", "request_id"}
FRAME_FIELDS = frozenset({"file", "function", "line"})


# ---- the wire --------------------------------------------------------------------


def _object(raw, fields: frozenset, required: frozenset, what: str) -> Mapping:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{what} is an object")
    # The names of unknown fields are not echoed: the caller chose them.
    if set(raw) - fields:
        raise ValueError(f"{what} may hold only {', '.join(sorted(fields))}")
    if missing := required - set(raw):
        raise ValueError(f"{what} needs {', '.join(sorted(missing))}")
    return raw


def _word(raw: Mapping, key: str, pattern: re.Pattern, what: str, *, optional: bool = False) -> str:
    value = raw.get(key, "")
    if optional and value == "":
        return ""
    if not isinstance(value, str) or not pattern.fullmatch(value) or (
            pattern in (TYPE, FILE, FUNCTION) and _DIGITS.search(value)):
        raise ValueError(f"{what}: {key} is not a valid {key.replace('_', ' ')}")
    return value


def _number(raw: Mapping, key: str, least: int, most: int, what: str) -> int:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or not least <= value <= most:
        raise ValueError(f"{what}: {key} is a whole number from {least} to {most}")
    return value


def _time(raw: Mapping, key: str, what: str) -> dt.datetime:
    value = raw.get(key)
    try:
        at = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        raise ValueError(f"{what}: {key} is an ISO 8601 time") from None
    if at.tzinfo is None:
        raise ValueError(f"{what}: {key} needs a time zone")
    return at


def _place(raw: Mapping, what: str) -> dict:
    return {"file": _word(raw, "file", FILE, what), "function": _word(raw, "function", FUNCTION, what),
            "line": _number(raw, "line", 0, 10**6, what)}


def check_report(raw) -> dict:
    """``raw`` as a report, with its times parsed; ValueError naming what is wrong otherwise (never
    quoting it). canopy asks this of every report, so a field that is not listed here cannot be stored."""
    body = _object(raw, REPORT_FIELDS, frozenset({"product", "report_id", "problems"}), "a report")
    out = {"product": _word(body, "product", AREA, "a report"),
           "report_id": _word(body, "report_id", REPORT_ID, "a report"),
           "release": _word(body, "release", RELEASE, "a report", optional=True), "problems": []}
    source = body.get("source", "")
    if source not in ("", *SOURCES):
        raise ValueError(f"a report: source is {', '.join(SOURCES)}, or left out")
    out["source"] = source
    problems = body["problems"]
    if not isinstance(problems, list) or len(problems) > MAX_PROBLEMS:
        raise ValueError(f"problems is a list of at most {MAX_PROBLEMS}")
    for i, given in enumerate(problems, 1):
        what = f"problem {i}"
        p = _object(given, PROBLEM_FIELDS, PROBLEM_REQUIRED, what)
        frames = p["frames"]
        if not isinstance(frames, list) or len(frames) > MAX_FRAMES + 1:
            raise ValueError(f"{what}: frames is a list of at most {MAX_FRAMES + 1}")
        out["problems"].append({
            "type": _word(p, "type", TYPE, what), **_place(p, what),
            "count": _number(p, "count", 1, MAX_COUNT, what),
            "first_at": _time(p, "first_at", what), "last_at": _time(p, "last_at", what),
            "area": _word(p, "area", AREA, what, optional=True),
            "request_id": _word(p, "request_id", REQUEST_ID, what, optional=True),
            "frames": [_place(_object(f, FRAME_FIELDS, FRAME_FIELDS, f"{what}: a frame"), f"{what}: a frame")
                       for f in frames]})
    return out


# ---- where in the code -----------------------------------------------------------

_STDLIB = os.path.normpath(sysconfig.get_paths().get("stdlib") or "") + os.sep
_PACKAGES = re.compile(r"^.*[/\\](?:site|dist)-packages[/\\]")
_NOT_FILE = re.compile(r"[^A-Za-z0-9_./+-]")
_NOT_FUNCTION = re.compile(r"[^A-Za-z0-9_.<>]")
#: This module's and logging's own frames say nothing about where an error came from.
_PLUMBING = {os.path.normcase(__file__), os.path.normcase(logging.__file__)}


def _file_word(path: str) -> str:
    word = _DIGITS.sub("N", _NOT_FILE.sub("_", path.replace("\\", "/")))[-200:].lstrip("./+-")
    return word if FILE.fullmatch(word) else OTHER


def _function_word(name: str) -> str:
    word = _DIGITS.sub("N", _NOT_FUNCTION.sub("_", name or ""))[-150:].lstrip("0123456789.>")
    return word if FUNCTION.fullmatch(word) else "unknown"


def _package_folder(name: str) -> str:
    """Where the package ``name`` is, installed or run from a checkout; "" when it is not here."""
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return ""
    folders = list((spec.submodule_search_locations if spec else None) or [])
    return os.path.normpath(folders[0]) if folders else ""


class _Places:
    """Turns code objects into the words a report may hold. The product's own code is what is under ``root``, named
    relative to it, and the ``packages`` it is installed as, named from the package (``my_tool/main.py``)."""

    def __init__(self, root: str, packages: Iterable[str] = ()):
        self.root = os.path.normpath(os.path.abspath(root)) + os.sep if root else ""
        self.packages = tuple(folder for name in packages if (folder := _package_folder(name)))

    def of(self, code, line) -> tuple[dict, bool]:
        """The frame's place, and whether it is the product's own code."""
        path, name = code.co_filename or "", getattr(code, "co_qualname", code.co_name)
        line = line if isinstance(line, int) and 0 <= line <= 10**6 else 0
        if path.startswith("<frozen "):
            return {"file": "python/frozen", "function": _function_word(name), "line": line}, False
        full = os.path.normpath(path)
        if package := next((p for p in self.packages if full.startswith(p + os.sep)), ""):
            word, own = _file_word(full[len(os.path.dirname(package)) + 1:]), True
        elif packaged := _PACKAGES.match(full):
            word, own = _file_word(full[packaged.end():]), False
        elif self.root and full.startswith(self.root):
            word, own = _file_word(full[len(self.root):]), True
        elif len(_STDLIB) > 2 and full.startswith(_STDLIB):
            word, own = _file_word("python/" + full[len(_STDLIB):]), False
        else:
            word, own = OTHER, False
        if word == OTHER:   # code made at run time, or from somewhere unknown: a name in it could be anyone's
            return {"file": OTHER, "function": OTHER, "line": 0}, False
        return {"file": word, "function": _function_word(name), "line": line}, own


def _class_word(cls: type) -> str:
    module, name = getattr(cls, "__module__", "") or "", getattr(cls, "__qualname__", "") or ""
    if "<" in name:
        name = cls.__name__
    word = _DIGITS.sub("N", name if module in ("", "builtins", "__main__") else f"{module}.{name}")
    for candidate in (word, cls.__name__):
        if TYPE.fullmatch(candidate) and not _DIGITS.search(candidate):
            return candidate
    return "Exception"


# ---- counting --------------------------------------------------------------------


def _expected_classes() -> tuple[type, ...]:
    """Refusals, not failures. Looked up by module so this never imports Django for a product without it."""
    out = []
    for module, names in (("django.core.exceptions", ("PermissionDenied", "SuspiciousOperation", "BadRequest")),
                          ("django.http", ("Http404",))):
        found = sys.modules.get(module)
        out += [cls for n in names if isinstance(cls := getattr(found, n, None), type)]
    return tuple(out)


_MARK = "_canopy_reported"


class Reporter:
    """Counts one process's errors and sends them. Use ``install``; a second one is for tests.

    ``client`` is a ``ProductClient``, or a callable returning one (or None while the product is not
    connected), asked each time something is sent. ``request_id`` and ``area`` are callables giving the
    current request's id and the product area the current code belongs to ("" when there is none).
    ``source`` is what this process is, ``"web"`` or ``"worker"``: canopy then notices when one of them stops while
    the other still reports. ``"installed"`` is a copy on somebody's own machine, whose silence means nothing. Leave it
    out for anything else (a command, a scheduler). ``packages`` names the packages your product is installed as, when
    it does not run from ``root``: their code is the product's own, not a library's. ``heartbeat`` is whether to report
    when there were no errors: every kind of process but an installed copy does."""

    def __init__(self, client, *, release: str = "", root: str = "", packages: Iterable[str] = (), source: str = "",
                 ignore: Iterable[type] = (), request_id: Callable[[], str] | None = None,
                 area: Callable[[], str] | None = None, interval: float = INTERVAL_SECONDS,
                 heartbeat: bool | None = None, clock: Callable[[], float] = time.monotonic):
        self._client = client
        self.release = release if RELEASE.fullmatch(release or "") else ""
        self.source = source if source in SOURCES else ""
        self._places = _Places(root, packages)
        self._ignore = tuple(ignore)
        self._request_id, self._area = request_id, area
        #: Loggers whose lines with no exception behind them are counted elsewhere (`canopy_sdk.django.errors`).
        self.counted_elsewhere: frozenset[str] = frozenset()
        self.heartbeat = self.source != INSTALLED if heartbeat is None else heartbeat
        self.interval, self._clock = interval, clock
        self._here = threading.local()
        self._warned: set[str] = set()
        self._reset()

    def _reset(self) -> None:
        """Empty, with no thread: at the start, and in a forked child (its parent sends what the parent counted)."""
        self._lock = threading.Lock()
        self._sending = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._groups: dict[tuple, dict] = {}
        self._seen: set[tuple] = set()
        self._failed: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._unsent: dict | None = None
        self._failures = 0
        self._last_send: float | None = None
        self._due = self._clock() + NEW_PROBLEM_SECONDS

    # -- capture

    def capture(self, exc: BaseException | None) -> None:
        """Count ``exc``. Never raises, never blocks on the network."""
        self._guarded(lambda: self._exception(exc))

    def on_record(self, record: logging.LogRecord) -> None:
        """Count a log line, if it says something failed. Called while the line is being made, in the thread and
        inside the ``except`` that logs it."""
        level = getattr(record, "levelno", None)
        if not isinstance(level, int) or level < logging.ERROR:
            return
        name = record.name or ""
        # Sentry's own loggers too: they speak of its uploads, not of the product, and it drops these lines itself
        # only after this hook has seen them.
        if name.startswith(("canopy_sdk.errors", "django.security", "sentry_sdk")):
            return
        self._guarded(lambda: self._record(record))

    def server_error(self, status: int, view=None, request_id: str = "") -> None:
        """Count a 5xx the product returned without raising, at ``view``, the function that answered. Not when an error
        of the same request was counted: the 500 a caught exception became is that exception."""
        self._guarded(lambda: self._returned(status, view, request_id))

    def _returned(self, status: int, view, request_id: str) -> None:
        with self._lock:
            if request_id in self._failed:
                del self._failed[request_id]   # a caller may use its id again
                return
        code = getattr(view, "__code__", None)
        places = [self._places.of(code, code.co_firstlineno)] if code else self._stack()
        self._add(f"HTTP{int(status)}", places, request_id)

    def _guarded(self, work: Callable[[], None]) -> None:
        if getattr(self._here, "busy", False):
            return
        self._here.busy = True
        try:
            work()
        except Exception:  # noqa: BLE001 - reporting an error must never be one
            pass
        finally:
            self._here.busy = False

    def _record(self, record) -> None:
        given = record.exc_info
        exc = given[1] if isinstance(given, tuple) and len(given) > 1 else None
        ambient = sys.exc_info()[1]
        if exc is not None:
            self._exception(exc)
        elif ambient is None and record.name in self.counted_elsewhere:
            return
        elif ambient is None:
            self._add(LOGGED_ERROR, self._stack())
        elif not self._expected(ambient):
            self._exception(ambient)
        else:
            # Something expected. The product may still call it an error; a library that logs it does not know better.
            places = self._stack()
            if places and places[-1][1]:
                self._add(LOGGED_ERROR, places)

    def _expected(self, exc: BaseException) -> bool:
        return not isinstance(exc, Exception) or isinstance(exc, self._ignore + _expected_classes())

    def _exception(self, exc) -> None:
        if not isinstance(exc, BaseException) or self._expected(exc):
            return
        link, hops = exc, 0
        while link is not None and hops < 20:   # `raise New from old`: one failure, however it is reworded
            if getattr(link, _MARK, False):
                return
            link, hops = link.__cause__, hops + 1
        try:
            setattr(exc, _MARK, True)
        except Exception:  # noqa: BLE001 - a class that takes no attributes is counted each time it is logged
            pass
        places = [self._places.of(f.f_code, n) for f, n in traceback.walk_tb(exc.__traceback__)]
        self._add(_class_word(type(exc)), places or self._stack())

    def _stack(self) -> list[tuple[dict, bool]]:
        frame, out = sys._getframe(1), []
        while frame is not None and len(out) < 200:
            if os.path.normcase(frame.f_code.co_filename) not in _PLUMBING:
                out.append(self._places.of(frame.f_code, frame.f_lineno))
            frame = frame.f_back
        return out[::-1]

    def _add(self, kind: str, places: list[tuple[dict, bool]], request_id: str = "") -> None:
        own = [i for i, (_, mine) in enumerate(places) if mine]
        at = own[-1] if own else len(places) - 1
        culprit = places[at][0] if places else {"file": OTHER, "function": OTHER, "line": 0}
        frames = [p for p, _ in places[-MAX_FRAMES:]]
        if places and at < len(places) - MAX_FRAMES:
            frames.insert(0, culprit)
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        given = request_id
        request_id = self._ask((lambda: given) if given else self._request_id, REQUEST_ID)
        extra = {"request_id": request_id, "area": self._ask(self._area, AREA)}
        key = (kind, culprit["file"], culprit["function"])
        with self._lock:
            if request_id and not given:   # given: the request's own answer, after which nothing else comes
                self._failed[request_id] = None
                while len(self._failed) > MAX_REQUESTS:
                    self._failed.popitem(last=False)
            group = self._groups.get(key)
            if group is None:
                if len(self._groups) >= MAX_PROBLEMS:
                    return
                group = self._groups[key] = {"type": kind, "count": 0, "first_at": now}
            group.update(culprit, last_at=now, frames=frames, count=min(group["count"] + 1, MAX_COUNT))
            group.update({k: v for k, v in extra.items() if v})
            if key not in self._seen:
                if len(self._seen) < 10_000:
                    self._seen.add(key)
                self._due = min(self._due, self._soonest(NEW_PROBLEM_SECONDS))
                self._wake.set()
        self.start()

    @staticmethod
    def _ask(source: Callable[[], str] | None, pattern: re.Pattern) -> str:
        if source is None:
            return ""
        try:
            value = str(source() or "")
        except Exception:  # noqa: BLE001 - an error with no request id is still an error
            return ""
        return value if pattern.fullmatch(value) else ""

    def _soonest(self, delay: float) -> float:
        soon = self._clock() + delay
        return soon if self._last_send is None else max(soon, self._last_send + MIN_GAP_SECONDS)

    # -- sending

    def start(self) -> None:
        """Start the sender, once per process. ``install`` calls it for a process that keeps running."""
        thread = self._thread
        if thread is not None and thread.is_alive():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, name="canopy-errors", daemon=True)
            try:
                self._thread.start()
            except RuntimeError:   # the interpreter is shutting down: `flush` sends what is left
                self._thread = None

    def _run(self) -> None:
        self._here.busy = True   # an error of the sender's own is never reported
        while True:
            try:
                self._wake.wait(max(0.0, min(self._due - self._clock(), MAX_BACKOFF_SECONDS)))
                self._wake.clear()
                if self._clock() >= self._due:
                    self.send()
            except Exception:  # noqa: BLE001
                self._due = self._clock() + self.interval

    def send(self) -> bool:
        """Send what was counted (or that there was nothing) now; whether canopy took it. A report that did not
        arrive is sent again as it was, with the same id, so none is counted twice."""
        with self._sending:
            was, self._here.busy = getattr(self._here, "busy", False), True
            try:
                return self._send()
            finally:
                self._here.busy = was

    def _send(self) -> bool:
        from .products import ProductError

        with self._lock:
            if self._unsent is None:
                if not self._groups and not self.heartbeat:
                    self._due = self._clock() + self.interval
                    return True
                self._unsent, self._groups = self._report(list(self._groups.values())), {}
            report = self._unsent
        self._last_send = self._clock()
        try:
            client = self._client() if callable(self._client) else self._client
            if client is None:
                return self._retry(None)
            client.report_errors(report)
        except ProductError as exc:
            return self._retry(exc.status, exc.code)
        except Exception as exc:  # noqa: BLE001
            return self._retry(None, type(exc).__name__)
        with self._lock:
            self._unsent, self._failures = None, 0
            self._due = self._soonest(NEW_PROBLEM_SECONDS if self._groups else self.interval)
        return True

    def _retry(self, status: int | None, code: str = "") -> bool:
        if status in (400, 413, 422):   # this report will never be taken: the next one may be
            self._warn(f"canopy refused an error report ({code})")
            with self._lock:
                self._unsent = None
            self._due = self._clock() + self.interval
            return False
        self._failures += 1
        wait = min(self.interval * 2 ** min(self._failures - 1, 10), MAX_BACKOFF_SECONDS)
        if status in (401, 403, 404, 409):
            wait = MAX_BACKOFF_SECONDS
            if status != 404:            # 404: this canopy does not take error reports, or not yet
                self._warn(f"canopy did not accept this product's error report ({code})")
        self._due = self._clock() + wait
        return False

    def _warn(self, said: str) -> None:
        if said not in self._warned and len(self._warned) < 20:
            self._warned.add(said)
            logger.warning("%s", said)

    def _report(self, problems: list[dict]) -> dict:
        source = {"source": self.source} if self.source else {}
        return {"report_id": uuid.uuid4().hex, "release": self.release, **source, "problems": problems}

    def flush(self, timeout: float = 3.0) -> None:
        """Send what is counted before the process ends, giving up after ``timeout`` seconds."""
        if not self._groups and not (self._unsent and self._unsent["problems"]):
            return
        done = threading.Event()

        def last() -> None:
            try:
                if self.send() and self._groups:
                    self.send()
            except Exception:  # noqa: BLE001
                pass
            finally:
                done.set()

        try:
            threading.Thread(target=last, name="canopy-errors-last", daemon=True).start()
        except RuntimeError:
            return
        done.wait(timeout)

    def send_test_error(self) -> dict:
        """Send one test error now and return canopy's answer. Raises ``ProductError`` when it did not arrive,
        which is the point: unlike everything else here, this is for a person watching."""
        from .products import ProductError

        client = self._client() if callable(self._client) else self._client
        if client is None:
            raise ProductError("not_configured", "this product is not connected to canopy")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        place = {"file": "canopy_sdk/errors.py", "function": "send_test_error", "line": 1}
        return client.report_errors(self._report([{"type": TEST_ERROR, **place, "count": 1, "first_at": now,
                                                   "last_at": now, "frames": [place]}]))


# ---- the process's one reporter ----------------------------------------------------

_installed: Reporter | None = None
_hooked = False


def install(client, **options) -> Reporter:
    """Start reporting this process's errors (see ``Reporter`` for the options). Calling it again replaces what it
    reports to; the hooks are placed once and keep whatever hooks were there before."""
    global _installed
    _installed = Reporter(client, **options)
    _hook()
    if _installed.heartbeat:
        _installed.start()
    return _installed


def uninstall() -> None:
    """Stop counting. For tests."""
    global _installed
    _installed = None


def capture(exc: BaseException | None = None) -> None:
    """Count an error your code handled without logging it (default: the one being handled)."""
    if _installed is not None:
        _installed.capture(exc if exc is not None else sys.exc_info()[1])


def send_test_error() -> dict:
    from .products import ProductError

    if _installed is None:
        raise ProductError("not_configured", "errors.install has not been called in this process")
    return _installed.send_test_error()


def _hook() -> None:
    global _hooked
    if _hooked:
        return
    _hooked = True
    # The record factory rather than a handler: it sees every logger, whatever its `propagate`, and neither
    # `dictConfig` nor Celery's logging setup removes it.
    make = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = make(*args, **kwargs)
        reporter = _installed
        if reporter is not None:
            reporter.on_record(record)
        return record

    logging.setLogRecordFactory(factory)

    was_unhandled, was_thread = sys.excepthook, threading.excepthook

    def unhandled(kind, value, tb):
        if _installed is not None:
            _installed.capture(value)
        was_unhandled(kind, value, tb)

    def thread(args):
        if _installed is not None:
            _installed.capture(args.exc_value)
        was_thread(args)

    sys.excepthook, threading.excepthook = unhandled, thread
    if hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=lambda: _installed is not None and _installed._reset())
    atexit.register(lambda: _installed is not None and _installed.flush())
