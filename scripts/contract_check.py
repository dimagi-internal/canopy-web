"""The weekly contract run's check (tests/contract/), on the routes one change touches, before it merges.

    uv run --extra dev python scripts/contract_check.py <base>              # what CI runs on a pull request
    uv run --extra dev python scripts/contract_check.py <base> --list       # only say which routes those are
    uv run --extra dev python scripts/contract_check.py --routes "POST /api/canopy-sessions/wake-up"
    # On Linux without PostgreSQL, any of them through: scripts/test_postgres.sh --run 0 <the command>

A route's published schema can admit what the route refuses, and no test of ours says so. The weekly run finds that by
sending each route what its schema admits; here the same suite does it for the changed routes, so that the pull request
that made the mismatch is the one that hears of it.

Which routes: the API document, the code of each view and of the validators of what it takes are read on both sides. A
route is changed when any of these differ (every schema it refers to included, words left out). NOT seen: a rule
changed in a function the view or a validator calls, in a service file say, with none of these touched. The weekly
run has all routes.

The same routes get the same requests every time: a fixed seed, `EXAMPLES` requests, pinned tools. At most
`MOST_ROUTES` routes, those whose own code or request changed first; the others are named and left to the weekly run.
"""
from __future__ import annotations

import argparse
import ast
import base64
import contextlib
import hashlib
import inspect
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import typing
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.ci_scope import may_change_a_route  # noqa: E402 — the path above finds it

MOST_ROUTES = 30
EXAMPLES = 25
SEED = 1
#: Not the project's dependencies (.github/workflows/contract-nightly.yml says why). Held to one day's releases: a new
#: one must not fail a pull request that has nothing to do with it. The weekly run takes the newest.
TOOLS = ("--with", "schemathesis==4.36.5", "--with", "hypothesis==6.179.0", "--with", "pytest>=9,<10",
         "--exclude-newer", "2026-12-30")
_WORDS = ("description", "summary", "title", "tags", "operationId", "example", "examples")
_METHODS = ("get", "post", "put", "patch", "delete")
_SETUP = """
import sys
from django.contrib.auth import get_user_model
from apps.tokens.models import PersonalToken
from apps.workspaces.services import ensure_default_workspace
email = "ace@dimagi-ai.com"
user = get_user_model().objects.create_user(username=email, email=email)
raw, _ = PersonalToken.create_for_user(user=user, label="contract-check", ttl_days=1)
print("READY", raw, ensure_default_workspace().slug)
"""


class Route(NamedTuple):
    """Each part in pieces, a hash by name: "" is the route's own, any other a schema or class it may share."""
    request: dict[str, str]
    answer: dict[str, str]
    code: dict[str, str]


def changed_files(base: str) -> list[str]:
    return subprocess.run(["git", "diff", "--name-only", "--no-renames", f"{base}...HEAD"], cwd=ROOT,
                          capture_output=True, text=True, check=True).stdout.splitlines()


# ── What a route is ─────────────────────────────────────────────────────

def _without_words(node: object) -> object:
    """The schema without its texts. A field may be CALLED `description`: that one holds a schema, not a text."""
    if isinstance(node, dict):
        return {str(k): _without_words(v) for k, v in node.items()
                if not (k in _WORDS and not isinstance(v, dict))}
    return [_without_words(v) for v in node] if isinstance(node, list) else node


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _with_what_it_refers_to(node: object, components: dict) -> dict[str, str]:
    text = json.dumps(node, sort_keys=True, default=str)
    found, waiting = {"": _hash(text)}, [text]
    while waiting:
        for name in re.findall(r'"#/components/schemas/([^"]+)"', waiting.pop()):
            if name not in found:
                text = json.dumps(_without_words(components.get(name)), sort_keys=True, default=str)
                found[name] = _hash(text)
                waiting.append(text)
    return found


def routes_of(doc: dict, code: dict[str, dict[str, str]]) -> dict[str, Route]:
    components = doc.get("components", {}).get("schemas", {})
    found = {}
    for path, methods in doc["paths"].items():
        for method in _METHODS:
            if op := methods.get(method):
                found[f"{method.upper()} {path}"] = Route(
                    *(_with_what_it_refers_to(_without_words(part), components)
                      for part in ([op.get("parameters"), op.get("requestBody")], op.get("responses"))),
                    code.get(op.get("operationId", ""), {}))
    return found


def changed(before: dict[str, Route], after: dict[str, Route]) -> list[str]:
    """The routes that are new or differ. First those whose own request, validator or view did; then, the fewer routes
    a changed piece is shared by the sooner; last, those that only answer otherwise."""
    pieces: dict[str, set[tuple[str, ...]]] = {}
    for name, now in after.items():
        if (was := before.get(name)) != now:
            # A route's own piece carries its name, so nothing else shares it.
            pieces[name] = {(part, piece or f" {name}") for part in ("request", "code") for piece in
                            {k for k, _ in (getattr(was, part).items() if was else set()) ^ getattr(now, part).items()}}
            if was is None:
                pieces[name].add(("new", name))
    shared = Counter(piece for of_one in pieces.values() for piece in of_one)
    return sorted(pieces, key=lambda name: (min((shared[p] for p in pieces[name]), default=len(after) + 1), name))


def reads_of(source: str) -> str:
    """A function's code, without its docstring, comments and place in the file."""
    try:
        tree = ast.parse(textwrap.dedent(source))
    except SyntaxError:  # a lambda's source is the lines it stands on, which may be part of a statement
        return _hash(" ".join(source.split()))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and ast.get_docstring(node) is not None:
            node.body = node.body[1:]
    return _hash(ast.dump(tree))


def _ours(thing: object) -> bool:
    file = getattr(sys.modules.get(getattr(thing, "__module__", None) or ""), "__file__", None) or ""
    return bool(file) and "/site-packages/" not in file and not file.startswith(sys.base_prefix)


def _source(function: object) -> str:
    return reads_of(inspect.getsource(inspect.unwrap(getattr(function, "__func__", function))))


def _validators(root: type) -> dict[str, str]:
    """The code that judges a request, by the class or function it is: that of the classes `root` takes, at any depth
    and with what they inherit, and of the functions their annotations name. Not what these call in turn."""
    found: dict[str, str] = {}
    seen, waiting = set(), [root]
    while waiting:
        thing = waiting.pop()
        if id(thing) in seen:
            continue
        seen.add(id(thing))
        waiting += typing.get_args(thing)
        waiting += getattr(thing, "__metadata__", ())  # Annotated's
        if isinstance(thing, typing.TypeAliasType):
            waiting.append(thing.__value__)
        if inspect.isfunction(func := getattr(thing, "func", None)) and _ours(func):  # AfterValidator and its like
            found[f"{func.__module__}.{func.__qualname__}"] = _source(func)
        if not isinstance(thing, type):
            continue
        for field in getattr(thing, "model_fields", {}).values():
            waiting += [field.annotation, *field.metadata]
        judges = [d.func for kind in ("validators", "field_validators", "root_validators", "model_validators")
                  for d in getattr(getattr(thing, "__pydantic_decorators__", None), kind, {}).values()]
        for cls in filter(_ours, thing.__mro__):
            own = [getattr(f, "__func__", f) for f in list(vars(cls).values())]
            functions = [f for f in own if inspect.isfunction(f) and f.__module__ == cls.__module__]
            if cls is thing:
                functions += [f for f in (getattr(j, "__func__", j) for j in judges) if _ours(f)]
            if functions:
                found[f"{cls.__module__}.{cls.__qualname__}"] = _hash(" ".join(sorted({_source(f) for f in functions})))
    return found


def code_of(api) -> dict[str, dict[str, str]]:
    """operationId -> the code of its view ("") and of the validators of what it takes."""
    known: dict[type, dict[str, str]] = {}

    def of(model: type) -> dict[str, str]:
        if model not in known:
            known[model] = _validators(model)
        return known[model]

    return {op.operation_id or api.get_openapi_operation_id(op):
            {"": _source(op.view_func), **{k: v for model in op.models for k, v in of(model).items()}}
            for router in api._get_bound_routers() for view in router.path_operations.values() for op in view.operations}


# ── The two sides ───────────────────────────────────────────────────────

def _describe(tree: Path) -> dict[str, Route]:
    """In a process of its own: the routes of the checkout `tree`, with this checkout's installed packages."""
    here = str(ROOT)
    sys.path[:] = [str(tree), *(str(tree) + p[len(here):] if p.startswith(f"{here}/") and "/.venv/" not in p else p
                                for p in sys.path[1:])]
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.test"
    import django

    django.setup()
    from apps.api.api import api

    return routes_of(api.get_openapi_schema(), code_of(api))


def _read(tree: Path) -> dict[str, Route]:
    with tempfile.NamedTemporaryFile("r", suffix=".json") as out:
        subprocess.run([sys.executable, str(ROOT / "scripts/contract_check.py"), "--describe", str(tree), out.name],
                       cwd=tree, check=True, stdout=subprocess.DEVNULL)
        return {name: Route(*route) for name, route in json.load(out).items()}


def both_sides(base: str) -> tuple[dict[str, Route], dict[str, Route]]:
    with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor() as pool:
        tree = Path(tmp, "base")
        subprocess.run(["git", "worktree", "add", "--quiet", "--detach", str(tree), base], cwd=ROOT, check=True)
        try:
            before, after = pool.map(_read, (tree, ROOT))
            return before, after
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(tree)], cwd=ROOT, check=False)


# ── The check ───────────────────────────────────────────────────────────

def _push_keys() -> dict[str, str]:
    """A throwaway pair, as the weekly run makes: without one the push routes answer 503."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    def text(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    key = ec.generate_private_key(ec.SECP256R1())
    point = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return {"VAPID_PRIVATE_KEY": text(key.private_numbers().private_value.to_bytes(32, "big")),
            "VAPID_PUBLIC_KEY": text(point)}


def server_env(home: str) -> dict[str, str]:
    """The weekly run's settings, on the migrated test database (`test_` before the name, as Django calls it), and
    nothing else of this machine: a login found here would be used on what the check makes up."""
    at = urlsplit(os.environ["DATABASE_URL"])
    name = f"test_{at.path.strip('/')}"
    if folder := os.environ.get("PG_TEST_SOCKET"):
        database = f"{at.scheme}://{at.netloc.rpartition('@')[0]}@/{folder}/{name}"
    else:
        database = f"{at.scheme}://{at.netloc}/{name}"
    return {"PATH": os.environ["PATH"], "HOME": home, "LANG": "C.UTF-8", "AWS_EC2_METADATA_DISABLED": "true",
            "DATABASE_URL": database, "DJANGO_SETTINGS_MODULE": "config.settings.production",
            "SECRET_KEY": secrets.token_urlsafe(32), "ALLOWED_HOSTS": "localhost,127.0.0.1",
            "AUTH_ALLOWED_EMAIL_DOMAIN": "dimagi-ai.com", "REQUIRE_AUTH": "True", **_push_keys()}


@contextlib.contextmanager
def _server(env: dict[str, str], log: Path) -> Iterator[str]:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{free.getsockname()[1]}"
    with log.open("w") as out:
        server = subprocess.Popen([sys.executable, "manage.py", "runserver", "--noreload", address], cwd=ROOT, env=env,
                                  stdout=out, stderr=subprocess.STDOUT)
    try:
        url = f"http://{address}/api/openapi.json"
        for _ in range(180):
            with contextlib.suppress(OSError):
                urllib.request.urlopen(url, timeout=30).close()
                break
            if server.poll() is not None:
                break
            time.sleep(0.5)
        else:
            server.kill()
        if server.poll() is not None:
            sys.exit(f"The server did not start:\n{log.read_text()[-4000:]}")
        yield url
    finally:
        server.terminate()
        server.wait()


def verdict(code: int, report: Path, routes: int) -> int:
    """The suite skips where it reaches no server and passes a filter that matches nothing: neither is a check."""
    suites = list(ET.parse(report).iter("testsuite")) if report.exists() else []
    ran = sum(int(s.get("tests", 0)) - int(s.get("skipped", 0)) for s in suites)
    if ran != routes:
        print(f"::error::{ran} of {routes} changed routes were checked: the contract suite did not run as it should.")
        return 1
    return 1 if code else 0


def check(routes: list[str]) -> int:
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        env = server_env(tmp)
        made = subprocess.run([sys.executable, "manage.py", "shell", "-c", _SETUP], cwd=ROOT, env=env,
                              stdout=subprocess.PIPE, text=True, check=True).stdout
        _ready, token, workspace = made.splitlines()[-1].split()
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::add-mask::{token}")
        ini, report = Path(tmp, "pytest.ini"), Path(tmp, "report.xml")
        ini.write_text("[pytest]\npython_files = test_*.py\n")  # none of the project's pytest settings
        with _server(env, Path(tmp, "server.log")) as url:
            code = subprocess.run(
                ["uv", "run", "--quiet", "--no-project", "--python", "3.13", *TOOLS, "pytest", "-c", str(ini),
                 "--confcutdir=tests/contract", "tests/contract/", "-q", "--durations=5", "-p", "no:cacheprovider",
                 f"--hypothesis-seed={SEED}", f"--junitxml={report}"],
                cwd=ROOT, env={**{k: v for k, v in os.environ.items() if k not in ("DJANGO_SETTINGS_MODULE", "PYTHONPATH")},
                               "SCHEMATHESIS_SCHEMA_URL": url, "SCHEMATHESIS_AUTH_BEARER": token,
                               "SCHEMATHESIS_CI_WORKSPACE": workspace, "SCHEMATHESIS_MAX_EXAMPLES": str(EXAMPLES),
                               "SCHEMATHESIS_ONLY": json.dumps(routes)}).returncode
        answer = verdict(code, report, len(routes))
    print(f"{len(routes)} routes, {time.monotonic() - started:.0f}s.")
    if answer:
        print("::error::A changed route answers otherwise than its published schema says. Say the rule in the schema, or "
              "declare the refusal's status on the route; an exception goes in tests/contract/test_schemathesis.py with "
              f"its reason. Again: scripts/test_postgres.sh --run 0 uv run --extra dev python scripts/contract_check.py "
              f"--routes {' '.join(json.dumps(r) for r in routes)}")
    return answer


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("base", nargs="?", help="the commit the change sits on")
    parser.add_argument("--list", action="store_true", help="only name the changed routes")
    parser.add_argument("--routes", nargs="+", metavar="'METHOD /path'", help="these routes, whatever changed")
    parser.add_argument("--describe", nargs=2, metavar=("TREE", "OUT"), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.describe:
        Path(args.describe[1]).write_text(json.dumps(_describe(Path(args.describe[0]))), encoding="utf-8")
        return 0
    if args.routes:
        return check(args.routes)
    if not args.base:
        parser.error("name the base commit, or --routes")
    if not may_change_a_route(changed_files(args.base)):
        print("Nothing here can change a route.")
        return 0
    try:
        routes = changed(*both_sides(args.base))
    except subprocess.CalledProcessError as exc:
        # Main's code under this branch's packages may not start, and a branch that does not start fails elsewhere.
        print(f"::warning::The changed routes could not be told, so none is checked here ({exc}).")
        return 0
    now, later = routes[:MOST_ROUTES], routes[MOST_ROUTES:]
    print(f"{len(routes)} routes changed." if routes else "No route changed.", *now, sep="\n  ")
    if later:
        print(f"::notice::{len(routes)} routes changed; the first {MOST_ROUTES} are checked here. "
              f"The weekly contract run has the rest: {', '.join(later)}")
    return 0 if args.list or not now else check(now)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
