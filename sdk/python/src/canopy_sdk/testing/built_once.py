"""`@built_once`: a fixture whose database rows are built once per test file, not once per test.

Write it where `@pytest.fixture` would go, on a fixture that sets up rows and returns them:

    @built_once
    def w():
        owner = user_named("jj")
        return {"owner": owner, "ws": owned_workspace("connect", owner)}

Nothing changes for a test. The rows are built inside a transaction that stays open while the
file's tests run; each test runs in its own savepoint over it, rolled back when it ends, and gets
its own deep copy of what the fixture returned. So a test may write to the rows and to the
objects, and the next one still starts from the world as built.

- **What it may ask for:** `db`, `client`, other `@built_once` fixtures, and a *switch*: an ordinary
  fixture that touches no rows and asks for nothing but `settings`, `monkeypatch`, other switches and
  `request`, of which it may read `request.node` (its test's markers)
  (`key = pytest.fixture(software_server_key)`). A switch is on while the world is built, off again,
  then on for each test as usual; the file's own autouse fixtures must be switches too, unless they ask
  for the world themselves and so come after it. Anything
  else a single test owns (`monkeypatch` itself, `tmp_path`) is refused.
- **What it may not do:** yield, or change anything besides the database and what it returns.
- **A test that commits** (`transaction=True`) gets the fixture built afresh, as before.
- **It is never old:** a world is rebuilt after `MAX_AGE` seconds, so a heartbeat "just now" is.
- **Only what a test asks for is there:** rows of a fixture it does not name are rolled back first.

Turn it on in the root `conftest.py` (needs Django and pytest-django):

    pytest_plugins = ["canopy_sdk.testing.built_once"]

    from canopy_sdk.testing import built_once
    built_once.configure(whole_run=["myproject"], around_build=my_fakes)

`whole_run` names the conftest folders (from pytest's root) whose autouse fixtures hold for every
test there is, so they are not one file's switches. A world is built between tests, when those are
off: `around_build` is a context manager, entered for each build, that stands in for them (network
fakes on, caches empty).
"""
from __future__ import annotations

import contextlib
import copy
import functools
import inspect
import time
import types

import pytest
from pytest_django.fixtures import Settings

MAX_AGE = 5.0
_whole_run = {"", "."}
_around_build = contextlib.nullcontext


def configure(*, whole_run=(), around_build=None) -> None:
    """A project's own arrangements, from its root conftest (see the module's docstring)."""
    global _around_build
    _whole_run.update(whole_run)
    _around_build = around_build or contextlib.nullcontext


#: Fixtures of pytest and its plugins that are one test's.
_ONE_TESTS_OWN = {"tmp_path", "tmpdir", "capsys", "capfd", "caplog", "recwarn", "mailoutbox", "db", "rf"}


class _Worlds:
    """The worlds open on this process, innermost last: (fixture function,
    transaction, what it and every one beneath it returned, by fixture function)."""

    def __init__(self):
        self.stack: list[tuple] = []
        self.module = None
        self.opened = 0.0
        self.marks: tuple = ()    # its test's markers, when a switch reads them
        self.switched: dict = {}  # fixture function -> the switches' values it was built with
        self.current: dict = {}   # what the running test may copy from
        self.error: Exception | None = None   # why the running test's world could not be built
        self.copies: dict = {}    # its deepcopy memo: two fixtures naming one row give one object

    def drop(self, keep: int = 0) -> None:
        while len(self.stack) > keep:
            _, atomic, _ = self.stack.pop()
            error = _Rollback()
            atomic.__exit__(_Rollback, error, None)


class _Rollback(Exception):
    pass


_worlds = _Worlds()


def built_once(fn):
    if inspect.isgeneratorfunction(fn) or inspect.iscoroutinefunction(fn):
        raise TypeError(f"@built_once fixture {fn.__name__} must return its rows, not yield them")

    @functools.wraps(fn)
    def fixture(*args, **kwargs):
        if _worlds.error is not None:
            raise _worlds.error
        if fixture in _worlds.current:
            for name, value in _worlds.switched.get(fixture, {}).items():
                if kwargs[name] is not value and kwargs[name] != value:
                    raise pytest.UsageError(f"`{name}` gave the shared world one thing and this test another, so "
                                            f"`{fn.__name__}` would hold the wrong one: make it a plain @pytest.fixture")
            return copy.deepcopy(_worlds.current[fixture], _worlds.copies)
        return fn(*args, **kwargs)

    fixture.built_once = fn
    return pytest.fixture(fixture)


def _plan(item) -> list[tuple]:
    """The `@built_once` fixtures `item` names, each after the ones it needs: (function, arguments).
    An argument is `None` (`db`), another of them, or a `_Switch`."""
    defs = item._fixtureinfo.name2fixturedefs
    plan: dict = {}

    def add(name: str, depth: int = 1):
        fixture = defs[name][-depth].func
        if fixture in plan:
            return fixture
        args = {}
        for arg in inspect.signature(fixture.built_once).parameters:
            if arg == "db":
                args[arg] = None
                continue
            # A fixture that extends the one it overrides takes it by its own name.
            up = depth + 1 if arg == name else 1
            found = defs.get(arg, ())
            if len(found) >= up and hasattr(found[-up].func, "built_once"):
                args[arg] = add(arg, up)
            else:
                args[arg] = _Switch(arg)
        plan[fixture] = args
        return fixture

    named = [n for n in item.fixturenames if defs.get(n) and hasattr(defs[n][-1].func, "built_once")]
    for name in sorted(named, key=lambda n: _place(defs[n][-1].func.built_once)):
        add(name)
    return list(plan.items())


class _Switch(str):
    """The name of an ordinary fixture that only changes settings or patches (see the module's docstring)."""


@contextlib.contextmanager
def _switched_on(item, names: list[str], blocker):
    """Those switches on, as they are for a test; their values by name."""
    defs = item._fixtureinfo.name2fixturedefs
    patch, settings, on, running = pytest.MonkeyPatch(), Settings(_is_pytest_django=True), {}, []
    on.update(monkeypatch=patch, settings=settings, request=types.SimpleNamespace(node=item))

    def turn_on(name: str, asked_by: str):
        if name in on:
            return on[name]
        fn = defs[name][-1].func if defs.get(name) else None
        if fn is None or name == asked_by.strip('`') or hasattr(fn, "built_once") or name in _ONE_TESTS_OWN:
            raise pytest.UsageError(f"{asked_by} asks for `{name}`, which one test owns or makes: a @built_once world "
                                    "is built from `db`, `client`, other @built_once fixtures and switches only")
        value = fn(**{a: turn_on(a, f"`{name}`") for a in inspect.signature(fn).parameters})
        if inspect.isgenerator(value):
            running.append(value)
            value = next(value)
        on[name] = value
        return value

    try:
        with blocker.block():   # a switch that made rows would make them twice
            for name in names:
                if name in ("monkeypatch", "settings"):
                    raise pytest.UsageError(f"a @built_once fixture asks for `{name}`: what it changes would not be "
                                            "there for the tests; put that part in a fixture of its own")
                turn_on(name, "a @built_once fixture or its file")
        yield on
    finally:
        with blocker.block():
            for generator in reversed(running):
                next(generator, None)
            settings._finalize()
            patch.undo()


def _of_the_file(item) -> list[str]:
    """The fixtures every test of its file gets unasked: autouse ones, and the module's `usefixtures`."""
    defs = item._fixtureinfo.name2fixturedefs
    asked = [n for m in item.getparent(pytest.Module).own_markers if m.name == "usefixtures" for n in m.args]
    # The whole run's own hold for every test, or forget what the last one left.
    unasked = [n for n in item.session._fixturemanager._getautousenames(item)
               if defs.get(n) and defs[n][-1].baseid not in _whole_run]

    def on_a_world(name: str, seen=()) -> bool:
        """It is a world, or asks for one: then it acts on rows already built, so it comes after them."""
        fn = defs[name][-1].func if defs.get(name) and name not in seen else None
        return fn is not None and (hasattr(fn, "built_once") and fn.built_once is not browser or any(
            on_a_world(a, (*seen, name)) for a in inspect.signature(fn).parameters))

    return [n for n in unasked + asked if defs[n][-1].scope == "function" and not on_a_world(n)]


def _marks(item, switches: list[str]) -> tuple:
    """`item`'s markers if any of the switches could read them: a world built under others is not its."""
    defs, seen = item._fixtureinfo.name2fixturedefs, set()

    def reads(name: str) -> bool:
        if name == "request" or name in seen or not defs.get(name):
            return name == "request"
        seen.add(name)
        return any(reads(a) for a in inspect.signature(defs[name][-1].func).parameters)

    if not any([reads(name) for name in switches]):
        return ()
    return tuple(sorted(f"{m.name}{m.args}{m.kwargs}" for m in item.iter_markers() if m.name != "parametrize"))


def _place(fn) -> tuple:
    return fn.__code__.co_filename, fn.__code__.co_firstlineno


def _open(item, blocker) -> None:
    """Have exactly the worlds `item` names open, reusing the ones already there."""
    plan = _plan(item)
    module = item.getparent(pytest.Module)
    asked = [a for _, args in plan for a in args.values() if isinstance(a, _Switch)]
    marks = _marks(item, _of_the_file(item) + asked) if plan else _worlds.marks
    if module is not _worlds.module or marks != _worlds.marks or time.monotonic() - _worlds.opened > MAX_AGE:
        _worlds.drop()
    _worlds.marks = marks
    wanted = {fixture for fixture, _ in plan}
    keep = 0
    while keep < len(_worlds.stack) and _worlds.stack[keep][0] in wanted:
        keep += 1
    _worlds.drop(keep)
    have = _worlds.stack[-1][2] if _worlds.stack else {}
    todo = [p for p in plan if p[0] not in have]
    if todo:
        # A world of the whole run's own (a default workspace, `client`) needs nothing a file switches on.
        shared = {d.func for found in item._fixtureinfo.name2fixturedefs.values() for d in found
                  if d.baseid in _whole_run}
        own = any(f not in shared for f, _ in todo)
        switches = (_of_the_file(item) if own else []) + asked
        for name in switches:
            if (defs := item._fixtureinfo.name2fixturedefs.get(name)) and defs[-1].cached_result is not None:
                raise pytest.UsageError(f"`{name}` was on for this test before its database was open, and building the "
                                        "shared world would turn it off: mark the file `django_db`")
        with _switched_on(item, switches, blocker) as on:
            _build(module, todo, on, blocker)
    _worlds.current = _worlds.stack[-1][2] if _worlds.stack else {}


def _build(module, plan, on: dict, blocker) -> None:
    from django.db import transaction

    for fixture, args in plan:
        if not _worlds.stack:
            _worlds.opened, _worlds.module = time.monotonic(), module
            module.addfinalizer(functools.partial(_close, blocker))
        # Built on a copy of the worlds beneath: it may change their objects, and when it is dropped
        # they are as they were.
        values = copy.deepcopy(_worlds.stack[-1][2]) if _worlds.stack else {}
        atomic = transaction.atomic()
        atomic._from_testcase = True   # `atomic(durable=True)` in the product runs over it, as over a TestCase's
        atomic.__enter__()
        _worlds.stack.append((fixture, atomic, values))
        with _around_build():
            values[fixture] = fixture.built_once(**{
                k: on[v] if isinstance(v, _Switch) else v and values[v] for k, v in args.items()})
        _refuse_what_a_copy_would_share(fixture, values[fixture])
        _worlds.switched[fixture] = {k: on[v] for k, v in args.items() if isinstance(v, _Switch)}


_PLAIN = (str, bytes, int, float, tuple, frozenset, type, types.FunctionType, types.ModuleType, type(None))


def _refuse_what_a_copy_would_share(fixture, value) -> None:
    """`copy.deepcopy` hands back the same class and the same function, so a class whose
    attributes the fixture set, or a function holding its objects, would carry one test's changes
    to the next. (A test client's middleware is shared by design: it keeps nothing.)"""
    from django.test.client import AsyncClientHandler, ClientHandler

    def of_a_function(fn, memo):
        for cell in fn.__closure__ or ():
            if not isinstance(cell.cell_contents, _PLAIN):
                raise pytest.UsageError(f"@built_once fixture `{fixture.__name__}` returns a function that holds "
                                        f"{type(cell.cell_contents).__name__}: every test would share it. Make it a "
                                        "method, a helper that takes the world, or a plain @pytest.fixture")
        return fn

    def of_a_class(cls, memo):
        if "test" in cls.__module__ and any(
                not name.startswith("__") and not isinstance(held, _PLAIN) and not hasattr(held, "__get__")
                for name, held in vars(cls).items()):
            raise pytest.UsageError(f"@built_once fixture `{fixture.__name__}` returns the class `{cls.__name__}` with "
                                    "its objects on it: every test would share it. Return an instance of it, or make "
                                    "it a plain @pytest.fixture")
        return cls

    dispatch = {types.FunctionType: of_a_function, type: of_a_class,
                **dict.fromkeys((ClientHandler, AsyncClientHandler), lambda handler, memo: handler)}
    before = dict(copy._deepcopy_dispatch)
    copy._deepcopy_dispatch.update(dispatch)
    try:
        copy.deepcopy(value)
    finally:
        copy._deepcopy_dispatch.clear()
        copy._deepcopy_dispatch.update(before)


def _close(blocker) -> None:
    with blocker.unblock():
        _worlds.drop()


def _commits(item) -> bool:
    marker = item.get_closest_marker("django_db")
    return bool(marker and (marker.kwargs.get("transaction") or marker.kwargs.get("reset_sequences")
                            or marker.args and marker.args[0])
                or {"transactional_db", "live_server", "django_db_reset_sequences"} & set(item.fixturenames))


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    # A shared world is built just before a test's own transaction opens. Marked, that is the first thing a
    # test does; opened by a fixture asking for `db`, it can come after the file's switches are already on.
    for item in items:
        found = getattr(item, "_fixtureinfo", None)
        worlds = found and any(
            defs and getattr(defs[-1].func, "built_once", browser) is not browser
            for defs in (found.name2fixturedefs.get(name) for name in item.fixturenames))
        if worlds and not item.get_closest_marker("django_db") and not _commits(item):
            item.add_marker(pytest.mark.django_db)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    _worlds.current, _worlds.copies, _worlds.error = {}, {}, None


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef, request):
    # The moment before pytest-django opens the test's own transaction: the database is ready and
    # unused, so what is built here is under the test, not in it.
    if fixturedef.argname == "_django_db_helper":
        blocker = request.getfixturevalue("django_db_blocker")
        with blocker.unblock():
            if _commits(request.node):
                _worlds.drop()
            else:
                try:
                    _open(request.node, blocker)
                except Exception as e:   # raised by the fixture itself: pytest cannot unwind an error from here
                    _worlds.drop()
                    _worlds.error = e
    elif fixturedef.scope != "function" and "django_db_blocker" in fixturedef.argnames \
            and fixturedef.argname != "django_db_setup":
        # A class's or module's own rows, in a transaction it opens itself. The two close in turn: no
        # world may be open under it when it starts, nor over it when it ends.
        blocker = request.getfixturevalue("django_db_blocker")
        _close(blocker)
        result = yield
        fixturedef.addfinalizer(functools.partial(_close, blocker))
        return result
    return (yield)


def browser():
    """The `client` fixture (conftest.py): a test client, which a `@built_once` world may sign in."""
    from django.test import Client

    return Client()
