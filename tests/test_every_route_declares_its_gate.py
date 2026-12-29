"""Fitness test: every REST route declares the gate it enforces, at the route.

The declaration is ``@gate(...)`` (`apps/api/route_gates.py`) directly above
the view's ``def``; read that module's docstring for the rule and the
vocabulary. This file only holds the declarations to the code:

1. every operation in the OpenAPI schema carries a gate (a new route fails CI
   until someone writes down who may call it);
2. every label is in the closed vocabulary (a typo, or a new tier invented in
   passing, is a review question, not a string);
3. every write a plain member (a VIEWER) can make says why (``viewer_write=``),
   and nothing else does;
4. every write is a setting (audited) or names its kind, and no read is either;
5. every route whose request or response carries a secret-named field says
   whether a browser must pass a passkey step-up (``step_up=True``) or why not
   (``step_up="<reason>"``), and the declaration matches the view's code;
6. every gate is written out where it stands: labels and ``step_up=`` are literals,
   for a route and for a hand-written tool, so no change to another file moves one.
   ``scripts/access_review.py`` reads gates from the source and counts on it.

What it cannot check is that the labels are TRUE — that needs reading
the view, which is the reviewer's job when the decorator is added. It makes
sure the decorator is added.
"""
from __future__ import annotations

import ast
import inspect
import json
import sys
import textwrap
from pathlib import Path

import pytest

from apps.api import route_gates
from apps.api.api import api
from tests.fixtures.mcp_calls import tools_by_name as _mcp_tools
from tests.fixtures.route_views import route_views

pytestmark = pytest.mark.guard

MUTATING = {"post", "put", "patch", "delete"}


def _schema_operations() -> dict[str, str]:
    """operationId -> lowercase HTTP method, from the real schema."""
    schema = json.loads(json.dumps(api.get_openapi_schema(), default=str))
    ops: dict[str, str] = {}
    for item in schema["paths"].values():
        for method, op in item.items():
            ops[op["operationId"]] = method.lower()
    return ops


def declared_gates() -> dict[str, route_gates.Gate | None]:
    """operationId -> the gate its view declares (None when it declares none)."""
    return {op: route_gates.gate_of(view) for op, view in route_views().items()}


@pytest.fixture(scope="module")
def operations() -> dict[str, str]:
    return _schema_operations()


@pytest.fixture(scope="module")
def gates() -> dict[str, route_gates.Gate]:
    return declared_gates()


def test_every_route_declares_its_gate(operations, gates):
    assert set(gates) == set(operations)
    missing = sorted(op for op, g in gates.items() if g is None)
    assert not missing, (
        "These routes declare no gate. Read the view, then put @gate(...) "
        "(apps/api/route_gates.py) directly above its def, with the gate it actually "
        f"enforces (see the vocabulary there): {missing}"
    )


def test_gate_labels_are_in_the_vocabulary(gates):
    bad = {op: g.labels for op, g in gates.items()
           if g and (not g.labels or any(label not in route_gates.VOCABULARY for label in g.labels))}
    assert not bad, f"Empty or unknown gate labels: {bad}"


def test_viewer_level_writes_are_deliberate(operations, gates):
    viewer_writes = {
        op for op, method in operations.items()
        if method in MUTATING and gates[op] and "member" in gates[op].labels
    }
    unlisted = sorted(op for op in viewer_writes if not gates[op].viewer_write)
    assert not unlisted, (
        "These writes are open to any member, viewer included. If that is "
        "intended, give each @gate(..., viewer_write=\"<one-line reason>\"); if "
        f"not, gate the route and fix its labels: {unlisted}"
    )
    stray = sorted(op for op, g in gates.items() if g and g.viewer_write and op not in viewer_writes)
    assert not stray, f"viewer_write= on routes that are not member-gated writes (remove it): {stray}"


def test_every_write_says_whether_it_is_a_setting(operations, gates):
    """The settings audit (`apps/events/audit.py`) records exactly the routes
    declared ``setting=True``. A write that is neither a setting nor names its
    kind would change something with no decision on whether it is audited."""
    writes = {op for op, method in operations.items() if method in MUTATING}
    unclassified = sorted(op for op in writes if gates[op] and not gates[op].setting and not gates[op].kind)
    assert not unclassified, (
        "These write routes don't say whether they change a setting. Give each "
        "@gate(..., setting=True) (audited: every call writes a SettingChange) or "
        f"@gate(..., kind=\"<a WRITE_KINDS kind>\"). When unsure, it is a setting: {unclassified}"
    )
    reads = sorted(op for op, g in gates.items() if op not in writes and g and (g.setting or g.kind))
    assert not reads, f"setting= / kind= on routes that are not writes: {reads}"
    bad = {op: g.kind for op, g in gates.items() if g and g.kind and g.kind not in route_gates.WRITE_KINDS}
    assert not bad, f"kinds outside WRITE_KINDS: {bad}"


#: Field names that carry a secret in a request or a response. A route with one of
#: these says whether it steps up. Names only a NAME of a secret (`secret_name`,
#: `runtime_secrets`), a share link (`share_token`) or a page cursor are not here.
SECRET_FIELDS = frozenset({
    "token", "secret", "refresh_token", "api_key", "password", "owner_token",
    "access_token", "mcp_token", "github_token",
    "webhook_secret", "value_zk", "values",
})

#: Helpers a route module imports (`vault_gates`) or defines that ask for the step-up, and the keyword that turns it on
#: (None: always). `_vault(request, id, manage=True)` steps up; `_vault(request, id)` does not.
STEP_UP_HELPERS = {"zk_admin": None, "agent_vault": "manage", "_vault": "manage"}


def _secret_carrying(schema: dict) -> dict[str, list[str]]:
    """operationId -> the secret-named fields its request or response carries."""
    comps = schema.get("components", {}).get("schemas", {})

    def names(node, seen, depth=0) -> set[str]:
        if not isinstance(node, dict) or depth > 6:
            return set()
        if "$ref" in node:
            ref = node["$ref"].rsplit("/", 1)[-1]
            return set() if ref in seen else names(comps.get(ref, {}), seen | {ref}, depth + 1)
        out: set[str] = set()
        for key in ("anyOf", "oneOf", "allOf"):
            for sub in node.get(key, []):
                out |= names(sub, seen, depth + 1)
        for sub in (node.get("items"), node.get("additionalProperties")):
            out |= names(sub, seen, depth + 1)
        for name, sub in (node.get("properties") or {}).items():
            out |= {name} | names(sub, seen, depth + 1)
        return out

    found: dict[str, list[str]] = {}
    for item in schema["paths"].values():
        for op in item.values():
            bodies = list(op.get("requestBody", {}).get("content", {}).values())
            for response in op.get("responses", {}).values():
                bodies += list((response.get("content") or {}).values())
            fields = set().union(*(names(b.get("schema", {}), frozenset()) for b in bodies)) if bodies else set()
            if fields & SECRET_FIELDS:
                found[op["operationId"]] = sorted(fields & SECRET_FIELDS)
    return found


def _steps_up(view) -> bool:
    """Whether the view's own body asks for the step-up, directly or through a
    STEP_UP_HELPERS call that turns it on. Read from the source, so a call made
    only in a branch still counts — the declaration says the route CAN ask."""
    fn = inspect.unwrap(view)
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
        if name == "require_recent_step_up":
            return True
        if name in STEP_UP_HELPERS and getattr(sys.modules[fn.__module__], name, None) is not None:
            keyword = STEP_UP_HELPERS[name]
            if keyword is None or any(k.arg == keyword and getattr(k.value, "value", None) is True
                                      for k in node.keywords):
                return True
    return False


def test_every_route_carrying_a_secret_says_whether_it_steps_up(gates):
    """A browser action that reveals or changes a secret needs a passkey step-up
    (`apps/passkeys/stepup.py`). Each route calls it by hand, so a new one could
    forget — this makes its author decide, in the diff, at the route."""
    schema = json.loads(json.dumps(api.get_openapi_schema(), default=str))
    undecided = {op: fields for op, fields in _secret_carrying(schema).items() if gates[op].step_up is None}
    assert not undecided, (
        "These routes carry a secret but don't say whether a browser must step up. Give each "
        "@gate(..., step_up=True) and call apps.passkeys.stepup.require_recent_step_up(request) "
        "after its own 404/403 checks, or @gate(..., step_up=\"<why not>\"): " + repr(undecided))


def test_a_route_steps_up_exactly_when_it_says_so(gates):
    views = route_views()
    said_not_done = sorted(op for op, g in gates.items() if g.step_up is True and not _steps_up(views[op]))
    assert not said_not_done, (
        f"@gate(step_up=True) on routes whose view never calls require_recent_step_up: {said_not_done}")
    done_not_said = sorted(op for op, g in gates.items() if g.step_up is not True and _steps_up(views[op]))
    assert not done_not_said, (
        f"These views ask for a passkey step-up; give their @gate step_up=True: {done_not_said}")


def _gates_not_written_out(source: str) -> list[int]:
    """The lines of a file that use `gate` or `HAND_TOOL_GATES` of `route_gates` in any way but the two that can be
    read where they stand: `@gate("…", step_up=<a literal>)` above a `def`, and the one table of literals."""
    if "route_gates" not in source and "HAND_TOOL_GATES" not in source and "import gate" not in source:
        return []
    tree = ast.parse(source)
    asked, wrong, fine = {"HAND_TOOL_GATES"}, [], set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            here = (getattr(node, "module", "") or "").rpartition(".")[2] == "route_gates"
            for a in node.names:
                if a.name == "gate" and isinstance(node, ast.ImportFrom):
                    asked.add("gate")
                if a.asname and (a.name in {"gate", "HAND_TOOL_GATES"} or a.name.endswith("route_gates")) or (here and a.name == "*"):
                    wrong.append(node.lineno)  # by its own name only, so that it is seen
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.decorator_list:
                if isinstance(d, ast.Call) and all(isinstance(a, ast.Constant) for a in d.args) and all(
                        k.arg and (k.arg != "step_up" or isinstance(k.value, ast.Constant)) for k in d.keywords):
                    fine.add(d.func)
            inside = [n for part in node.body for n in ast.walk(part) if isinstance(n, ast.Name) and n.id == "gate"]
            if any(isinstance(n.ctx, ast.Store) for n in inside) or "gate" in {
                    a.arg for a in (*node.args.args, *node.args.kwonlyargs, *node.args.posonlyargs)}:
                fine.update(inside)  # a variable of its own
        elif isinstance(node, ast.AnnAssign) and node.value and ast.unparse(node.target) == "HAND_TOOL_GATES":
            try:
                ast.literal_eval(node.value)
                fine.add(node.target)
            except ValueError:
                pass
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)) and node not in fine and (
                getattr(node, "id", "") in asked or ast.unparse(node).endswith(("route_gates.gate", ".HAND_TOOL_GATES"))):
            wrong.append(node.lineno)
    return sorted(wrong)


def test_every_gate_is_written_out_where_it_stands():
    root = Path(__file__).resolve().parents[1]
    wrong = [f"{path.relative_to(root)}:{line}" for path in sorted((root / "apps").rglob("*.py"))
             for line in _gates_not_written_out(path.read_text(encoding="utf-8"))]
    assert not wrong, (
        "Write the gate's labels and step_up out as literals in `@gate(\"…\")` directly above the view (a tool's in "
        "HAND_TOOL_GATES): behind a name, a change to another file would move the gate without the review "
        f"scripts/access_review.py asks for: {wrong}")


@pytest.mark.parametrize("source,wrong", [
    *((f"@r.get('/')\n{d}\ndef v(request): ...\n", False) for d in (
        "@gate('own')", "@gate('member', 'own', kind=KIND, step_up=True)", "@gate('own', step_up='why ' 'not')",
        "@route_gates.gate('own')")),
    *((f"@r.get('/')\n{d}\ndef v(request): ...\n", True) for d in (
        "@gate(OWN)", "@gate(labels.OWN)", "@gate('member', OWN)", "@gate(*OWN)", "@gate('own', **HOW)", "@gate(f'{OWN}')",
        "@gate('own' if A else 'member')", "@gate('own', step_up=STEP)", "@gate('own', step_up=not STEP)",
        "@route_gates.gate(OWN)", "@(gate('own') if A else gate('member'))")),
    ("own = gate('own')\n", True),
    ("def own(view):\n    return gate('own')(view)\n", True),
    ("from apps.api.route_gates import gate as g\n", True),
    ("from apps.api import route_gates as g\n", True),
    ("from apps.api.route_gates import *\n", True),
    ("from apps.api.route_gates import gate\n", False),
    ("HAND_TOOL_GATES: dict = {'t': (('own',), 'read')}\n", False),
    ("HAND_TOOL_GATES: dict = {'t': ((OWN,), 'read')}\n", True),
    ("HAND_TOOL_GATES: dict = {**MORE}\n", True),
    ("HAND_TOOL_GATES['t'] = (('own',), 'read')\n", True),
    ("def gate(app): ...\nx = gate(app)\n", False),
    ("def f(run, gate):\n    return gate.name\ndef g(run):\n    gate = run.gate\n    return gate\n", False),
    ("def own(view, gate=gate):\n    return gate('own')(view)\n", True),
])
def test_a_gate_behind_a_name_is_refused(source, wrong):
    head = "" if "import" in source or "def gate" in source else "from apps.api import route_gates\nfrom apps.api.route_gates import gate\n"
    assert bool(_gates_not_written_out(head + source)) is wrong


@pytest.mark.django_db
def test_every_hand_written_mcp_tool_declares_its_gate():
    """A hand-written tool bypasses the route gates, the settings audit and the
    acting cap, so it must at least say who may call it — and a stale entry
    means a tool was turned into a route (good) without its row going.
    Dynamic page tools (`page_<action>`) are each open page's, per caller."""
    from apps.mcp import api_tools

    tools = {name for name, t in _mcp_tools().items()
             if not isinstance(t, api_tools.CanopyAPITool) and not name.startswith("page_")}
    declared = set(route_gates.HAND_TOOL_GATES)
    assert not sorted(tools - declared), (
        "Hand-written MCP tools with no entry in route_gates.HAND_TOOL_GATES: "
        f"{sorted(tools - declared)}. If it is a plain write, make it a REST route instead.")
    assert not sorted(declared - tools), \
        f"HAND_TOOL_GATES names tools that do not exist: {sorted(declared - tools)}"
    for name, (labels, kind) in route_gates.HAND_TOOL_GATES.items():
        assert labels and set(labels) <= route_gates.VOCABULARY, name
        assert kind == "read" or kind in route_gates.WRITE_KINDS, name


@pytest.mark.django_db
def test_plain_writes_are_routes_not_hand_written_tools():
    """Slack share and the noise sweep are routes, reaching MCP as generated
    tools under the same names — so they are gated, audited and acting-capped."""
    from apps.mcp import api_tools

    tools = _mcp_tools()
    for name in ("share_session_to_slack", "purge_session_noise", "audit_session_noise"):
        assert isinstance(tools[name], api_tools.CanopyAPITool), name
