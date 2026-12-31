"""The weekly contract run's check (tests/contract/), on the routes one change touches, before it merges.

    uv run --extra dev python scripts/contract_check.py <base>              # what CI runs on a pull request
    uv run --extra dev python scripts/contract_check.py <base> --list       # only say which routes those are
    uv run --extra dev python scripts/contract_check.py --routes "POST /api/canopy-sessions/wake-up"
    # On Linux without PostgreSQL, any of them through: scripts/test_postgres.sh --run 0 <the command>

A route's published schema can admit what the route refuses, and no test of ours says so. The weekly run finds that by
sending each route what its schema admits; here the same suite does it for the changed routes, so that the pull request
that made the mismatch is the one that hears of it.

Which routes: the API document and the code of each view are read on both sides. A route is changed when what it takes
or answers differs (every schema it refers to included, words left out), or the code of its view does. NOT seen: a
rule changed in a function the view calls, with neither the view nor its schema touched. The weekly run has all routes.

The same routes get the same requests every time: a fixed seed, `EXAMPLES` requests, pinned tools. At most
`MOST_ROUTES` routes, those whose request changed first; the others are named and left to the weekly run.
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
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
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
    request: str
    answer: str
    code: str


def changed_files(base: str) -> list[str]:
    return subprocess.run(["git", "diff", "--name-only", "--no-renames", f"{base}...HEAD"], cwd=ROOT,
                          capture_output=True, text=True, check=True).stdout.splitlines()


def may_change_a_route(files: Iterable[str]) -> bool:
    """Whether to read the routes at all, which takes some 15 seconds."""
    return any(f == "uv.lock" or (re.match(r"(apps|config|packages|sdk/python/src)/.*\.py$", f)
                                  and not re.search(r"(^|/)(tests|migrations)/", f)) for f in files)


# ── What a route is ─────────────────────────────────────────────────────

def _without_words(node: object) -> object:
    """The schema without its texts. A field may be CALLED `description`: that one holds a schema, not a text."""
    if isinstance(node, dict):
        return {str(k): _without_words(v) for k, v in node.items()
                if not (k in _WORDS and not isinstance(v, dict))}
    return [_without_words(v) for v in node] if isinstance(node, list) else node


def _with_what_it_refers_to(node: object, components: dict) -> str:
    text, found = json.dumps(node, sort_keys=True, default=str), {}
    waiting = [text]
    while waiting:
        for name in re.findall(r'"#/components/schemas/([^"]+)"', waiting.pop()):
            if name not in found:
                found[name] = json.dumps(_without_words(components.get(name)), sort_keys=True, default=str)
                waiting.append(found[name])
    return hashlib.sha256(json.dumps([text, found], sort_keys=True).encode()).hexdigest()


def routes_of(doc: dict, code: dict[str, str]) -> dict[str, Route]:
    components = doc.get("components", {}).get("schemas", {})
    found = {}
    for path, methods in doc["paths"].items():
        for method in _METHODS:
            if op := methods.get(method):
                name = f"{method.upper()} {path}"
                found[name] = Route(
                    *(_with_what_it_refers_to(_without_words(part), components)
                      for part in ([op.get("parameters"), op.get("requestBody")], op.get("responses"))),
                    code.get(op.get("operationId", ""), ""))
    return found


def changed(before: dict[str, Route], after: dict[str, Route]) -> list[str]:
    """The routes that are new or differ: what a caller sends first, then the view's code, then the answer alone."""
    def rank(name: str) -> int:
        was, now = before.get(name), after[name]
        return 0 if was is None or was.request != now.request else 1 if was.code != now.code else 2
    return sorted((name for name in after if before.get(name) != after[name]), key=lambda name: (rank(name), name))


def reads_of(source: str) -> str:
    """A function's code, without its docstring, comments and place in the file."""
    tree = ast.parse(textwrap.dedent(source))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and ast.get_docstring(node) is not None:
            node.body = node.body[1:]
    return hashlib.sha256(ast.dump(tree).encode()).hexdigest()


def code_of(api) -> dict[str, str]:
    """operationId -> the code of its view."""
    return {op.operation_id or api.get_openapi_operation_id(op): reads_of(inspect.getsource(inspect.unwrap(op.view_func)))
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
