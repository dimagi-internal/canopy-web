"""Shared test fixtures — currently just the tenancy baseline.

`Agent.workspace` is NOT NULL as of `agents/0013`, so creating an Agent now
requires a Workspace to home it in, and a Workspace requires a `created_by`
User. Every real deployment satisfies both by construction (you cannot reach
`POST /api/agents/` without being logged in, and the login is what makes the
default workspace exist), but an in-memory test DB starts with neither — which
is why `wsvc.ensure_default_workspace()` returns `None` in a bare test and why
a fixture that passed its result straight to `Agent.objects.create` used to
quietly produce the very unhomed agent the constraint exists to forbid.

Depend on `default_workspace` from any fixture that needs a tenant. Fixtures
that already call `wsvc.ensure_default_workspace()` only need to take it as a
parameter — with a user present, that call starts returning a real workspace.
Plain (non-fixture) helper functions call `apps.workspaces.testing.a_workspace()`
directly instead; both go through the same code.

Deliberately NOT autouse: tests that assert on the empty-database case (the
workspace-backfill migration tests, `ensure_default_workspace()` returning
None) must keep seeing an empty database.
"""
from __future__ import annotations

import asyncio
import gc
import socket
import sys
import time

import pytest

from tests._packages import missing

if _missing := missing():
    raise SystemExit(_missing)

from tests.fixtures.built_once import browser, built_once  # noqa: E402: it needs the packages
from tests.fixtures.process_state import forget_process_state  # noqa: E402

# No test reaches the real canopy, whatever address its environment names: an agent's turn carries
# production's, and a test that forgot to fake a call sent it there (seen as 401s in production's log).
_REAL_LOOKUP = socket.getaddrinfo


def _no_production(host, *args, **kwargs):
    name = host.decode() if isinstance(host, bytes) else str(host or "")
    if name == "dimagi.com" or name.endswith(".dimagi.com"):
        raise socket.gaierror(f"a test may not reach {name}: fake the call")
    return _REAL_LOOKUP(host, *args, **kwargs)


socket.getaddrinfo = _no_production

# Fixtures more than one suite shares live in tests/fixtures/<area>.py and are
# registered here, so no test module imports another one (a guard enforces it:
# tests/test_no_test_module_imports.py). Plain helpers and constants there are
# imported by name; fixtures resolve by name with no import. An autouse fixture
# never moves here — a suite that wants one asks for it by name
# (`pytest.mark.usefixtures`), so it cannot quietly apply to every test.
pytest_plugins = [
    "canopy_sdk.testing.built_once",
    "tests.fixtures.aws_proof",
    "tests.fixtures.connections",
    "tests.fixtures.people_brain",
    "tests.fixtures.self_host",
    "tests.fixtures.slack",
    "tests.fixtures.slack_channel_ingest",
    "tests.fixtures.turn_context_claims",
]


#: pytest-django's, as one a `@built_once` world may sign in.
client = built_once(browser)


@built_once
def default_workspace(db):
    """The default (`dimagi`) workspace, created the way the app creates it.

    Returned as the Workspace instance; `wsvc.ensure_default_workspace()` finds
    the same row, so a fixture can keep calling that and simply depend on this.
    """
    from apps.workspaces.testing import a_workspace

    return a_workspace()


@pytest.fixture(autouse=True)
def _settings_are_restored():
    """Fail the test that LEAKS a settings change, not the unlucky one after it.

    `@override_settings` on a test that also writes through pytest-django's
    `settings` fixture unwinds out of order: the decorator restores first, then
    the fixture restores the snapshot it took INSIDE the override — so the
    override outlives the test. That left REQUIRE_AUTH on for the rest of an
    xdist worker, and whichever anonymous API test ran next there failed with
    the login middleware's 401 (tests/test_public_site.py). Use one
    mechanism per test: the `settings` fixture.
    """
    from django.conf import settings

    before = settings.REQUIRE_AUTH
    yield
    assert settings.REQUIRE_AUTH == before, (
        f"this test left settings.REQUIRE_AUTH={settings.REQUIRE_AUTH!r} (was {before!r}) — "
        "don't mix @override_settings with writes through the `settings` fixture")


@pytest.fixture(scope="session")
def _for_the_whole_run():
    """A patch that holds for the run, not a test: a `@built_once` world is built between tests."""
    with pytest.MonkeyPatch.context() as patch:
        yield patch


@pytest.fixture(autouse=True, scope="session")
def _no_live_dns(_for_the_whole_run):
    """No test reaches a real DNS resolver. The interface's mail-domain warning
    (apps/contacts/domain_proof.py) asks `_dmarc.<domain>` on every interface
    read; here every lookup answers "unknown", which raises no warning. Tests of
    that warning patch `_lookup_dmarc` themselves, and a test of the lookup calls the
    stub's `.real`."""
    try:
        from apps.contacts import domain_proof
    except Exception:  # a suite with no Django (runner/*) has nothing to patch
        return
    unknown = lambda domain: "unknown"  # noqa: E731
    unknown.real = domain_proof._lookup_dmarc
    _for_the_whole_run.setattr(domain_proof, "_lookup_dmarc", unknown)
    try:
        from apps.mail import dns as mail_dns
    except Exception:
        return
    nothing = lambda name, rtype: []  # noqa: E731
    nothing.real = mail_dns._resolve
    _for_the_whole_run.setattr(mail_dns, "_resolve", nothing)

    def unasked(self, name, rtype):
        raise mail_dns.zones.Unreachable("a test asks no name server")
    unasked.real = mail_dns.zones.Zones.ask
    _for_the_whole_run.setattr(mail_dns.zones.Zones, "ask", unasked)


@pytest.fixture(autouse=True, scope="session")
def _requests_leave_the_tests_transaction_open(_for_the_whole_run):
    """A request served in-process on the test's own thread must not close the test's
    connection. Django's `close_old_connections` runs at every request's start and end, and
    inside a test's transaction it closes (autocommit is off). The test Client disconnects it
    around its own requests; MCP tools that call the REST API through `api_tools._django_app`
    (`async_to_sync` from the test, so on the test's thread) get no such care. On SQLite's
    in-memory database close() is ignored, so only PostgreSQL shows it: every later
    query in the test failed with "the connection is closed". A connection inside a
    transaction is left alone; a live server's own thread is never in one, so it still
    closes as in production."""
    try:
        from django.db.backends.base.base import BaseDatabaseWrapper
    except Exception:  # a suite with no Django (runner/*) has nothing to patch
        return
    original = BaseDatabaseWrapper.close_if_unusable_or_obsolete

    def close_unless_in_a_transaction(self):
        if not self.in_atomic_block:
            original(self)

    _for_the_whole_run.setattr(BaseDatabaseWrapper, "close_if_unusable_or_obsolete", close_unless_in_a_transaction)


#: Tables a transactional test's clean-up leaves alone: the schema's own rows, the same for every test.
_KEPT_ON_FLUSH = {"django_migrations", "django_content_type", "auth_permission", "django_site"}


def _empty_the_tables_with_rows(connection) -> None:
    """Django's flush for a test that commits, without its cost on PostgreSQL: that TRUNCATEs all
    ~400 tables and rebuilds every permission, over a second a test. A test writes to a few tables,
    so ask which hold a row and delete from those. The deletes skip foreign key triggers, since
    everything that could refer to a deleted row goes with it."""
    quote = connection.ops.quote_name
    tables = [t for t in connection.introspection.django_table_names(only_existing=True, include_views=False)
              if t not in _KEPT_ON_FLUSH]
    with connection.cursor() as cursor:
        cursor.execute(" UNION ALL ".join(
            f"SELECT {i} WHERE EXISTS (SELECT 1 FROM {quote(t)})" for i, t in enumerate(tables)))
        with_rows = [tables[i] for (i,) in cursor.fetchall()]
        if with_rows:
            cursor.execute("SET session_replication_role = replica")
            cursor.execute("; ".join(f"DELETE FROM {quote(t)}" for t in with_rows))
            cursor.execute("SET session_replication_role = DEFAULT")


@pytest.fixture(autouse=True, scope="session")
def _transactional_tests_clean_up_cheaply():
    try:
        from django.db import connections
        from django.test import TransactionTestCase
    except Exception:  # a suite with no Django (runner/*) has nothing to patch
        yield
        return
    original = TransactionTestCase._fixture_teardown

    def teardown(self):
        # TestCase has its own teardown (a rollback), so only a test that commits comes here.
        names = list(self._databases_names(include_mirrors=False))
        if self.available_apps is None and all(connections[n].vendor == "postgresql" for n in names):
            for name in names:
                _empty_the_tables_with_rows(connections[name])
        else:
            original(self)

    TransactionTestCase._fixture_teardown = teardown
    yield
    TransactionTestCase._fixture_teardown = original


@pytest.fixture(autouse=True, scope="session")
def _socket_tests_wait_for_a_slow_machine():
    """A websocket test waits this long for a frame that is due, whatever it asked for.

    The test client gives up after one second by default (most tests say two), and on a busy
    CI machine one consumer's queries can take longer, which would eject unrelated changes
    from the merge queue. The wait ends when the frame arrives or the consumer does, so
    a passing test is no slower. `receive_nothing` and `disconnect` keep their own short
    waits: those can run to their end in a passing test.
    """
    from asgiref.testing import ApplicationCommunicator as Client

    receive = Client.receive_output

    async def receive_output(self, timeout=1):
        for _ in range(3000):   # 30 seconds
            if self.future.done() or not self.output_queue.empty():
                break
            await asyncio.sleep(0.01)
        return await receive(self, timeout)

    Client.receive_output = receive_output
    yield
    Client.receive_output = receive


@pytest.fixture(autouse=True)
def _fresh_process_state():
    """Every test starts with an empty cache and no process-wide memo from the test before.

    The test cache is the process's LocMem cache: it outlives a test's rolled-back rows, and
    SQLite hands the next test the same ids, so a counter, a memo or a rate-limit window an
    earlier test left there answers for this one (`mcp:write:<pk>` budgets, release and
    manifest reads). Clearing it here makes isolation the default; a suite never clears the
    cache itself. Module-level memos with no cache behind them are dropped the same way: a new
    one that keys by row id or wall time belongs in `tests/fixtures/process_state.py`."""
    forget_process_state()
    yield


@pytest.fixture(autouse=True)
def _one_rate_window(monkeypatch):
    """Rate-limit windows start with the test, so the clock's minute turning over in the middle of
    one does not hand it a fresh budget."""
    try:
        from apps.common import rate_limit
    except Exception:  # a suite with no Django
        return
    monkeypatch.setattr(rate_limit, "STARTS_AT", time.time())


@pytest.fixture(autouse=True)
def _no_plan_of_a_slow_statement(monkeypatch):
    """A statement slow on a busy machine is not explained: that runs three more, in a test that
    may be counting them (`tests/test_slow_plans.py` turns it back on)."""
    try:
        from apps.common import slow_plans
    except Exception:  # a suite with no Django
        return
    monkeypatch.setattr(slow_plans, "PLAN_MS", 0)


def pytest_collection_finish(session):
    """What is loaded by now stays for the whole run: Python's cycle collector stops walking it, as
    in production (`config/asgi.py`). Walking it took up to a second at a time on a CI machine, in
    whichever test was running.

    How often it looks is left alone: garbage that lives longer can hold a half-read database cursor,
    whose closing then breaks the transaction of a later test."""
    gc.collect()
    gc.freeze()


#: False while a test marked `explicit_opt_in` runs.
_runner_owners_opt_in = True


@pytest.fixture(autouse=True, scope="session")
def _runner_owners_use_canopy_everywhere():
    """A runner's owner opts every repo into canopy (`ProjectOptIn.everything`),
    as migration 0104 did for every runner owner who existed — so a suite about
    routing or sessions is not also about the opt-in. The real default is
    nothing; a test of the opt-in itself marks `explicit_opt_in` to see it."""
    try:
        from django.db.models.signals import post_save

        from apps.harness.models import ProjectOptIn, Runner
    except Exception:  # a suite with no Django (runner/*)
        yield
        return

    def _opt_in(sender, instance, created, **kwargs):
        if _runner_owners_opt_in and created and instance.owner_id:
            ProjectOptIn.objects.get_or_create(user_id=instance.owner_id, defaults={"everything": True})

    post_save.connect(_opt_in, sender=Runner, dispatch_uid="test-runner-owner-opt-in")
    yield
    post_save.disconnect(sender=Runner, dispatch_uid="test-runner-owner-opt-in")


@pytest.fixture(autouse=True)
def _explicit_opt_in(request, monkeypatch):
    """Without the mark a cloud box can also fetch any repo it is given; whose repo each one is
    (`Runner.project_repo_refusal`) is part of the opt-in, and tested with it."""
    global _runner_owners_opt_in
    _runner_owners_opt_in = not request.node.get_closest_marker("explicit_opt_in")
    if _runner_owners_opt_in and (models := sys.modules.get("apps.harness.models")) is not None:
        monkeypatch.setattr(models.Runner, "project_repo_refusal", lambda self, project: None)
    yield
    _runner_owners_opt_in = True


@pytest.fixture(autouse=True)
def _migration_tests_leave_the_schema_whole(request):
    """A migration test walks the graph back (`MigrationExecutor.migrate(BEFORE)`),
    which also un-applies every later migration of OTHER apps that depends on the
    one it targets, and walks forward only to its AFTER. Left there, the next test
    on the same worker meets a database missing columns (`harness_turn has no
    column named canopy_session_id`). So after each one, migrate back to the leaves."""
    yield
    if not request.node.get_closest_marker("needs_migrations"):
        return
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    blocker = request.getfixturevalue("django_db_blocker")
    with blocker.unblock():
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.fixture(autouse=True, scope="session")
def _no_live_plugin_json(_for_the_whole_run):
    """No test reaches GitHub for a plugin.json name (apps/plugins/services.py):
    the agents API names each agent's plugin, so every agent list would. Here
    every repo reads as private (404 -> the repo name). The catalog tests patch
    `_raw_get` themselves."""
    try:
        from apps.plugins import services as plugin_services
    except Exception:
        return

    class _NotFound:
        status_code = 404

    _for_the_whole_run.setattr(plugin_services, "_raw_get", lambda url: _NotFound())


@pytest.fixture(autouse=True, scope="session")
def _no_live_canopy_release(_for_the_whole_run):
    """No test reaches GitHub for the canopy release (apps/harness/canopy_release.py):
    every runner read and heartbeat reply asks for it. Here it is unknown (404); the
    cached answer is gone with the cache (`_fresh_process_state`). The release tests
    patch `_raw_get` themselves."""
    try:
        from apps.harness import canopy_release
    except Exception:
        return

    class _NotFound:
        status_code = 404

    _for_the_whole_run.setattr(canopy_release, "_raw_get", lambda url: _NotFound())


@pytest.fixture(autouse=True, scope="session")
def _no_live_public_github(_for_the_whole_run):
    """No test reaches GitHub for a pull request (apps/common/github_public.py). Here nothing is public (404);
    the tests that read one patch `_raw_get` themselves."""
    from apps.common import github_public

    class _NotFound:
        status_code = 404

    _for_the_whole_run.setattr(github_public, "_raw_get", lambda path, params: _NotFound())


@pytest.fixture(autouse=True, scope="session")
def _no_live_scheduled_runs(_for_the_whole_run):
    """No test reaches GitHub for how the scheduled workflows went
    (apps/harness/alerts/nightly_red.py), which the alert clock asks. Here none has run."""
    try:
        from apps.harness.alerts import nightly_red
    except Exception:
        return

    class _NoRuns:
        def raise_for_status(self):
            return None

        def json(self):
            return {"workflow_runs": []}

    _for_the_whole_run.setattr(nightly_red, "_raw_get", lambda workflow: _NoRuns())
    _for_the_whole_run.setattr(nightly_red, "_raw_recent", lambda repo: _NoRuns())


@pytest.fixture(autouse=True, scope="session")
def _site_calls_do_not_wait_for_a_passkey(_for_the_whole_run):
    """A `site_tools` / `site_call` whose page permission waits for the person's passkey
    holds its request open while they are asked (`host_gateway.resolve_waiting`). No test
    holds one open in real time: here one call waits not at all and says it asked. The
    wait's own tests pass `call_wait=` themselves."""
    try:
        from apps.host_grants import host_gateway
    except Exception:
        return
    _for_the_whole_run.setattr(host_gateway, "CALL_WAIT_SECONDS", 0)


@pytest.fixture()
def agent_memory_on():
    """Every Person created while this is active starts with BOTH agent-memory
    features available and ON by default (`Person.hcp_*_available` / `_default`;
    the real default is off).
    For suites that pin what the people brain / HCP do for a person who has
    turned them on."""
    from django.db.models.signals import pre_save

    from apps.contacts.models import Person

    def _on(sender, instance, **kwargs):
        if instance._state.adding:
            instance.hcp_record_available = instance.hcp_record_default = True
            instance.hcp_use_available = instance.hcp_use_default = True

    pre_save.connect(_on, sender=Person, dispatch_uid="test-agent-memory-on")
    yield
    pre_save.disconnect(sender=Person, dispatch_uid="test-agent-memory-on")


@pytest.fixture()
def grants_on_turn():
    """As if every person had already granted ("always") each agent they start a
    turn with, for whatever they have made available at that moment — through the
    real act (`hcp.issue_agent_grant`), so the grant rows and `grant.issued` events
    are the real ones. For suites that pin what a GRANTED agent does; how a grant
    comes to exist is pinned in tests/test_hcp_agent_grants.py."""
    from django.db.models.signals import post_save

    from apps.contacts import hcp, people
    from apps.harness.models import Turn

    def _grant(sender, instance, created, **kwargs):
        if not created:
            return
        agent = (instance.agent if instance.agent_id else
                 instance.chat_session.agent if instance.chat_session_id else None)
        person = people.initiator_person(instance) if agent is not None else None
        if person is None:
            return
        features = [f for f in hcp.FEATURES if getattr(person, f"hcp_{f}_available")]
        have = hcp.granted(person, agent)
        if any(not have[f] for f in features):
            actor = (hcp.user_actor(person.user) if person.user_id
                     else hcp.Actor(f"person:{person.pk}", "user"))
            hcp._record_grant(person, agent=agent, features=features,
                              sources=hcp.agent_sources(agent),
                              gtype="persistent", actor=actor, surface="chat")

    post_save.connect(_grant, sender=Turn, dispatch_uid="test-grants-on-turn")
    yield
    post_save.disconnect(sender=Turn, dispatch_uid="test-grants-on-turn")


@pytest.fixture()
def agents_granted(agent_memory_on, grants_on_turn):
    """Agent memory on for every person, and every agent they talk to granted."""
    yield


_SHARD_WEIGHTS = "tests/fixtures/shard_weights.json"
#: Top-level directories with no backend tests (addopts ignores the last four).
_NOT_THE_SUITE = {"frontend", "packages", "deploy", "runner", "sdk"}


def _is_test_file(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_tests.py") or name == "tests.py")


def _shard_of(weights: dict[str, float], shards: int) -> dict[str, int]:
    """Each test file's shard, balanced by its measured seconds: heaviest first onto the
    lightest shard. Deterministic from the file list alone, so every shard (and every xdist
    worker inside one) computes the same split, and their union is the whole suite."""
    load = [0.0] * shards
    out: dict[str, int] = {}
    for path, w in sorted(weights.items(), key=lambda kv: (-kv[1], kv[0])):
        i = load.index(min(load))
        out[path] = i
        load[i] += w
    return out


def _shard_plan(root) -> dict[str, float]:
    """Every test file under `root` with its weight (`_SHARD_WEIGHTS`; refreshed by
    scripts/refresh_test_shard_weights.py). A file with no measurement weighs the median."""
    import json
    import os
    import statistics

    measured = json.loads((root / _SHARD_WEIGHTS).read_text())
    default = statistics.median(measured.values())
    files: dict[str, float] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        top = dirpath == str(root)
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and not (top and d in _NOT_THE_SUITE)
                       and d not in ("node_modules", "__pycache__")]
        for name in filenames:
            if _is_test_file(name):
                rel = os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/")
                files[rel] = measured.get(rel, default)
    if os.environ.get("PYTEST_ONLY_OUTSIDE_READERS"):
        from tests._outside import reads_outside

        files = {rel: weight for rel, weight in files.items() if reads_outside(rel)}
    return files


def pytest_collection_modifyitems(config, items):
    """A `needs_migrations` test without migrations (the default, `--nomigrations` in
    addopts) is skipped, saying how to run it, rather than failing on a schema built
    from the models."""
    if not config.getoption("nomigrations", default=False):
        return
    skip = pytest.mark.skip(reason="walks the migration graph: run with --migrations")
    for item in items:
        if item.get_closest_marker("needs_migrations"):
            item.add_marker(skip)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_terminal_summary(terminalreporter):
    """The last word on a failed `advisory` check: whether it holds a pull request up. Read off the test alone, it
    looks like any failure, and most of what these find is on lines the change never touched."""
    result = yield
    if failed := {r.nodeid.split("::")[0] for r in terminalreporter.stats.get("failed", []) if "advisory" in r.keywords}:
        from scripts.ci_scope import DOC_CHECKS

        terminalreporter.section("advisory checks", sep="-")
        if only_warn := sorted(failed - set(DOC_CHECKS)):
            terminalreporter.write_line(f"{', '.join(only_warn)}: this only warns. It never blocks a merge.")
        if new_only := sorted(failed & set(DOC_CHECKS)):
            terminalreporter.write_line(f"{', '.join(new_only)}: blocks a pull request only for what it adds or makes worse.")
        terminalreporter.write_line("What is wrong in lines you did not change was there before, and can be left alone.")
    return result


def pytest_configure(config):
    import os

    if os.environ.get("PYTEST_CHECK_OUTSIDE_READERS"):
        from tests._outside import Watch

        config.pluginmanager.register(Watch(), "outside-readers")
    # A fresh clone has no git hooks: the first test run in one brings the repository's own.
    try:
        from scripts import pre_push
    except ImportError:  # a suite with a `scripts` of its own (runner/*)
        return
    if not hasattr(config, "workerinput") and pre_push.install():
        print("canopy-web: put scripts/pre_push.py before each `git push` of this clone (its .git/hooks/pre-push)")


def pytest_ignore_collect(collection_path, config):
    """`PYTEST_SHARD=i/N` (CI's `Backend pytest` matrix) collects only shard i of N.

    The split is by file and decided BEFORE collection, so a shard imports only its own
    test modules. Unset (local runs), nothing changes. A file the plan does not know (one
    outside its walk) is placed by a hash of its path, so no file can fall between shards.

    With `PYTEST_ONLY_OUTSIDE_READERS` too, only the files tests/_outside.py names: what a change
    outside the backend can break."""
    import os
    import zlib

    spec = os.environ.get("PYTEST_SHARD")
    if not spec or not _is_test_file(collection_path.name):
        return None
    index, total = (int(x) for x in spec.split("/"))
    plan = getattr(config, "_canopy_shards", None)
    if plan is None:
        plan = config._canopy_shards = _shard_of(_shard_plan(config.rootpath), total)
    try:
        rel = collection_path.relative_to(config.rootpath).as_posix()
    except ValueError:
        return None
    if rel not in plan and os.environ.get("PYTEST_ONLY_OUTSIDE_READERS"):
        return True
    shard = plan.get(rel, zlib.crc32(rel.encode()) % total)
    return True if shard != index - 1 else None
