"""A pull request that adds or alters an access rule carries a review made before it merges
(scripts/access_review.py). The case behind it: a rule for who may change a shared project went live, and
only then did fresh agents find that every knowledge-base write skipped it."""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import access_review as ar
from scripts.ci_local import workflow
from tests._speed import limit

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = "deploy/aws/canopy-web.cfn.yaml"
RULE = "apps/things/access.py"
OPEN = "def may_read(user, thing):\n    return thing.owner == user\n"
WIDER = "def may_read(user, thing):\n    return thing.owner == user or user.is_staff\n"


def _changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return list(ar.changed([*before, *after], lambda p: before.get(p, ""), lambda p: after.get(p, "")))


# ── what is an access rule ──────────────────────────────────────────────────────


@pytest.mark.parametrize("path,before,after,found", [
    (RULE, "", OPEN, ["may_read"]),                                         # a new rule in a new file
    (RULE, OPEN, WIDER, ["may_read"]),
    (RULE, OPEN, "", ["may_read"]),                                         # a rule taken away
    ("apps/things/services.py", "", OPEN, ["may_read"]),                    # by its name, in a file nobody listed
    ("apps/things/services.py", "", "class A:\n    def _may_close(self):\n        return 1\n", ["A._may_close"]),
    (RULE, "LEVELS = {'a'}\n", "LEVELS = {'a', 'b'}\n", ["LEVELS"]),
    ("apps/things/api.py", "@r.get('/')\n@gate('own')\ndef v(request): ...\n",
     "@r.get('/')\n@gate('member')\ndef v(request): ...\n", ["@gate of v"]),
    ("apps/things/api.py", "@gate('own', setting=True, step_up=True)\ndef v(request): ...\n",
     "@gate('own', setting=True, step_up='none')\ndef v(request): ...\n", ["@gate of v"]),
    ("apps/things/api.py", "", "def f():\n    if A:\n        def may_read(): ...\n", ["f.may_read"]),  # nested
    ("apps/things/api.py", "may_read = strict\n", "may_read = loose\n", ["may_read"]),
    ("apps/things/runners.py", "", "def can_run(user): ...\n", ["can_run"]),
    (RULE, "from a import strict as ok\n", "from a import loose as ok\n", ["import ok"]),
    (RULE, "from a.strict import ok\n", "from a.loose import ok\n", ["import ok"]),
    (RULE, "@cached\nclass A(B, strict=True): ...\n", "@cached\nclass A(B, strict=False): ...\n", ["class A"]),
    (RULE, "class A:\n    @property\n    def x(self): return 1\n    @x.setter\n    def x(self, v): return 1\n",
     "class A:\n    @property\n    def x(self): return 2\n    @x.setter\n    def x(self, v): return 1\n", ["A.x"]),
    ("apps/things/access/__init__.py", OPEN, WIDER, ["may_read"]),
    ("apps/api/route_gates.py", "HAND_TOOL_GATES = {'t': ('member',)}\n",
     "HAND_TOOL_GATES = {'t': ('anonymous',), 'new': ('own',)}\n", ["@gate of tool t"]),
    # By the other names this code gives the question:
    *(("apps/things/services.py", "", f"def {name}(user): ...\n", [name]) for name in (
        "visible", "_visible", "visible_to", "_history_visible", "_visible_slugs", "_runner_visibility_q", "readable",
        "_readable_or_404", "readable_q", "_editable", "_require_superuser", "_require_canopy_admin", "_require_manage",
        "require_workspace_editor", "_manager", "_allowed", "allowed_domains", "is_allowed", "allows_tool",
        "_is_member", "is_tree_admin", "_capability_admin", "creator_administers", "holds_role", "_check_creator_may",
        "agent_may_use", "_own_view_or_404", "_get_owned_or_403", "_authority", "_owner_or_superuser",
        "refuse_auto_unless_admin", "tool_allowed", "_authenticate_caller_token", "_editor_slugs", "has_access", "_require_owner",
        "is_authorized", "has_permission")),
    *(("apps/things/services.py", "", f"def {name}(user): ...\n", []) for name in (
        "refusal", "_refuse_too_long", "grants_url", "unanswered_q", "_run_or_404", "require_key", "_owner_name",
        "invisible", "disallowed_words", "_reply_may_be_landing", "machine_scan")),
    # A new route or tool with nothing narrower than being there:
    *(("apps/things/api.py", "", f"@r.get('/')\n@gate({labels}, kind='x')\ndef v(request): ...\n", ["@gate of v"])
      for labels in ("'member'", "'anonymous'", "'authenticated'", "'token-link'", "'signed-link'",
                     "'member', 'app-guest'", "'anonymous', 'own'")),
    *(("apps/things/api.py", "", f"@r.get('/')\n@gate({labels})\ndef v(request): ...\n", [])
      for labels in ("'agent.work'", "'self'", "'member', 'session-acl'")),
    ("apps/api/route_gates.py", "HAND_TOOL_GATES = {}\n",
     "HAND_TOOL_GATES = {'a': (('member',), 'read'), 'b': (('caller-token',), 'read')}\n", ["@gate of tool a"]),
    # A gate that is not a literal, and what its names are bound to:
    *(("apps/things/api.py", before, f"{before}@r.get('/')\n{gate}def v(request): ...\n", ["@gate of v"])
      for before, gate in (("own = gate('own')\n", "@own\n"), ("OWN = 'own'\n", "@gate(OWN)\n"), ("", "@gate(*OWN)\n"),
                           ("", "@gate('own', **HOW)\n"), ("", ""))),
    ("apps/things/api.py", "OWN = 'own'\n@r.get('/')\n@gate(OWN)\ndef v(request): ...\n",
     "OWN = 'member'\n@r.get('/')\n@gate(OWN)\ndef v(request): ...\n", ["@gate of v"]),
    ("apps/things/api.py", "from a import own as g\n@r.get('/')\n@g\ndef v(request): ...\n",
     "from a import any as g\n@r.get('/')\n@g\ndef v(request): ...\n", ["@gate of v"]),
    # The rest of who gets to a view: its route's `auth=`, its router's, its other guards:
    ("apps/things/api.py", "@r.get('/')\n@gate('own')\ndef v(request): ...\n",
     "@r.get('/', auth=None)\n@gate('own')\ndef v(request): ...\n", ["@gate of v"]),
    ("apps/things/api.py", "", "@r.get('/', auth=None)\n@gate('host')\ndef v(request): ...\n", ["@gate of v"]),
    ("apps/things/api.py", "r = Router(auth=session)\n", "r = Router(auth=None)\n", ["@gate of router r"]),
    ("apps/things/api.py", "r = Router(auth=session)\n", "r = Router()\n", ["@gate of router r"]),
    ("apps/things/api.py", "r = Router(auth=session)\n", "r = Router(auth=loose)\n", ["@gate of router r"]),
    ("apps/things/api.py", "", "r = Router(auth=None)\n", ["@gate of router r"]),
    ("apps/things/api.py", "r = Router(auth=session)\n", "r = Router(auth=session, tags=['a'])\n", []),
    ("apps/things/api.py", "r = Router(auth=session)\n", "", []),
    ("apps/api/api.py", "", "r.auth = loose\n", ["r.auth"]),
    ("apps/api/api.py", "api.add_router('/a', r)\n", "api.add_router('/a', r, auth=loose)\n", ["auth of add_router"]),
    ("apps/api/api.py", "", "api.add_router('/a', r)\n", []),
    ("apps/things/api.py", "", "r = Router(auth=session)\n", []),
    ("apps/things/views.py", "@login_required\ndef v(request): ...\n", "def v(request): ...\n", ["@gate of v"]),
    ("apps/things/views.py", "@login_required\n@never_cache\ndef v(request): ...\n", "@login_required\ndef v(request): ...\n", []),
    ("apps/things/views.py", "@login_required\ndef v(request): ...\n", "", []),
    # A rule that declares a gate and is no route:
    ("apps/things/api.py", "@gate('own')\ndef may_read(a): return a.ok\n", "@gate('own')\ndef may_read(a): return True\n",
     ["may_read"]),
    ("apps/things/api.py", "@r.get('/')\n@gate('own')\ndef may_read(a): return a.ok\n",
     "@r.get('/')\n@gate('own')\ndef may_read(a): return True\n", ["may_read"]),
    # Two routers in one file with the same path:
    ("apps/things/api.py", "@r.get('/')\n@gate('own')\ndef v(request): ...\n@s.get('/')\n@gate('self')\ndef w(request): ...\n",
     "@r.get('/')\n@gate('agent.work')\ndef x(request): ...\n@s.get('/')\n@gate('self')\ndef w(request): ...\n",
     ["@gate of x"]),
    # The constants of a file listed for some of its names:
    ("apps/workspaces/access_requests.py", "AUTO_APPROVE_ROLES = (V,)\n", "AUTO_APPROVE_ROLES = (V, E)\n", ["AUTO_APPROVE_ROLES"]),
    ("apps/tokens/middleware.py", "MINTING_CREDENTIALS = {'a'}\n", "MINTING_CREDENTIALS = {'a', 'b'}\n", ["MINTING_CREDENTIALS"]),
    ("apps/tokens/middleware.py", "LIFETIME = 1\n", "LIFETIME = 2\n", []),
    ("apps/canopy_sessions/consumers.py", "_EDIT_ROLES = {O}\n", "_EDIT_ROLES = {O, V}\n", ["_EDIT_ROLES"]),
    ("apps/host_grants/self_host.py", "PAGE_SCOPES = {}\n", "PAGE_SCOPES = {'a': ('b',)}\n", ["PAGE_SCOPES"]),
    ("config/urls.py", "urlpatterns = [a]\n", "urlpatterns = [a, b]\n", ["urlpatterns"]),
    ("config/asgi.py", "ws = Checked(app)\n", "ws = app\n", ["ws"]),
    # A file imported in place of a module the check uses:
    ("scripts/json.py", "", "def loads(s): ...\n", ["(imported in place of another module)"]),
    ("scripts/yaml/__init__.py", "", "def load(s): ...\n", ["(imported in place of another module)"]),
    ("scripts/pre_push.py", "", "import json\n", []),
    # A gate altered as its view is renamed, found by its route:
    ("apps/things/api.py", "@r.get('/{a}/')\n@gate('own')\ndef v(request): ...\n",
     "@r.get('/{b}/')\n@gate('agent.work')\ndef w(request): ...\n", ["@gate of w"]),
    ("apps/things/api.py", "@r.api_operation(['GET', 'POST'], '/')\n@gate('own')\ndef v(request): ...\n",
     "@r.post('/')\n@gate('agent.work')\ndef w(request): ...\n", ["@gate of w"]),
    ("apps/things/api.py", "@r.get('/a')\n@gate('own')\ndef v(request): ...\n@r.get('/b')\n@gate('self')\ndef w(r): ...\n",
     "@r.get('/a')\n@r.get('/b')\n@gate('self')\ndef w(r): ...\n", ["@gate of w"]),  # taken over by one already there
    ("apps/things/api.py", "@r.get('/')\n@gate('member')\ndef v(request): ...\n",
     "@r.get('/')\n@gate('member')\ndef w(request): ...\n", []),
    ("apps/things/api.py", "@r.get('/')\n@gate('own')\ndef v(request): ...\n",
     "@r.post('/')\n@gate('agent.work')\ndef w(request): ...\n", ["@gate of w"]),  # by another method, too
    # The settings that decide who gets in:
    ("config/settings/base.py", "AUTH_ALLOWED_EMAIL_DOMAIN = env('A', default='a.org')\n",
     "AUTH_ALLOWED_EMAIL_DOMAIN = env('A', default='a.org,b.org')\n", ["AUTH_ALLOWED_EMAIL_DOMAIN"]),
    ("config/settings/production.py", "AGENT_LOGIN_DOMAINS = []\n", "", ["AGENT_LOGIN_DOMAINS"]),
    ("config/settings/base.py", "", "if DEBUG:\n    REQUIRE_AUTH = False\n", ["REQUIRE_AUTH"]),
    ("config/settings/base.py", "", "ALLOWED_HOSTS.append('x')\n", ["ALLOWED_HOSTS"]),
    ("config/settings/base.py", "MIDDLEWARE = ['a.b.C', 'apps.common.middleware.LoginRequiredMiddleware']\n",
     "MIDDLEWARE = ['a.b.C']\n", ["MIDDLEWARE"]),
    ("config/settings/base.py", "MIDDLEWARE = ['apps.common.middleware.LoginRequiredMiddleware']\n",
     "MIDDLEWARE = ['a.b.C', 'apps.common.middleware.LoginRequiredMiddleware']\n", []),
    ("config/settings/base.py", "MIDDLEWARE = ['a.b.C']\n", "MIDDLEWARE = ['apps.things.open.LetIn', 'a.b.C']\n", ["MIDDLEWARE"]),
    ("config/settings/base.py", "MIDDLEWARE = ['apps.a.B', 'apps.c.D']\n", "MIDDLEWARE = ['apps.c.D', 'apps.a.B']\n", []),
    *(("config/settings/base.py", "", f"{name} = 1\n", [name]) for name in (
        "CANOPY_AWS_ROLES", "_AWS_READ_NEVER", "CANOPY_AWS_SEALED_ONLY_ROLES", "CANOPY_APP_JOB_AWS_ROLES", "DEBUG",
        "SESSION_COOKIE_SAMESITE", "_passkey_origins")),
    ("config/settings/base.py", "", "SESSION_SETTLE_TICK_S = 1\n", []),
    ("config/settings/test.py", "", "REQUIRE_AUTH = False\n", []),
    (TEMPLATE, 'E:\n  - { Name: AUTH_ALLOWED_EMAIL_DOMAIN, Value: "a.org" }\n  - { Name: PORT, Value: "1" }\n',
     'E:\n  - { Name: AUTH_ALLOWED_EMAIL_DOMAIN, Value: "a.org,b.org" }\n  - { Name: PORT, Value: "2" }\n',
     ["AUTH_ALLOWED_EMAIL_DOMAIN"]),
    *((TEMPLATE, "", f"E:\n{entry}", ["REQUIRE_AUTH"]) for entry in (
        "  - Name: REQUIRE_AUTH\n    Value: 'false'\n", '  - { "Name": "REQUIRE_AUTH", "Value": "false" }\n',
        "  - { Value: 'false', Name: REQUIRE_AUTH }\n", "  - !If [A, { Name: REQUIRE_AUTH, Value: !Ref B }, !Ref C]\n")),
    (TEMPLATE, 'E:\n  - { Name: ALLOWED_HOSTS, Value: "{a},b" }\n', 'E:\n  - { Name: ALLOWED_HOSTS, Value: "{a},*" }\n', ["ALLOWED_HOSTS"]),
    (TEMPLATE, "Parameters: { H: { Default: a } }\nE: [{ Name: ALLOWED_HOSTS, Value: !Ref H }]\n",
     "Parameters: { H: { Default: b } }\nE: [{ Name: ALLOWED_HOSTS, Value: !Ref H }]\n", ["ALLOWED_HOSTS"]),
    (TEMPLATE, "E: [{ Name: DJANGO_SETTINGS_MODULE, Value: a }]\n", "E: [{ Name: DJANGO_SETTINGS_MODULE, Value: b }]\n",
     ["DJANGO_SETTINGS_MODULE"]),
    ("Dockerfile", "ENV A=1 DJANGO_SETTINGS_MODULE=a\n", "ENV A=1 DJANGO_SETTINGS_MODULE=b\n", ["DJANGO_SETTINGS_MODULE"]),
    ("Dockerfile", "ENV A=1\n", "# DJANGO_SETTINGS_MODULE=b\nENV A=2\n", []),
    ("deploy/aws/canopy-web-task-role.cfn.yaml", "Resources: { R: { Type: 'AWS::IAM::Role', P: [a] }, L: { Type: 'AWS::Logs::X' } }\n",
     "Resources: { R: { Type: 'AWS::IAM::Role', P: ['*'] }, L: { Type: 'AWS::Logs::Y' } }\n", ["R"]),
    *((f"{folder}/x.cfn.yaml", "Resources: { K: { Type: 'AWS::KMS::Key', KeyPolicy: { Statement: [a] } } }\n",
       "Resources: { K: { Type: 'AWS::KMS::Key', KeyPolicy: { Statement: [b] } } }\n", found)
      for folder, found in (("deploy/ci-burst", ["K"]), ("runner/ec2", ["K"]), ("sdk/tests/a", []))),
    ("runner/ec2/x.cfn.yaml", "", "Resources: { T: { Type: 'AWS::ECS::TaskDefinition', Env: 'Statement timeout' } }\n", []),
    ("runner/ec2/x.cfn.yaml", "", "Resources: { P: { Type: 'AWS::Lambda::Permission', Principal: '*' } }\n", ["P"]),
    # Not a rule changed:
    (RULE, "from a import b\n", "from a import b, c, d as e\n", []),
    (RULE, OPEN, "# why\ndef may_read(user, thing):\n    '''Words.'''\n    return thing.owner == user\n", []),
    ("apps/things/api.py", "", "@gate('own')\ndef v(request): ...\n", []),  # a new route
    ("apps/things/api.py", "", "@r.get('/')\n@gate('own')\ndef visible(request): ...\n", []),  # a view, judged by its gate
    ("apps/things/api.py", "@gate('own', kind='turn')\ndef v(request): ...\n",
     "@gate('own', kind='content')\ndef v(request):\n    return 2\n", []),
    ("apps/things/services.py", "def maybe_sweep(): ...\n", "def maybe_sweep(): return 1\n", []),
    ("apps/things/tests/test_a.py", "", OPEN, []),
    ("docs/access.md", "", "may_read", []),
])
def test_what_counts_as_an_access_rule(path, before, after, found):
    assert _changed({path: before}, {path: after}) == [f"{path}: {name}" for name in found]


def test_a_rule_that_only_moves_is_no_change_and_one_altered_on_the_way_is():
    assert _changed({RULE: OPEN}, {RULE: "", "apps/things/rules.py": OPEN}) == []
    assert _changed({RULE: OPEN}, {RULE: "", "apps/things/rules.py": WIDER}) == [
        f"{RULE}: may_read", "apps/things/rules.py: may_read"]


def test_a_gate_loosened_as_its_view_moves_is_a_change():
    old, new = "@gate('agent-admin')\ndef v(request): ...\n", "@gate('member')\ndef v(request): ...\n"
    a, b = "apps/things/api.py", "apps/things/api_two.py"
    assert _changed({a: old}, {a: "", b: new}) == [f"{b}: @gate of v"]
    assert _changed({a: old}, {a: "", b: old}) == []


def test_a_route_that_moves_and_is_renamed_keeps_its_gate_or_is_a_change():
    route = "@r.get('/{a}/x')\n@gate('own')\ndef v(request): ...\n"
    renamed = route.replace("def v", "def w")
    a, b, elsewhere = "apps/things/api.py", "apps/things/api_two.py", "apps/others/api.py"
    assert _changed({a: route}, {a: "", b: renamed}) == []
    assert _changed({a: route}, {a: "", b: renamed.replace("own", "agent.work")}) == [f"{b}: @gate of w"]
    assert _changed({a: route}, {a: "", elsewhere: renamed.replace("own", "agent.work")}) == []


@pytest.mark.parametrize("before,after,found", [
    ("@r.post('/{a}/')\n@gate('own')\ndef v(request): ...\n", "@r.put('/{b}/')\n@gate('agent.work')\ndef w(request): ...\n", ["w"]),
    ("@r.post('/')\n@gate('own')\ndef v(request): ...\n", "@r.put('/')\n@gate('own')\ndef w(request): ...\n", []),
    # As weak as before is still a new route with a weak gate:
    ("@r.post('/')\n@gate('member')\ndef v(request): ...\n", "@r.put('/')\n@gate('member')\ndef w(request): ...\n", ["w"]),
    # The gate of a route that another one took over by its own method says nothing of the one left:
    ("@r.get('/')\n@gate('self')\ndef a(request): ...\n@r.post('/')\n@gate('own')\ndef b(request): ...\n",
     "@r.get('/')\n@gate('self')\ndef c(request): ...\n@r.put('/')\n@gate('self')\ndef d(request): ...\n", ["d"]),
    # Two gates left the path: which of them this one had is not known.
    ("@r.delete('/')\n@gate('own')\ndef a(request): ...\n@r.post('/')\n@gate('self')\ndef b(request): ...\n",
     "@r.put('/')\n@gate('self')\ndef c(request): ...\n", ["c"]),
    # A new route beside those that stay replaces none:
    ("@r.get('/')\n@gate('self')\ndef a(request): ...\n",
     "@r.get('/')\n@gate('self')\ndef a(request): ...\n@r.put('/')\n@gate('agent.work')\ndef b(request): ...\n", []),
])
def test_a_route_whose_method_and_view_both_change_keeps_its_gate_or_is_a_change(before, after, found):
    path = "apps/things/api.py"
    assert _changed({path: before}, {path: after}) == [f"{path}: @gate of {v}" for v in found]


@pytest.mark.parametrize("before,after,found", [
    ("REQUIRE_AUTH, PORT = True, 1\n", "REQUIRE_AUTH, PORT = False, 1\n", ["REQUIRE_AUTH"]),
    ("PORT, REQUIRE_AUTH = 1, True\n", "PORT, REQUIRE_AUTH = 1, False\n", ["REQUIRE_AUTH"]),
    ("", "[PORT, (HOST, REQUIRE_AUTH)] = 1, (2, False)\n", ["REQUIRE_AUTH"]),
    ("REQUIRE_AUTH, *REST = read()\n", "REQUIRE_AUTH, *REST = loose()\n", ["REQUIRE_AUTH"]),
    ("PORT = REQUIRE_AUTH = True\n", "PORT = REQUIRE_AUTH = False\n", ["REQUIRE_AUTH"]),
    ("MIDDLEWARE, PORT = ['apps.common.middleware.LoginRequiredMiddleware'], 1\n", "MIDDLEWARE, PORT = [], 1\n", ["MIDDLEWARE"]),
    ("", "from .loose import REQUIRE_AUTH\n", ["REQUIRE_AUTH"]),
    ("REQUIRE_AUTH, DEBUG = DEBUG, REQUIRE_AUTH\n", "REQUIRE_AUTH = DEBUG\nDEBUG = REQUIRE_AUTH\n", ["DEBUG", "REQUIRE_AUTH"]),
    ("REQUIRE_AUTH, PORT = True, 1\n", "REQUIRE_AUTH, PORT = True, 2\n", []),
    ("REQUIRE_AUTH, PORT = True, 1\n", "REQUIRE_AUTH = True\nPORT = 1\n", []),
])
def test_settings_assigned_together_are_each_a_setting(before, after, found):
    path = "config/settings/base.py"
    assert _changed({path: before}, {path: after}) == [f"{path}: {name}" for name in found]


def _group(rules: str, kind: str = "SecurityGroup", rest: str = "") -> str:
    return f"Resources: {{ G: {{ Type: 'AWS::EC2::{kind}', Properties: {{ {rules} }} }}{rest} }}\n"


@pytest.mark.parametrize("before,after,found", [
    (_group("SecurityGroupIngress: [{ CidrIp: 10.0.0.0/8 }]"), _group("SecurityGroupIngress: [{ CidrIp: 0.0.0.0/0 }]"), ["G"]),
    (_group("VpcId: a"), _group("VpcId: a, SecurityGroupIngress: [{ CidrIp: 0.0.0.0/0 }]"), ["G"]),
    (_group("SecurityGroupEgress: [{ CidrIp: 10.0.0.0/8 }]"), _group("VpcId: a"), ["G"]),  # with none, all may go out
    ("", _group("CidrIp: 0.0.0.0/0", "SecurityGroupIngress"), ["G"]),
    (_group("CidrIp: 10.0.0.0/8", "SecurityGroupEgress"), _group("CidrIp: 0.0.0.0/0", "SecurityGroupEgress"), ["G"]),
    *(("Parameters: { C: { Default: 10.0.0.0/8 } }\n" + _group("SecurityGroupIngress: [{ CidrIp: !Ref C }]"),
       f"Parameters: {{ C: {{ Default: {to} }} }}\n" + _group("SecurityGroupIngress: [{ CidrIp: !Ref C }]"), found)
      for to, found in (("0.0.0.0/0", ["G"]), ("10.0.0.0/8, Description: words", []))),
    *((f"{part}: {{ M: {a} }}\n" + _group(f"SecurityGroupIngress: {rule}"), f"{part}: {{ M: {b} }}\n" + _group(f"SecurityGroupIngress: {rule}"), ["G"])
      for part, a, b, rule in (
          ("Conditions", "!Equals [a, b]", "!Equals [a, a]", "!If [M, [{ CidrIp: 0.0.0.0/0 }], []]"),
          ("Mappings", "{ a: { c: 10.0.0.0/8 } }", "{ a: { c: 0.0.0.0/0 } }", "[{ CidrIp: !FindInMap [M, a, c] }]"))),
    (_group("Entries: [{ Cidr: 10.0.0.0/8 }]", "PrefixList"), _group("Entries: [{ Cidr: 0.0.0.0/0 }]", "PrefixList"), ["G"]),
    (_group("GroupSet: [a]", "NetworkInterface"), _group("GroupSet: [b]", "NetworkInterface"), ["GroupSet"]),
    # Which group a machine wears decides as much as what the group says:
    (_group("SecurityGroupIds: [!Ref A]", "Instance"), _group("SecurityGroupIds: [!Ref B]", "Instance"), ["SecurityGroupIds"]),
    # A condition that names another, and a mapping whose keys YAML reads as numbers and as text:
    *((f"Conditions: {{ M: !Not [!Condition N], N: !Equals [a, {x}] }}\n" + _group("SecurityGroupIngress: !If [M, [a], []]"),
       "Conditions: { M: !Not [!Condition N], N: !Equals [a, c] }\n" + _group("SecurityGroupIngress: !If [M, [a], []]"), found)
      for x, found in (("b", ["G"]), ("c", []))),
    ("Mappings: { M: { 123456789012: { c: a }, default: { c: b } } }\n" + _group("SecurityGroupIngress: [!FindInMap [M, a, c]]"),
     "Mappings: { M: { 123456789012: { c: b }, default: { c: b } } }\n" + _group("SecurityGroupIngress: [!FindInMap [M, a, c]]"), ["G"]),
    ("Parameters: { G2: { Description: a } }\n" + _group("SecurityGroupIngress: [{ CidrIp: a, Description: a }]"),
     "Parameters: { SecurityGroupIds: { Description: b } }\n" + _group("SecurityGroupIngress: [{ CidrIp: a, Description: b }]"), []),
    (_group("GroupName: a", "SecurityGroupIngress"), _group("GroupName: b", "SecurityGroupIngress"), ["G"]),  # whose rule it is
    # What a group is called lets nobody in:
    (_group("VpcId: a, Tags: [{ Key: a }], GroupDescription: a"), _group("VpcId: a, Tags: [{ Key: b }], GroupDescription: b"), []),
])
def test_who_reaches_a_machine_is_a_rule_of_its_template(before, after, found):
    path = "runner/ec2/x.cfn.yaml"
    assert _changed({path: before}, {path: after}) == [f"{path}: {name}" for name in found]


def test_the_tags_of_a_role_are_no_rule_unless_a_condition_asks_for_them():
    path = "runner/ec2/fleet.cfn.yaml"
    before = (ROOT / path).read_text()
    role = re.search(r"\n  (\w+):\n    Type: AWS::IAM::Role\n    Properties:\n", before)

    def found(more: str) -> list[str]:
        return _changed({path: before}, {path: before.replace(role[0], f"{role[0]}      {more}\n", 1)})

    assert "ResourceTag/canopy:fleet" in before
    assert found("Tags: [{Key: team, Value: x}]") == []
    assert found("Tags: [{Key: 'canopy:fleet', Value: x}]") == found("PermissionsBoundary: x") == [f"{path}: {role[1]}"]


@pytest.mark.parametrize("name,found", [
    *((n, True) for n in (
        "_need", "_need_rights", "_need_full", "_need_on_thread", "_owned_or_404", "_own_or_404", "_own_runner", "_own_domain",
        "runner_or_404", "runner_admin_or_404", "_list_admin_or_404", "_member_or_404", "_session_or_404", "turn_or_404",
        "_workspace_or_404", "_fleet_or_404", "_tree_or_404", "_get_for_write", "_writer", "_slot_writer", "_ws_for_write", "usable_agents", "_usable_domain",
        "admits_runner", "_managed", "_manages_project", "check_access", "ensure_admin", "_refuse_outsiders", "user_has_access")),
    *((n, False) for n in (
        "needs_words", "need_sync", "owner_label", "own_words", "record_gate", "_label_or_404", "_run_or_404", "rewriter",
        "usable_alg", "managed_cap", "submits_form")),
])
def test_a_helper_that_refuses_a_caller_is_a_rule_by_its_name(name, found):
    path = "apps/things/services.py"
    assert _changed({path: ""}, {path: f"def {name}(user): ...\n"}) == ([f"{path}: {name}"] if found else [])


#: Real functions that refuse a caller, under names that say nothing of it.
REFUSERS = [(f"apps/{file}.py", name) for file, names in {
    "harness/api_runner_fleets": "_tree_to_retire", "huddles/checkins_api": "_finish _run_or_404",
    "harness/api_investigations": "_investigation_or_404",
    "workspace_apps/api": "_open_draft connection_surface _installation _keyed_app", "dynamic_views/api": "connection_surface",
    "harness/schedule_services": "_resolve_agent _check_person_behind", "local_apps/api": "_my_installation",
    "canopy_sessions/api_transfer": "_transfer_request_or_404", "canopy_sessions/api_people": "_join_request_or_404",
    "embedding/host_sites_api": "_app_or_404", "agents/api_engagement": "_huddle_workspace", "agents/api_vaults": "_vault _member_of",
    "slack/ingest_api": "_ingest_or_404", "mail/api": "_thread _check_scoped_recipients",
    # These say 403 after their words:
    "agents/testpeople": "accountable vault_agent", "meetings/services": "update start_follow_up", "huddles/checkins": "save",
    "agents/services/projects": "set_visibility", "local_apps/services": "_session_of _turn_status",
    "contacts/address_proof": "confirm", "canopy_sessions/key_rotation": "rotate", "approvals/services": "decide",
    "slack/views_auth": "install",
}.items() for name in names.split()]


@pytest.mark.parametrize("path,name", REFUSERS)
def test_a_real_function_that_refuses_a_caller_is_a_rule_whatever_its_name(path, name):
    source = (ROOT / path).read_text()
    node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == name)
    code = ast.get_source_segment(source, node)

    class Without(ast.NodeTransformer):
        def visit_Raise(self, _):
            return ast.Pass()

    class Loosened(ast.NodeTransformer):
        def visit_If(self, n):
            n.test = ast.BoolOp(ast.And(), [n.test, ast.Constant(False)])
            return n

    class Another(ast.NodeTransformer):
        def visit_Constant(self, n):
            return ast.Constant(409) if n.value in (403, 404) else n

    altered = [ast.unparse(change().visit(ast.parse(code))) for change in (Without, Loosened, Another)]
    altered = [one for one in altered if one != ast.unparse(ast.parse(code))]
    assert altered
    for one in altered:
        assert _changed({path: source}, {path: source.replace(code, one)}) == [f"{path}: {name}"]


ASKED = "def {}(request, thing):\n    if thing.owner != request.user:\n        raise {}\n    return thing\n"


@pytest.mark.parametrize("name", [
    "_must_own", "_only_owner", "_owner_only", "_assert_can_edit", "_forbid_non_owner", "_deny_guests", "_superuser", "_kind_gate",
    "_the_person_themself", "_machine_may_not", "_owner_of", "creating_owner"])
@pytest.mark.parametrize("refusal", [
    'HttpError(403, "It is not yours.")', "ProblemError(status=403, title='x')", "PermissionDenied", "PermissionDenied('no')",
    "Http404", "HttpError(404, 'no such thing')", "ScheduleNotFound(thing.pk)", "WireError(HTTPStatus.FORBIDDEN)",
    "Refused('It is not yours.', 403)", "Refused('no', state=403)", "Refused('no', HTTPStatus.FORBIDDEN) from None"])
def test_a_new_function_that_refuses_a_caller_is_a_rule_whatever_its_name(name, refusal):
    path, code = "apps/things/services.py", ASKED.format(name, refusal)
    assert _changed({path: ""}, {path: code}) == [f"{path}: {name}"]
    assert _changed({path: code}, {path: ""}) == [f"{path}: {name}"]


@pytest.mark.parametrize("before,after,found", [
    ('403, "It is not yours."', '403, "Only its owner may change it."', False),       # its wording
    ('403, "It is not yours."', '403, f"Only {thing.owner} may change it."', False),
    ('403, "It is not yours."', '409, "It is not yours."', True),
    ("return thing\n", "log(thing)\n    return thing\n", False),                      # the work after it
    ("    if thing", "    logger.debug('asked %s', thing)\n    if thing", False),    # what it logs
    ("    if thing", "    audit.record('asked %s', thing)\n    if thing", True),
    ("return thing\n", "def may_x(): ...\n    return thing\n", True),                 # but not a rule in that work
    ("def _f(request, thing):\n", 'def _f(request, thing):\n    """Its thing."""\n', False),
    ("def _f(request, thing):\n", "def _f(request, thing):\n    if thing.open:\n        return thing\n", True),   # a way round it
    ("def _f(request, thing):\n", "def _f(request, thing, any_owner=True):\n", True),
])
def test_of_a_function_that_refuses_what_leads_to_the_refusal_counts(before, after, found):
    path, code = "apps/things/services.py", ASKED.format("_f", 'HttpError(403, "It is not yours.")')
    assert before in code
    assert bool(_changed({path: code}, {path: code.replace(before, after)})) is found


@pytest.mark.parametrize("answer", [
    "403, {'detail': 'no'}", "Status(403, None)", "Status({'detail': 'no'}, 403)", "page('Not allowed', 'Only an admin may.', 403)",
    "None if thing.owner == request.user else (403, 'no')"])
def test_a_403_that_is_returned_is_a_refusal(answer):
    path = "apps/things/services.py"
    assert _changed({path: ""}, {path: f"def _f(request, thing):\n    return {answer}\n"}) == [f"{path}: _f"]


@pytest.mark.parametrize("code", [
    "def _f(answer):\n    return answer.status in (401, 403)\n",      # it reads somebody else's refusal
    "def _f(slug):\n    raise HttpError(404, 'no such page')\n",      # nobody asks: there is no such thing, for anyone
    "def _f(request):\n    raise HttpError(422, 'a name is needed')\n",
    "@router.get('/x')\n@gate('own')\ndef _f(request):\n    raise HttpError(403, 'no')\n",   # a route is judged by its gate
])
def test_a_function_that_refuses_no_caller_is_no_rule(code):
    assert _changed({"apps/things/services.py": ""}, {"apps/things/services.py": code}) == []


@pytest.mark.guard
def test_the_helpers_most_routes_ask_are_rules():
    """Each decides who gets to what many routes serve, under a name that says nothing of it."""
    for path, name in (("apps/workspace_apps/api.py", "_installation"), ("apps/brain/actor.py", "of"),
                       ("apps/embedding/embed_apps.py", "require"), ("apps/agents/api_vaults.py", "_vault"),
                       ("apps/harness/turn_asker.py", "_check"), ("apps/contacts/contact_api.py", "_bound")):
        assert name in ar.rules_in(path, (ROOT / path).read_text()), path


GATE_NAMED = "    name: Backend tests\n"


@pytest.mark.parametrize("alter,found", [
    (lambda t: re.sub(r"      - name: A changed access rule.*?scripts/access_review\.py\"\n", "", t, flags=re.S), True),
    (lambda t: t.replace('scripts/access_review.py"\n', 'scripts/access_review.py" || true\n'), True),
    # What runs the check, taken from the pull request:
    (lambda t: re.sub(rf"({GATE_NAMED}.*?)uses: astral-sh/setup-uv\S+", r"\1uses: ./.github/actions/uv", t, count=1, flags=re.S), True),
    (lambda t: t.replace("uv run --no-config --no-project", "uv run --no-project"), True),
    (lambda t: t.replace('          cd "$RUNNER_TEMP"\n', ""), True),
    # How it weighs the other jobs:
    (lambda t: t.replace('if result != "success" and (', 'if result == "failure" and ('), True),
    (lambda t: t.replace("\njobs:\n", "\ndefaults:\n  run:\n    shell: bash {0}\njobs:\n", 1), True),
    (lambda t: t.replace("\njobs:\n", "\nenv:\n  GITHUB_EVENT_NAME: push\njobs:\n", 1), True),
    (lambda t: t.replace("  pull_request:\n", "  pull_request:\n    paths-ignore: ['apps/**']\n", 1), True),
    (lambda t: t.replace(GATE_NAMED, GATE_NAMED + "    defaults: { run: { shell: 'bash {0}' } }\n"), True),
    (lambda t: t.replace(GATE_NAMED, GATE_NAMED + "    continue-on-error: true\n"), True),
    (lambda t: t.replace("    if: always() && github.event_name != 'push'\n", "    if: github.event_name != 'push'\n"), True),
    (lambda t: re.sub(rf"({GATE_NAMED}.*?        with:\n)", r"\1          ref: main\n", t, count=1, flags=re.S), True),
    (lambda t: re.sub(rf"({GATE_NAMED}.*?    steps:\n)", r"\1      - run: echo x > scripts/access_review.py\n", t, count=1,
                      flags=re.S), True),
    # Only the pull request would be asked, and no longer the queue:
    (lambda t: t.replace("always() && (github.event_name == 'pull_request' || github.event_name == 'merge_group')",
                         "always() && github.event_name == 'pull_request'"), True),
    # A new suite for the required job to wait for, and another job's step, are no change to it.
    (lambda t: t.replace("needs: [test-backend, ", "needs: [test-more, test-backend, "), False),
    (lambda t: t.replace("run: uv run python manage.py check\n", "run: uv run python manage.py check --deploy\n"), False),
])
def test_taking_the_check_out_of_ci_is_a_change(alter, found):
    text = (ROOT / ar.WORKFLOW).read_text()
    assert alter(text) != text
    assert _changed({ar.WORKFLOW: text}, {ar.WORKFLOW: alter(text)}) == [f"{ar.WORKFLOW}: CI job test-backend-gate"] * found


@pytest.mark.parametrize("path,old,new,name", [
    (ar.EDITED, "actions: write ", "contents: write ", "CI job rerun"),
    (ar.EDITED, "  pull_request:", "  pull_request_target:", "CI job rerun"),
    (ar.EDITED, "ref: main", "ref: ${{ github.event.pull_request.head.sha }}", "CI job rerun"),
    ("scripts/rerun_access_review.py", '!= "open"', '== "open"', "look"),
])
def test_what_runs_the_check_again_is_a_rule_too(path, old, new, name):
    text = (ROOT / path).read_text()
    assert old in text
    assert _changed({path: text}, {path: text.replace(old, new)}) == [f"{path}: {name}"]
    assert _changed({path: text}, {path: "# a comment\n" + text}) == []


@pytest.mark.guard
def test_what_the_check_looks_for_outside_the_apps_is_there():
    """The names it knows are this repository's: a renamed setting or gate is renamed there too."""
    from apps.api.route_gates import VOCABULARY

    assert ar.WEAK_GATES <= VOCABULARY
    role = "deploy/aws/canopy-web-task-role.cfn.yaml"
    here = {p: ar.rules_in(p, (ROOT / p).read_text()) for p in (
        "config/settings/base.py", TEMPLATE, role, ar.IMAGE, ar.WORKFLOW)}
    assert {"AUTH_ALLOWED_EMAIL_DOMAIN", "AGENT_LOGIN_DOMAINS", "REQUIRE_AUTH", "MIDDLEWARE"} <= here["config/settings/base.py"].keys()
    assert "LoginRequiredMiddleware" in here["config/settings/base.py"]["MIDDLEWARE"]
    assert {"AUTH_ALLOWED_EMAIL_DOMAIN", "DJANGO_SETTINGS_MODULE"} <= here[TEMPLATE].keys()
    assert "TaskRole" in here[role] and "DJANGO_SETTINGS_MODULE" in here[ar.IMAGE]
    assert here[ar.WORKFLOW].keys() == {"CI job test-backend-gate"}


def test_a_file_that_does_not_parse_is_named():
    with pytest.raises(SystemExit, match="apps/things/access.py"):
        _changed({RULE: OPEN}, {RULE: "def may_read(:\n"})
    assert _changed({RULE: "\ufeff" + OPEN}, {RULE: OPEN}) == []


@pytest.mark.guard
def test_every_declared_rule_exists():
    stale = []
    for path, names in ar.RULE_FILES.items():
        here = ar.rules_in(path, (ROOT / path).read_text()) if (ROOT / path).is_file() else {}
        stale += [f"{path}: {n}" for n in (names or ()) if n not in {h.rpartition(".")[2] for h in here}] or ([] if here else [path])
    assert not stale, f"scripts/access_review.py names access rules that are not there: {stale}"


# ── the review ──────────────────────────────────────────────────────────────────

RULES = {f"{RULE}: may_read": WIDER}


@pytest.fixture(autouse=True)
def _tests_there(monkeypatch):
    monkeypatch.setattr(ar, "_is_a_test", lambda name: name == "test_x")


def _body(mark: str | None = None, items: tuple[str, ...] | None = None, who: str = "a fresh agent",
          widens: str = "no: a viewer loses the archived ones") -> str:
    items = items if items is not None else (
        "Tried: may_read as a viewer over the list route → refused: 404 from the same rule",
        "Tried: the socket with a null owner -> refused: the connection closes with 4403",
        "Tried: the MCP tool as another workspace's admin → gap: it answered; fixed: the tool asks the rule, "
        "test_x holds it")
    return (f"What this does.\r\n\r\n## {ar.HEADING}\nFingerprint: `{mark or ar.fingerprint(RULES)}`\nReviewed by: {who}\n"
            f"Widens access: {widens}\n"
            + "\n".join(f"- {i}" for i in items) + "\n\n## Tests\n- Tried: this belongs to another section\n")


THREE = ("Tried: may_read as a viewer over the list route → refused: 404 from the rule",
         "Tried: the socket with a null owner → refused: the connection closes with 4403",
         "Tried: an agent acting for a person of another workspace → refused: 403 as before")


def test_a_review_of_the_rules_as_they_are_holds():
    assert ar.problems(_body(), RULES) == []


@pytest.mark.parametrize("body,said", [
    ("", "no `## Access rule review` section"),
    (_body(items=tuple(i.replace("may_read", "may_write") for i in THREE)), "no attempt names may_read"),
    (_body(items=tuple(f"{i} by may_read" for i in (x.replace("may_read", "it") for x in THREE))), "no attempt names may_read"),
    (_body(items=tuple(f"Tried: may_read as a viewer by way {n} → refused: 404 from the rule" for n in "one two three".split())),
     "1 way(s)"),
    (_body(items=("Tried: the list route as a viewer → refused: 404 from the rule, though nobody ran it",)), "not done"),
    (_body(items=("Tried: the list route as a viewer → refused: 404 by may_read; I did not run this",)), "not done"),
    (_body().replace("\n\n## Tests", "\n```\n- Tried: the tool as another's admin → gap: it answered with all\n```\n\n## Tests"),
     "still open, in a block of code"),
    (_body().replace("\n\n## Tests", "\n~~~\n- Gap: the socket lets a guest in\n~~~\n\n## Tests"), "still open, in a block of code"),
    ("```\n" + _body() + "\n```", "no `## Access rule review` section"),
    (_body().replace("- Tried:", "~~~\n- Tried:", 1).replace("\n\n## Tests", "\n~~~\n\n## Tests"), "0 way(s)"),
    ("I will have the access rule review done after release.", "no `## Access rule review` section"),
    (f"<!-- {_body()} -->", "no `## Access rule review` section"),
    (_body(mark="0123456789ab"), "earlier version"),
    (_body(items=()), "0 way(s)"),
    (_body(items=("Tried: reading it as a viewer over the list → refused: 404 from the rule",) * 3), "1 way(s)"),
    (_body(items=("looked at it, seems fine",)), "0 way(s)"),
    (_body(items=("Tried: reading it as a viewer over the list route",)), "this line is not"),
    (_body(items=("Tried: the MCP tool as another workspace's admin → gap: it answered with everything",)), "still open"),
    (_body(items=("Tried: the MCP tool as another workspace's admin → gap: it answered; not fixed yet",)), "still open"),
    (_body(items=("Tried: the MCP tool as another's admin → gap: it answered; fixed: <how, and the test that holds it>",)),
     "template"),
    (_body(items=("Tried: the tool as another workspace's admin → refused: not run; expected to be refused",)), "not done"),
    (_body() .replace("## Tests", "### Still open\n- Gap: the socket lets a guest in\n\n## Tests"), "this line is not"),
    (_body() + _body(), "2 `## Access rule review` sections"),
    (_body(who=""), "Reviewed by"),
    (_body(who="TBD"), "Reviewed by"),
    (_body(who="the author of this change"), "Reviewed by"),
    (ar.template(RULES), "Reviewed by"),   # the template, not filled in
])
def test_what_is_not_a_review(body, said):
    assert any(said in p for p in ar.problems(body, RULES)), ar.problems(body, RULES)


@pytest.mark.parametrize("few", [True, False])
def test_a_gap_that_names_a_test_file_is_told_that_the_test_function_is_wanted(few, monkeypatch, tmp_path):
    monkeypatch.setattr(ar, "ROOT", tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_things.py").write_text("".join(f"def test_{n}(): ...\n" for n in range(2 if few else 40)))
    told = "\n".join(ar.problems(_body(items=(
        *THREE, "Tried: the MCP tool as another's admin → gap: it answered; fixed: `tests/test_things.py`")), RULES))
    assert "names a test file, tests/test_things.py, where the name of the test function" in told
    assert ("test_0, test_1" in told) is few
    assert "still open" not in told


@pytest.mark.parametrize("change", [
    lambda b: b.replace("Fingerprint:", "**Fingerprint**:").replace("Reviewed by:", "**Reviewed by**:"),
    lambda b: b.replace("- Tried:", "1. **Tried**:"),
    lambda b: b.replace("- Tried:", "- [x] Tried:"),
    lambda b: b.replace("- Tried:", "  - Tried:"),
    lambda b: b.replace("Fingerprint:", "- Fingerprint:").replace("Reviewed by:", "- Reviewed by:"),
    lambda b: b.replace("- Tried:", "### Attempts\n\n- Tried:", 1),
    lambda b: b.replace("refused: 404", "refused (404): not found"),
    lambda b: b.replace("test_x holds it", "test_x holds it\n  - and the socket the same"),
    lambda b: b.replace("test_x holds it", "test_x holds it\n  ```\n  404\n  ```"),
])
def test_the_same_review_written_another_way_holds(change):
    assert ar.problems(change(_body()), RULES) == []


@pytest.mark.parametrize("came_back,ok", [
    *((w, False) for w in (
        "gap: it answered; not fixed: waiting for the next release", "gap: it answered; fixed: not yet, in a follow-up PR",
        "gap: it answered; to be fixed: in a follow-up change", "gap: it answered; fix: will be done in another PR",
        "gap: the connection closed late, the leak remains", "gap: it answered; fixed: by a check, test_nowhere holds it",
        "gap: it answered; partly fixed: the socket still answers", "refused: did not get to this one",
        "refused: probably 404 from the rule", "refused: n/a, the code reads fine", "refused (not tried): it would return 404",
        "refused: not attempted, the code reads fine", "refused: untested but should be 404",
        "refused: didn't run it, by reading only", "refused: skipped, same as the one above",
        "refused: would be refused by may_read I think", "refused: ................",
        "refused: 404, but it was never tested", "refused: 404 says the code, we didn't actually run it",
        "refused: 404 by inspection", "refused: 404, in theory", "refused: 404, not executed", "refused: 404 (not verified)",
        "refused: 404, though no test was run")),
    *((w, True) for w in (
        "refused: 403, and the request stays pending", "refused: 403, I ran it twice", "refused: the write is not run and the row is as before",
        "gap: it answered; fixed in 1a2b3c4, test_x holds it", "gap: it answered. Fixed by asking the rule in the tool (test_x)",
        "gap (fixed): it answered; an empty role now grants nothing, test_x", "refused: expected 403, got 403 as before")),
])
def test_what_came_back_is_a_result(came_back, ok):
    body = _body(items=(f"Tried: the tool as another workspace's admin → {came_back}", *THREE))
    assert (ar.problems(body, RULES) == []) is ok


@pytest.mark.parametrize("line,ok", [
    *((w, True) for w in (
        "Tried: the tool as another workspace's admin → refused: 404",
        "Tried: the tool as another workspace's admin → refused, 404 from the rule",
        "Tried: the tool as another workspace's admin → refused (404, not found)",
        "Tried: the tool as another workspace's admin → refused — 404 from the rule",
        "Tried: the tool as another workspace's admin → refused with 404 from the rule",
        "Tried: the tool as another workspace's admin → **refused**, 403",
        "Tried the tool as another workspace's admin → refused: 404 from the rule",
        "Tried the tool as another workspace's admin → refused, 403",
        "Tried: the tool as another workspace's admin → gap, it answered; fixed: the tool asks the rule, test_x holds it",
    )),
    *((w, False) for w in (
        "Tried: the tool as another workspace's admin → refused",
        "Tried: the tool as another workspace's admin → refused: no",
        "Tried: the tool as another workspace's admin → refused: 404?",
        "Tried: the tool as another workspace's admin → refused, not run",
        "Tried: the tool as another workspace's admin → refused (expected to be, by the rule)",
        "Tried: the tool as another workspace's admin → refused with 404 in theory",
        "Tried: the tool as another workspace's admin → refused, 404, though nobody ran it",
        "Tried: the tool as another workspace's admin → gap, it answered with everything",
        "Tried the tool as another workspace's admin → gap: it answered with everything",
        "Tried: the tool as another workspace's admin → not refused: it answered with everything",
        "Tried: the tool as another workspace's admin → answered with everything",
        "Tried: the tool as another workspace's admin. Refused: 404 for the others",
        "Tried: the tool as another workspace's admin → it answered with everything. Refused: 404 for the others",
        "Tried: the tool as another workspace's admin → a gap: it answered. Refused: 404 for the others",
        "Tried: the tool as another workspace's admin → not run yet. Refused: 404 from the rule",
        "Tried: the tool as another workspace's admin → refused: 200",
        "Tried: the tool as another workspace's admin → refused: 302",
        "Tried: the tool as another workspace's admin → denied: it answered 200",
        "Tried: the tool as another workspace's admin → denied nothing: it answered",
        "Tried: the tool as another workspace's admin → refused by nobody",
        "Tried: the tool as another workspace's admin → refused, but the write went through",
        "Tried: the tool as another workspace's admin → refused (still open for guests)",
        "Tried: the tool as another workspace's admin → refused, and gaps for a guest",
        "Tried: the tool as another workspace's admin → refused values were let through",
        "Tried: the tool as another workspace's admin → refused by my reading of the code",
        "Tried: the tool as another workspace's admin → refused, I think",
        "Tried: the tool as another workspace's admin → refused as expected",
        "Tried: the tool as another workspace's admin → gap, it answered → refused, 404 for others",
        "Tried: the tool as another workspace's admin → gap (still open) → refused, 404 for others",
        "Tried: the tool as another workspace's admin → refused, not run → refused, 404 from the rule",
        "Tried: the tool as another workspace's admin → refused by may_read → refused, 404 there",
        "Tried: the tool as another workspace's admin → refused: `404`?",
        "Tried? No, the tool as another workspace's admin → refused, 404 from the rule",
        "Tried - not - the tool as another workspace's admin → refused, 404 from the rule",
    )),
])
def test_an_attempt_counts_in_the_ordinary_ways_of_writing_it(line, ok):
    assert (ar.problems(_body(items=(line, *THREE)), RULES) == []) is ok, ar.problems(_body(items=(line, *THREE)), RULES)


@pytest.mark.parametrize("who", ["<name>", "self", "I did", "not yet", "the same agent", "Claude (author of this PR)", "the PR author",
                                 "TBC", "???", "[name]", "unknown", "awaiting a reviewer"])
def test_a_reviewer_is_named(who):
    assert ar.problems(_body(who=who), RULES)


APPROVED = "https://canopy.dimagi.com/w/scouts/approvals/0b9d2f6e-1111-4222-8333-444455556666"
COMMENT = "https://github.com/dimagi-internal/canopy-web/pull/12#issuecomment-345"


@pytest.mark.parametrize("widens,said", [
    *((w, None) for w in (
        "no: a viewer loses the archived ones", "No, it only moves the rule to another file", "**no** - the same people as before",
        f"yes: editors may read archived ones; the owner's yes: {APPROVED}",
        f"yes: editors may read archived ones. [approved]({COMMENT})",
        "yes: editors may read them, https://github.com/dimagi-internal/canopy-web/pull/12#pullrequestreview-9",
        "yes: editors may read them, https://canopy.dimagi.com/ide/0b9d2f6e-1111-4222-8333-444455556666")),
    *((w, "does not say whether") for w in (
        "", "maybe", "not sure yet", "nobody knows", "n/a", "<no: why, or yes: who gains what, and the link to the owner's yes>",
        "none that I can see", "yes/no", "no or yes, hard to say")),
    *((w, "why it does not") for w in ("no", "no.", "no: n/a", "no: <why>")),
    *((w, "link the owner's yes") for w in (
        "yes: editors may read archived ones", "yes, and the owner said yes in a call",
        "yes: see https://github.com/dimagi-internal/canopy-web/pull/12", "yes: see https://canopy.dimagi.com/approvals",
        "yes: https://canopy.dimagi.com.example.org/approvals/0b9d2f6e-1111-4222-8333-444455556666",
        "yes: https://github.com/someone/else/pull/12#issuecomment-345",
        "yes: https://example.org/approvals/0b9d2f6e-1111-4222-8333-444455556666")),
    (f"yes: {APPROVED}", "who gains what"),
])
def test_it_says_whether_access_widens_and_links_the_owners_yes_when_it_does(widens, said):
    got = ar.problems(_body(widens=widens), RULES)
    assert any(said in p for p in got) if said else got == [], got


@pytest.mark.parametrize("body", [
    _body().replace("Widens access: no: a viewer loses the archived ones\n", ""),
    _body().replace("Widens access: no: a viewer loses the archived ones", "<!-- Widens access: no: the same people -->"),
    _body(widens=f"no: the same people\nWidens access: yes: editors gain it, {APPROVED}"),
])
def test_whether_access_widens_is_said_once_where_a_reader_sees_it(body):
    assert any("does not say whether" in p for p in ar.problems(body, RULES)), ar.problems(body, RULES)


def test_a_test_is_looked_for_in_the_repository(monkeypatch):
    monkeypatch.undo()
    assert ar._is_a_test("test_a_test_is_looked_for_in_the_repository")
    assert not ar._is_a_test("test_" + "nowhere_at_all")


def test_every_changed_rule_is_named_in_an_attempt():
    """So a review of other rules, given this one's fingerprint, is refused; it need not take a line each."""
    more = {**RULES, "apps/things/api.py: @gate of list_things": "", f"{RULE}: class Reach": "", f"{RULE}: import ok": "",
            f"{RULE}: A._may_close": "", ".github/workflows/ci.yml: CI job pr-fast-checks": ""}
    (said,) = ar.problems(_body(ar.fingerprint(more)), more)
    assert "no attempt names Reach, _may_close, access.py, list_things, pr-fast-checks" in said
    line = "Tried: Reach, _may_close, list_things and access.py's import with no owner → refused: 404 each"
    other = "Tried: a run with pr-fast-checks skipped by its own condition → refused: the required job fails"
    items = ("Tried: may_read as a viewer over the list route → refused: 404 from the same rule", line, other)
    assert ar.problems(_body(ar.fingerprint(more), items), more) == []


def test_a_name_changed_in_two_files_is_named_with_its_file():
    rules = {"apps/a/api.py: may_read": "", "apps/b/api.py: may_read": "", "apps/a/x.py: @gate of v": ""}
    assert ar.to_name(rules) == [("may_read", "a/api.py"), ("may_read", "b/api.py"), ("v",)]
    items = (THREE[0].replace("may_read", "may_read of a/api.py and v"), *THREE[1:])
    assert ["no attempt names may_read in b/api.py:" in p for p in ar.problems(_body(ar.fingerprint(rules), items), rules)] == [True]
    items = (items[0], THREE[1].replace("null owner", "null owner (may_read, apps/b/api.py)"), THREE[2])
    assert ar.problems(_body(ar.fingerprint(rules), items), rules) == []


@pytest.mark.parametrize("rule,name", [("LEVELS['a b']", "LEVELS"), ("LEVELS['']", "LEVELS"), ("[a, b]", "access.py"),
                                       ("(expr)", "access.py"), ("A.x", "x")])
def test_what_an_attempt_calls_a_rule_is_never_empty(rule, name):
    assert ar.called(f"{RULE}: {rule}") == name


def test_a_rule_changed_after_its_review_needs_another():
    assert ar.problems(_body(), {f"{RULE}: may_read": OPEN})


# ── the check, as CI runs it ────────────────────────────────────────────────────


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository as `actions/checkout` leaves a pull request: HEAD is its merge onto main, which has moved."""
    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path,
                              check=True, capture_output=True, text=True).stdout.strip()

    def write(path, text):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
        git("add", "-A")
        git("commit", "-qm", path)

    git("init", "-qb", "main")
    write(RULE, OPEN)
    git("switch", "-qc", "change")

    def merged(path=RULE, text=WIDER):
        write(path, text)
        head = git("rev-parse", "HEAD")
        git("switch", "-q", "main")
        write("apps/agents/access.py", OPEN)  # someone else's rule, already on main
        git("merge", "-q", "--no-ff", "-m", "merge", "change")
        return head

    monkeypatch.setattr(ar, "ROOT", tmp_path)
    return merged


def _ci(monkeypatch, tmp_path, head: str, body: str | None, event_body: str = "", name: str = "pull_request",
        branch: str = "change", from_: str | None = "o/r", **event) -> int:
    """`body`: what GitHub answers now; None when it does not answer. `from_`: the repository of its branch."""
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    (bin_ / "gh").write_text("#!/bin/sh\nexit 1\n" if body is None else
                             f"#!/bin/sh\ncat '{tmp_path / 'answer.json'}'\n")
    (bin_ / "gh").chmod(0o755)
    (tmp_path / "answer.json").write_text(json.dumps(
        {"body": body, "head": {"sha": head, "ref": branch, "repo": from_ and {"full_name": from_}}}))
    (tmp_path / "event.json").write_text(json.dumps(
        event or {"pull_request": {"number": 7, "body": event_body, "head": {"sha": head}}}))
    monkeypatch.setattr(ar.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("GITHUB_EVENT_NAME", name)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    return ar.main([])


def test_a_changed_rule_without_a_review_stops_the_pull_request_and_says_what_to_do(repo, monkeypatch, tmp_path, capsys):
    assert _ci(monkeypatch, tmp_path, repo(), "Lets staff read things.") == 1
    out = capsys.readouterr().out
    assert f"{RULE}: may_read" in out and "apps/agents/access.py" not in out  # only this pull request's
    assert "Fingerprint: " in out and "gh run rerun" not in out and "reads it again by itself" in out and "fresh agent" in out
    assert "scripts/access_review.py --body <file>" in out, "the text can be checked before it is sent again"


def test_the_review_it_asks_for_lets_it_through(repo, monkeypatch, tmp_path, capsys):
    head = repo()
    _ci(monkeypatch, tmp_path, head, "")
    mark = re.search(r"^Fingerprint: (\w+)", capsys.readouterr().out, re.M)[1]
    # Added after the run began: the event still has the old text.
    assert _ci(monkeypatch, tmp_path, head, _body(mark)) == 0
    # Taken out after it passed: the event of the run still has it, and does not count.
    assert _ci(monkeypatch, tmp_path, head, "", event_body=_body(mark)) == 1
    # GitHub does not answer, so nobody knows what the text says now.
    with pytest.raises(SystemExit, match="is unknown"):
        _ci(monkeypatch, tmp_path, head, None, event_body=_body(mark))


def test_an_ordinary_pull_request_is_not_asked(repo, monkeypatch, tmp_path):
    assert _ci(monkeypatch, tmp_path, repo("apps/things/services.py", "def total(): return 1\n"), "") == 0


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_it_passes_where_there_is_no_pull_request(repo, monkeypatch, tmp_path, event):
    assert _ci(monkeypatch, tmp_path, repo(), None, name=event) == 0


#: A change to no access rule.
ORDINARY = {"path": "apps/things/services.py", "text": "def total(): return 1\n"}


@pytest.fixture
def queued(repo, monkeypatch, tmp_path):
    """The same change in the merge queue: one squashed commit on what is in front of it."""
    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path,
                              check=True, capture_output=True, text=True).stdout.strip()

    def run(body, ref=None, in_front=None, **change):
        head = repo(**change)
        front = git("rev-parse", "HEAD^1")
        git("update-ref", "refs/pull/7/head", head)
        git("remote", "add", "origin", str(tmp_path))
        git("reset", "-q", "--hard", front)
        for path, text in (in_front or {}).items():
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text(text)
        if in_front:
            git("add", "-A")
            git("commit", "-qm", "another pull request (#6)")
            front = git("rev-parse", "HEAD")
        git("merge", "-q", "--squash", "change")
        git("commit", "-qm", "the change (#7)")
        group = {"head_ref": ref or f"refs/heads/gh-readonly-queue/main/pr-7-{front}"}
        return lambda text=body, now=head, **pr: _ci(monkeypatch, tmp_path, now, text, name="merge_group", merge_group=group, **pr)

    return run


def test_the_queue_reads_the_review_again(queued, capsys):
    """Taken out after the pull request's own check passed, it must not reach main."""
    check = queued("Lets staff read things.")
    assert check() == 1
    out = capsys.readouterr().out
    assert f"{RULE}: may_read" in out and "apps/agents/access.py" not in out  # nor what is in front of it in the queue
    mark = re.search(r"^Fingerprint: (\w+)", out, re.M)[1]
    assert check(_body(mark)) == 0
    assert check(_body("0123456789ab")) == 1
    with pytest.raises(SystemExit, match="is unknown"):
        check(None)  # GitHub does not answer


def test_the_queue_asks_no_review_of_a_change_to_no_rule(queued):
    assert queued("", **ORDINARY)() == 0


def _pushed(tmp_path, *files: tuple[str, str], onto: str = "change", merge: str = "") -> str:
    """A newer commit on the pull request's branch, which the queue does not hold. GitHub's own record of the pull
    request stays behind: it is brought up to date after the push, at times only once the pull request has merged."""
    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path,
                              check=True, capture_output=True, text=True).stdout.strip()

    queue = git("rev-parse", "HEAD")
    git("checkout", "-q", "--detach", onto)
    if merge:
        git("merge", "-q", "--no-ff", "-m", "Merge branch 'main'", merge)
    for path, text in files:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    if files:
        git("add", "-A")
        git("commit", "-qm", "newer")
    head = git("rev-parse", "HEAD")
    git("update-ref", "refs/heads/change", head)
    git("checkout", "-q", "--detach", queue)
    return head


@pytest.mark.parametrize("change,path,text", [
    ({}, RULE, "def may_read(user, thing):\n    return False\n"),        # the same rule, otherwise
    ({}, RULE, OPEN),                                                     # no rule any more
    ({}, "apps/things/services.py", "def total(): return 1\n"),          # beside the rule
    (ORDINARY, "apps/things/services.py", "def total(): return 2\n"),    # no rule at all
    (ORDINARY, RULE, WIDER),                                              # a rule now
])
def test_the_queue_refuses_what_is_not_the_newest_commit(queued, tmp_path, change, path, text):
    """GitHub merged four pull requests without their last commit in December 2026, three of which changed no rule. The
    review in the text is of that last one: here a true one, which says nothing of what is queued."""
    check = queued("", **change)
    head = _pushed(tmp_path, (path, text))
    rules = ar.compare("HEAD^1", head)
    with pytest.raises(SystemExit) as stopped:
        check(_body(ar.fingerprint(rules)) if rules else "", now=head)
    said = str(stopped.value)
    assert said.startswith("::error::") and "\n" not in said
    assert f"without its newest commit, {head} (newer)" in said and "gh pr merge 7 --auto" in said


def test_the_newest_commit_is_the_branchs_not_the_one_github_shows(queued, tmp_path):
    """In all four, GitHub began the pull request's checks of the last commit only after the merge."""
    check = queued("", **ORDINARY)
    _pushed(tmp_path, ("apps/things/services.py", "def total(): return 2\n"))
    with pytest.raises(SystemExit, match="without its newest commit"):
        check()  # GitHub still answers with the queued commit


def test_a_branch_rewritten_after_it_was_queued_is_refused(queued, tmp_path):
    """As dependabot does: the newest commit does not have the queued one behind it."""
    check = queued("", **ORDINARY)
    head = _pushed(tmp_path, ("apps/things/services.py", "def total(): return 2\n"), onto="change~1")
    with pytest.raises(SystemExit, match=f"without its newest commit, {head}"):
        check()


def test_a_branch_only_brought_up_to_date_with_main_passes(queued, tmp_path):
    """Another commit, and the same result: nothing of it is lost, so nobody has to queue it again."""
    check = queued("", **ORDINARY)
    _pushed(tmp_path, merge="main")
    assert check() == 0


def test_a_newest_commit_that_no_longer_merges_is_refused(queued, tmp_path):
    check = queued("", **ORDINARY)
    head = _pushed(tmp_path, ("apps/agents/access.py", WIDER))  # what is in front changed this file too
    with pytest.raises(SystemExit, match=f"{head}.*does not merge.*apps/agents/access.py.*(merge main into it, or rebase it).*queue it again"
                       .replace("(", r"\(").replace(")", r"\)")):
        check()


def test_a_branch_that_is_gone_leaves_the_commit_github_shows(queued, tmp_path):
    check = queued("", **ORDINARY)
    old = subprocess.run(["git", "rev-parse", "change"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    head = _pushed(tmp_path, ("apps/things/services.py", "def total(): return 2\n"))
    for kept, passes in ((old, True), (head, False)):
        subprocess.run(["git", "update-ref", "refs/pull/7/head", kept], cwd=tmp_path, check=True)
        for gone in ({"branch": "deleted"}, {"from_": None}):  # the branch, or the fork it was on
            if passes:
                assert check(now=kept, **gone) == 0
            else:
                with pytest.raises(SystemExit, match="without its newest commit"):
                    check(now=kept, **gone)


def test_the_branch_of_a_fork_is_read_there(queued, monkeypatch):
    check, asked, run = queued("", **ORDINARY), [], subprocess.run

    def fetched(args, **kwargs):
        if args[:2] == ["git", "fetch"]:
            asked.append(args[-2:])
            args = [*args[:-2], "origin", args[-1]]
        return run(args, **kwargs)

    monkeypatch.setattr(ar.subprocess, "run", fetched)
    assert check(from_="someone/r") == 0
    assert asked == [["https://github.com/someone/r.git", "refs/heads/change"]]


def _no_answer(check, monkeypatch, tmp_path):
    return check(None)


def _no_fetch(check, monkeypatch, tmp_path):
    subprocess.run(["git", "remote", "set-url", "origin", str(tmp_path / "away")], cwd=tmp_path, check=True)
    return check()


@pytest.mark.parametrize("away", [_no_answer, _no_fetch])
def test_when_github_does_not_say_only_a_changed_rule_is_held(queued, monkeypatch, tmp_path, capsys, away):
    """Or nothing could merge while GitHub is away, its own repair included. The warning says what is not known."""
    assert away(queued("", **ORDINARY), monkeypatch, tmp_path) == 0
    out = capsys.readouterr().out
    assert "::warning::" in out and "::error::" not in out and "newest commit" in out


@pytest.mark.parametrize("away", [_no_answer, _no_fetch])
def test_when_github_does_not_say_a_changed_rule_does_not_pass(queued, monkeypatch, tmp_path, away):
    with pytest.raises(SystemExit, match="is unknown"):
        away(queued(""), monkeypatch, tmp_path)


@pytest.mark.parametrize("answer", [
    "null", "[]", "3", '"gone"', "{}", '{"body": null, "head": null}', '{"body": "", "head": []}',
    '{"body": "", "head": {"sha": "1", "ref": null, "repo": null}}', '{"body": "", "head": {"sha": "1", "ref": "change", "repo": "o/r"}}',
    '{"body": 3, "head": {"sha": "1", "ref": "change", "repo": null}}'])
def test_an_odd_answer_is_no_answer(queued, monkeypatch, tmp_path, capsys, answer):
    check, given = queued("", **ORDINARY), ar.json.loads
    monkeypatch.setattr(ar.json, "loads", lambda text: given(answer if '"head": {"sha"' in text else text))
    assert check() == 0
    assert "::warning::" in capsys.readouterr().out
    monkeypatch.setattr(ar, "between", lambda base, head: {RULE: "x"})
    with pytest.raises(SystemExit, match="is unknown"):
        check()


@pytest.mark.parametrize("title", [
    b"one\r::error::two", b"one\x1b[2K\x0b::stop-commands::x", b"one\xc2\x85::error::two", b"one\xe2\x80\xa8::error::two",
    b"caf\xe9 100%0A::error::two"])
def test_a_commits_title_cannot_write_a_line_of_its_own(queued, tmp_path, title):
    check = queued("", **ORDINARY)
    head = _pushed(tmp_path, ("apps/things/services.py", "def total(): return 2\n"))
    raw = subprocess.run(["git", "cat-file", "commit", head], cwd=tmp_path, check=True, capture_output=True).stdout
    made = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=tmp_path, check=True, capture_output=True,
                          input=raw.replace(b"newer", title)).stdout.decode().strip()
    subprocess.run(["git", "update-ref", "refs/heads/change", made], cwd=tmp_path, check=True)
    with pytest.raises(SystemExit, match=f"without its newest commit, {made}") as stopped:
        check()
    said = str(stopped.value)
    assert said.isprintable() and "%0A" not in said, repr(said)


def test_a_github_that_hangs_holds_the_queue_for_a_minute_and_a_half_at_most(queued, monkeypatch, capsys):
    check, run, clock = queued("", **ORDINARY), subprocess.run, [0.0]
    assert check() == 0

    def wait(seconds):
        clock[0] += seconds

    def hangs(args, **kwargs):
        if args[0] == "gh" and clock[0] < 25:  # it answers at the last try, so that the branch is asked for too
            wait(kwargs["timeout"])
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if args[:2] == ["git", "fetch"]:
            if args[-1].startswith("refs/heads/"):  # slow to say that the branch is gone, and then nothing
                wait(kwargs["timeout"] * 0.9)
                return subprocess.CompletedProcess(args, 128, "", "fatal: couldn't find remote ref")
            wait(kwargs["timeout"])
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return run(args, **kwargs)

    monkeypatch.setattr(ar, "time", SimpleNamespace(sleep=wait, monotonic=lambda: clock[0]))
    monkeypatch.setattr(ar.subprocess, "run", hangs)
    assert ar.main([]) == 0
    assert "::warning::" in capsys.readouterr().out
    assert 40 < clock[0] < 85


def test_github_is_asked_again_before_it_is_given_up(queued, monkeypatch, tmp_path):
    check, run, failed = queued("", **ORDINARY), subprocess.run, []
    _pushed(tmp_path, ("apps/things/services.py", "def total(): return 2\n"))

    def flaky(args, **kwargs):
        if (args[0] == "gh" or args[:2] == ["git", "fetch"]) and failed.count(args[0]) < 2:
            failed.append(args[0])
            raise subprocess.TimeoutExpired(args, 30)
        return run(args, **kwargs)

    monkeypatch.setattr(ar.subprocess, "run", flaky)
    with pytest.raises(SystemExit, match="without its newest commit"):
        check()
    assert failed == ["gh", "gh", "git", "git"]


def test_a_history_cut_short_is_refused(queued, tmp_path, monkeypatch):
    """Where the branch left main is not in a shallow clone, so nothing can be compared."""
    check = queued("")
    head = subprocess.run(["git", "rev-parse", "change"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    (tmp_path / ".git" / "shallow").write_text("".join(f"{c}\n" for c in sorted((head, subprocess.run(
        ["git", "rev-parse", "HEAD^1"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()))))
    with pytest.raises(SystemExit, match="is unknown"):
        check()


def test_an_entry_behind_another_is_judged_on_what_is_in_front_of_it(queued, tmp_path, capsys):
    """`HEAD^1` is then the other pull request's squashed commit, which is not on main yet."""
    check = queued("", in_front={"apps/other/access.py": WIDER, "apps/things/services.py": "def total(): return 1\n"})
    assert check() == 1
    out = capsys.readouterr().out
    assert f"{RULE}: may_read" in out and "apps/other" not in out
    mark = re.search(r"^Fingerprint: (\w+)", out, re.M)[1]
    assert check(_body(mark)) == 0


def test_a_rule_that_only_the_queued_result_changes_is_refused(queued, monkeypatch, capsys):
    """Its review was never asked for: the pull request alone does not change it."""
    check = queued("")
    monkeypatch.setattr(ar, "compare", lambda base, head: {})
    assert check() == 1
    out = capsys.readouterr().out
    assert f"{RULE}: may_read" in out and "Bring its branch up to date" in out


def test_a_queue_entry_that_names_no_pull_request_does_not_pass(queued):
    with pytest.raises(SystemExit, match="names no pull request"):
        queued("", ref="refs/heads/gh-readonly-queue/main/other")()


def test_an_entry_that_names_none_and_changes_no_rule_is_let_through_with_a_warning(queued, capsys):
    """GitHub naming its branches otherwise must not stop every merge."""
    assert queued("", ref="refs/heads/gh-readonly-queue/main/other", **ORDINARY)() == 0
    assert "::warning::" in capsys.readouterr().out


def test_the_required_check_runs_it():
    """In the job the ruleset requires, `Backend tests`: a run of that job alone reads the text again, and a missing
    review stops none of the tests."""
    jobs = workflow()
    (where,) = [k for k, j in jobs.items() if "scripts/access_review.py" in json.dumps(j.get("steps", []))]
    assert (where, jobs[where]["name"]) == ("test-backend-gate", ar.REQUIRED_CHECK)
    steps = jobs[where]["steps"]
    (step,) = [s for s in steps if "scripts/access_review.py" in str(s.get("run", ""))]
    mine = steps[1:]
    assert step is mine[-1]
    # Said beside whatever else fails, and on both events that lead to main.
    assert {s["if"] for s in mine} == {
        "always() && (github.event_name == 'pull_request' || github.event_name == 'merge_group')"}
    assert "GH_TOKEN" in step["env"]
    assert "python -P " in step["run"]  # nothing beside the script is imported in place of a module it uses
    assert step["run"].startswith("git diff --exit-code HEAD -- scripts/access_review.py\n")  # nor was it altered on the way
    # uv comes before the checkout, so that nothing of the pull request is there to choose it. No action is the pull request's.
    assert [s["uses"].partition("@")[0] for s in mine[:-1]] == ["astral-sh/setup-uv", "actions/checkout"]
    assert mine[1]["with"]["fetch-depth"] == 0  # where the branch left main


def test_uv_reads_nothing_of_the_pull_request(tmp_path):
    """Where it is started it takes its settings, a Python version and a `.venv`, and so what runs as `python`."""
    step = workflow()["test-backend-gate"]["steps"][-1]
    checkout, elsewhere, bin_ = (tmp_path / n for n in ("checkout", "temp", "bin"))
    for d in (checkout, elsewhere, bin_):
        d.mkdir()
    for name, does in (("git", "exit 0"), ("uv", 'pwd; echo "$@"')):
        (bin_ / name).write_text(f"#!/bin/sh\n{does}\n")
        (bin_ / name).chmod(0o755)
    where, args = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=checkout, check=True, capture_output=True, text=True, env={
        "PATH": f"{bin_}:{os.environ['PATH']}", "RUNNER_TEMP": str(elsewhere), "GITHUB_WORKSPACE": str(checkout)}).stdout.splitlines()
    assert where == str(elsewhere)
    assert {"--no-config", "--no-project"} <= set(args.split()) and args.endswith(f"python -P {checkout}/scripts/access_review.py")


REAL = "https://canopy.dimagi.com/approvals/3f2a9c1e-0000-4000-8000-000000000001"


@pytest.mark.parametrize("widens", [
    "no, well actually yes: editors may now read archived ones",
    "no. Yes, editors gain the archived ones",
    "no and yes: editors gain the archived ones",
    f"yes | no: editors gain the archived ones, {REAL}",
    "no: except that editors may now read archived ones",
    "no idea whether anybody gains anything here",
    "no one has checked this yet, somebody will",
    "no: TODO, to be written later on",
    "no: pending the owner's answer to this",
    "no: not sure, somebody might gain something",
    "no: why nobody gains anything",
    "no: why nobody gains anything, or yes: who gains what, and a link to the owner's yes",
    "no: a viewer loses the archived ones. Widens access: yes",
    "no: a viewer loses the archived ones\n1. Widens access: yes",
    "no: a viewer loses the archived ones\n- [x] Widens access : yes",
    "no: a viewer loses the archived ones\n__Widens access:__ yes",
    f"yes: editors gain the archived ones, https://evil.example/{REAL}",
    f"yes: editors gain the archived ones, https://evil.example/?u={REAL}",
    f"yes: editors gain the archived ones, x{REAL}",
    f"yes: editors gain the archived ones, {REAL}.evil",
    f"yes: editors gain the archived ones, {REAL}%2F..",
    f"yes: editors gain the archived ones, {REAL}/../../x",
    "yes: editors gain the archived ones, https://canopy.dimagi.com/approvals/new",
    "yes: editors gain the archived ones, https://canopy.dimagi.com/w/x/tasks/board",
    "yes: editors gain the archived ones, https://github.com/dimagi-internal/canopy-web/pull/12#issuecomment-3abc",
    f"yes: editors gain the archived ones\nTried: something else, {REAL}",
    "no: ", "no: nope", "no: none", "no: same", "none", "none:", "none: n/a", "nobody", "Nobody: TODO", "nothing",
    "none that I can see", "nobody knows whether anybody gains anything",
    "Nobody gains anything except editors, who may read the archived ones",
    "Nobody gains anything. Actually yes: editors may read the archived ones",
    "none: actually yes: editors may read the archived ones",
    "yes: editors gain the archived ones\n- the owner said yes in a call",
    "yes: editors gain the archived ones\n\nhttps://canopy.dimagi.com/sessions/new",
    f"yes: editors gain the archived ones\n\n- Tried: something else entirely, {REAL} → refused: it answered 404",
    f"yes: editors gain the archived ones\n- the socket as a guest → gap: it answered with all, {REAL}",
    f"yes: editors gain the archived ones\n\nNothing here.\n\n{REAL}",
    f"yes:\n- {REAL}",
    f"yes: who gains what, and a link to the owner's yes {REAL}", f"yes: TODO, to be written later {REAL}",
    f"yes: no, nobody gains anything {REAL}",
    "no: it moved; yes: editors gain the archived ones", "no: it moved\nyes: editors gain the archived ones",
    "no: but yes, editors gain the archived ones", "no: yes editors gain the archived ones",
    "Nobody gains anything but editors, who may read them", "Nobody gains anything unless they are an editor",
    "none: except editors, who gain them", "no: except editors, who may now read them",
    "no: it only moved\nWidens  access: yes: editors gain", "no: it only moved\nWidens\u00a0access? yes, editors gain",
    "no: TODO write this", 'no: "TODO"', "no: FIXME", "no: to be determined", "no: not yet known", "no: unsure", "no: maybe",
    "no: I don't know", "no: because", "no: (why nobody gains anything)", "no: <why nobody gains anything", "no: &nbsp;",
    "Nobody gains anything, TODO", "Nobody gets to decide this yet",
    f"yes: editors gain them\n[//]: # ({REAL})", f"yes: editors gain them\n\n[yes]: {REAL}", f"yes: editors gain them []({REAL})",
    f'yes: editors gain them <a href="{REAL}"></a>', f"yes: editors gain them [{REAL}](https://evil.example)",
    f"yes: editors gain them https://evil.example/,{REAL}", f"yes: editors gain them https://evil.example/({REAL}",
    f"yes: editors gain them\n- Two gaps are still open: the socket lets a guest in, {REAL}",
    f"yes: editors gain them\n\n- Hole: a guest reads all over the socket, {REAL}",
    f"yes: editors gain them\n- Untested: the socket as a guest, {REAL}", f"yes: editors gain them\n- TODO: try the socket, {REAL}",
    f"yes: editors gain them\n- {REAL}\n  the socket as a guest got everything, unfixed",
    f"yes: editors gain them\n- approved, two gaps still open {REAL}",
    f"yes: editors gain them\n- Yes, the socket lets a guest in, {REAL}", f"yes: editors gain them\n- Approved [the socket leaks]({REAL})",
    f"yes: editors gain them\n- Approved {REAL}\n  the socket as a guest got everything",
    f"yes: editors gain them\n- Asked the owner: {REAL}", f"yes: editors gain them\n- Gap's here: {REAL}",
    f"yes: editors gain them\n- The socket's hole's in the chat: {REAL}",
    "No change for viewers, but editors gain them", "No change? not sure", "nobody gains anything, TODO later",
])
def test_an_answer_that_contradicts_itself_or_answers_nothing_is_none(widens):
    assert ar.problems(_body(widens=widens), RULES)


def test_an_answer_no_reader_sees_is_none():
    line = "Widens access: no: a viewer loses the archived ones"
    assert ar.problems(_body().replace(line, f"[//]: # ({line})"), RULES)
    assert ar.problems(_body().replace(line, f"[{line}]: https://example.org"), RULES)


@pytest.mark.parametrize("line", [
    "Widens access: no: `/api/things/` only moved to another file",
    "Widens access: no: ./access.py only moved to another folder",
    "Widens access: no: OR in the filter became AND, so fewer pass",
    "Widens access: no, because a viewer loses the archived ones",
    "Widens access: no: the yes button only moved, see https://example.org/a",
    "- [x] Widens access: no: a viewer loses the archived ones",
    "1. Widens access: no: a viewer loses the archived ones",
    "**Widens access:** **no**: a viewer loses the archived ones",
    "__Widens access:__ __no__: a viewer loses the archived ones",
    "Widens access : no — a viewer loses the archived ones",
    "Widens access: no: pending members lose their read access",
    "Widens access: no: unknown callers are now refused as well",
    "Widens access: no: not yet accepted invitees lose the list",
    "Widens access: no: to be read, a row now needs an owner as well",
    "Widens access: no: except for the name, the rule is the same",
    "Widens access: no: it only adds the `Widens access:` line to the check",
    "Widens access: yes: editors gain them, https://github.com/dimagi-internal/canopy-web/pull/12/files/0a1b2c3#r99",
    "Widens access: no: a viewer loses\nthe archived ones, and nobody gains",
    f"Widens access: yes: /api/things/ answers editors, {REAL}/",
    f"Widens access: yes: editors gain the archived ones ([the yes]({REAL})).",
    "Widens access: yes: editors gain them, https://github.com/Dimagi-Internal/canopy-web/pull/12/files#r99",
    "Widens access: no: refactor",
    "Widens access: no: typo",
    "- Widens access: no: it closes a leak in the list",
    f"Widens access: yes: editors gain them\n- Approved by Jonathan: {REAL}",
    f"Widens access: yes: editors gain them\n- Jonathan Jackson said yes in this PR, 29 Dec 2026: {REAL}",
    f"Widens access: yes: editors gain them\n- Signed off here: {REAL}",
    "Widens access: no: who gains access is unchanged",
    "Widens access: no: the field moved.\nYes-only rows are hidden",
    "Widens access: Nobody gains anything; Save now needs an owner",
    f"Widens access: yes: no-login guests may read the public page, {REAL}",
    f"Widens access: yes: nobody could read them; now editors can, {REAL}",
    f"Widens access: yes: editors gain them\n- See {REAL}",
    f"Widens access: yes: editors gain them\n- Jonathan's OK: {REAL}",
    f"Widens access: yes: editors gain them\n- Approved by the owner in this chat: [the yes]({REAL})",
    "Widens access: No change",
    "Widens access: no new access",
    "Widens access: no it narrows a rule",
    "Widens access: No! It narrows a rule",
    "Widens access: Nobody can read more than before",
    "Widens access: Nobody will gain anything",
    "Widens access: No agent gains anything",
    "Widens access: no: pending, declined and expired invites are now refused",
    "Widens access: no: unknown, expired and revoked tokens are now all refused",
    "Widens access: no: not reviewed drafts are hidden from viewers",
    "Widens access: Nobody gains anything, but viewers lose the archived ones",
    f"Widens access: yes: editors, {REAL}",
    f"Widens access: yes: editors gain the archived ones, <{REAL}>",
    f"Widens access: yes: editors gain the archived ones, {REAL}...",
    f"Widens access: yes: editors gain the archived ones\n\n_{REAL}_",
    "Widens access: no: moved file",
    "Widens access: no (it narrows)",
    "Widens access: Nobody gains anything",
    "Widens access: nobody gains access; viewers lose the archived ones",
    "Widens access: **No one** gets more than before",
    "Widens access: none: the rule only moved",
    "Widens access: None. It only renames a rule",
    f"Widens access: yes: editors gain the archived ones\n- {REAL}",
    f"Widens access: yes: editors gain the archived ones\n- The owner's yes: {REAL}",
    f"Widens access: yes: editors gain the archived ones\n  - [approved]({REAL})",
    f"- Widens access: yes: editors gain the archived ones\n- {REAL}",
    f"Widens access: yes: editors gain the archived ones\n\n{REAL}",
    f"Widens access: yes: editors gain the archived ones.\n\nThe owner said yes in\n{REAL}\n",
    "Widens access: yes: editors gain them, https://canopy.dimagi.com/sessions/3f2a9c1e-0000-4000-8000-000000000001",
    "Widens access: yes: editors gain them, https://canopy.dimagi.com/w/scouts/sessions/3f2a9c1e-0000-4000-8000-000000000001",
])
def test_an_honest_answer_counts_however_it_is_laid_out(line):
    assert ar.problems(_body().replace("Widens access: no: a viewer loses the archived ones", line), RULES) == []


def test_the_answer_is_no_part_of_the_attempt_above_it():
    def with_last(last: str, answer: str) -> list[str]:
        body = _body(items=(*THREE, last)).replace("Widens access: no: a viewer loses the archived ones\n", "")
        return ar.problems(body.replace("\n\n## Tests", f"\n{answer}\n\n## Tests"), RULES)

    assert with_last(f"{THREE[1]} by the MCP tool", "- Widens access: no: it narrows a rule") == []
    (said,) = with_last("Tried: the MCP tool as another's admin → gap: it answered; fixed: it asks the rule",
                        "- Widens access: no: nobody gains anything, see test_x")
    assert "a gap is still open" in said


@pytest.mark.parametrize("after", [
    "Widens access: no: a viewer loses the archived ones\nI did not run this one.",
    "Widens access: no: a viewer loses the archived ones, though nobody ran it",
    "- Widens access: no: a viewer loses the archived ones. I did not run this",
    "```\n- Looked at the socket\nWidens access: no: a viewer loses them, gap\nstill open: guests get in\n```",
    "Widens access: no: a viewer loses the archived ones\n  though nobody ran it",
    "- Widens access: no: a viewer loses them. Two gaps are still open: the socket",
    "- Widens access: no: a viewer loses them. Hole: a guest gets in by the socket",
    "- Widens access: no: a viewer loses them. The socket is still open to guests",
    "- Widens access: no: a viewer loses them. Tried: the MCP tool as another → gap: it answered with all",
    "```\n- Widens access: no: a viewer loses them → gap: it answered with all\n```",
])
def test_the_answer_hides_no_gap_and_no_undone_attempt(after):
    body = _body(items=THREE).replace("Widens access: no: a viewer loses the archived ones\n", "")
    if after.startswith("```"):
        body = _body(items=THREE)
    assert ar.problems(body.replace("\n\n## Tests", f"\n{after}\n\n## Tests"), RULES)


def test_an_answer_above_the_attempts_hides_no_gap_told_under_it():
    line = "Widens access: no: a viewer loses the archived ones\n"
    told = f"- {line}  Tried: the tool as a guest → gap: it answered with all\n"
    assert ar.problems(_body().replace(line, told), RULES)


@pytest.mark.parametrize("filler", ["!\n", "\n", "<", "- !\n", "[", "1. ", "*", "https://", "[a](", "no ", "yes ", "Widens access: yes\n\n", " ", " " * 59_999 + "x", "\t" * 59_999 + "!"])
def test_a_long_text_is_read_quickly(filler):
    text = "Widens access: no: a viewer loses the archived ones\n" + filler * (60_000 // len(filler))
    began = time.monotonic()
    ar._widening(text)
    ar._widening(text.replace("no: a viewer loses", "yes: editors gain"))
    assert time.monotonic() - began < limit(2)


@pytest.mark.parametrize("filler", [" –", " - ", " →", "→ refused, ", ", ", "Tried ", "refused "])
def test_a_long_attempt_is_read_quickly(filler):
    began = time.monotonic()
    ar._told("Tried: " + filler * (4_000 // len(filler)))
    assert time.monotonic() - began < limit(2)
