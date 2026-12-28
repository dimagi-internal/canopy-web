"""A pull request that adds or alters an access rule carries a review made before it merges
(scripts/access_review.py). The case behind it: a rule for who may change a shared project went live, and
only then did fresh agents find that every knowledge-base write skipped it."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from scripts import access_review as ar
from scripts.ci_local import workflow

ROOT = Path(__file__).resolve().parents[1]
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
        "agent_may_use", "_own_view_or_404", "_get_owned_or_403", "_authority")),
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
     "@r.post('/')\n@gate('agent.work')\ndef w(request): ...\n", []),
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
    ("config/settings/base.py", "", "SESSION_SETTLE_TICK_S = 1\n", []),
    ("config/settings/test.py", "", "REQUIRE_AUTH = False\n", []),
    (ar.DEPLOYED, '  - { Name: AUTH_ALLOWED_EMAIL_DOMAIN, Value: "a.org" }\n  - { Name: PORT, Value: "1" }\n',
     '  - { Name: AUTH_ALLOWED_EMAIL_DOMAIN, Value: "a.org,b.org" }\n  - { Name: PORT, Value: "2" }\n',
     ["AUTH_ALLOWED_EMAIL_DOMAIN"]),
    # Not a rule changed:
    (RULE, "from a import b\n", "from a import b, c, d as e\n", []),
    (RULE, OPEN, "# why\ndef may_read(user, thing):\n    '''Words.'''\n    return thing.owner == user\n", []),
    ("apps/things/api.py", "", "@gate('own')\ndef v(request): ...\n", []),  # a new route
    ("apps/things/api.py", "", "@gate('own')\ndef visible(request): ...\n", []),  # a view, judged by its gate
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


@pytest.mark.parametrize("alter,found", [
    (lambda t: re.sub(r"      - name: A changed access rule.*?access_review\.py\n", "", t, flags=re.S), ["pr-fast-checks", "test-backend-gate"]),
    (lambda t: t.replace("run: uv run python scripts/access_review.py", "run: uv run python scripts/access_review.py || true"),
     ["pr-fast-checks"]),
    (lambda t: t.replace("test-e2e, pr-fast-checks,", "test-e2e,"), ["test-backend-gate"]),
    (lambda t: t.replace("run: uv run python manage.py check\n", "run: uv run python manage.py check --deploy\n"), []),
])
def test_taking_the_check_out_of_ci_is_a_change(alter, found):
    text = (ROOT / ar.WORKFLOW).read_text()
    assert alter(text) != text
    assert _changed({ar.WORKFLOW: text}, {ar.WORKFLOW: alter(text)}) == [f"{ar.WORKFLOW}: CI job {j}" for j in found]


@pytest.mark.guard
def test_what_the_check_looks_for_outside_the_apps_is_there():
    """The names it knows are this repository's: a renamed setting or gate is renamed there too."""
    from apps.api.route_gates import VOCABULARY

    assert ar.WEAK_GATES <= VOCABULARY
    here = {p: ar.rules_in(p, (ROOT / p).read_text()) for p in ("config/settings/base.py", ar.DEPLOYED, ar.WORKFLOW)}
    assert {"AUTH_ALLOWED_EMAIL_DOMAIN", "AGENT_LOGIN_DOMAINS", "REQUIRE_AUTH", "MIDDLEWARE"} <= here["config/settings/base.py"].keys()
    assert "LoginRequiredMiddleware" in here["config/settings/base.py"]["MIDDLEWARE"]
    assert "AUTH_ALLOWED_EMAIL_DOMAIN" in here[ar.DEPLOYED]
    assert here[ar.WORKFLOW].keys() == {"CI job pr-fast-checks", "CI job test-backend-gate"}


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


def _body(mark: str | None = None, items: tuple[str, ...] | None = None, who: str = "a fresh agent") -> str:
    items = items if items is not None else (
        "Tried: may_read as a viewer over the list route → refused: 404 from the same rule",
        "Tried: the socket with a null owner -> refused: the connection closes with 4403",
        "Tried: the MCP tool as another workspace's admin → gap: it answered; fixed: the tool asks the rule, "
        "test_x holds it")
    return (f"What this does.\r\n\r\n## {ar.HEADING}\nFingerprint: `{mark or ar.fingerprint(RULES)}`\nReviewed by: {who}\n"
            + "\n".join(f"- {i}" for i in items) + "\n\n## Tests\n- Tried: this belongs to another section\n")


def test_a_review_of_the_rules_as_they_are_holds():
    assert ar.problems(_body(), RULES) == []


@pytest.mark.parametrize("body,said", [
    ("", "no `## Access rule review` section"),
    (_body(items=tuple(f"Tried: may_write as a viewer by way {n} → refused: 404 from the rule" for n in "one two three".split())),
     "no attempt names may_read"),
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


@pytest.mark.parametrize("change", [
    lambda b: b.replace("Fingerprint:", "**Fingerprint**:").replace("Reviewed by:", "**Reviewed by**:"),
    lambda b: b.replace("- Tried:", "1. **Tried**:"),
    lambda b: b.replace("- Tried:", "- [x] Tried:"),
    lambda b: b.replace("- Tried:", "  - Tried:"),
    lambda b: b.replace("Fingerprint:", "- Fingerprint:").replace("Reviewed by:", "- Reviewed by:"),
    lambda b: b.replace("- Tried:", "### Attempts\n\n- Tried:", 1),
    lambda b: b.replace("refused: 404", "refused (404): not found"),
    lambda b: b.replace("test_x holds it", "test_x holds it\n  - and the socket the same"),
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
        "refused: would be refused by may_read I think", "refused: ................")),
    *((w, True) for w in (
        "refused: 403, and the request stays pending", "refused: the write is not run and the row is as before",
        "gap: it answered; fixed in 1a2b3c4, test_x holds it", "gap: it answered. Fixed by asking the rule in the tool (test_x)",
        "gap (fixed): it answered; an empty role now grants nothing, test_x", "refused: expected 403, got 403 as before")),
])
def test_what_came_back_is_a_result(came_back, ok):
    more = tuple(f"Tried: may_read as a viewer by way {n} → refused: 404 from the rule" for n in "one two three".split())
    body = _body(items=(f"Tried: the tool as another workspace's admin → {came_back}", *more))
    assert (ar.problems(body, RULES) == []) is ok


@pytest.mark.parametrize("who", ["<name>", "self", "I did", "not yet", "the same agent", "Claude (author of this PR)", "the PR author",
                                 "TBC", "???", "[name]", "unknown", "awaiting a reviewer"])
def test_a_reviewer_is_named(who):
    assert ar.problems(_body(who=who), RULES)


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


def _ci(monkeypatch, tmp_path, head: str, body: str | None, event_body: str = "", name: str = "pull_request") -> int:
    """`body`: what GitHub answers now; None when it does not answer."""
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    (bin_ / "gh").write_text("#!/bin/sh\nexit 1\n" if body is None else
                             f"#!/bin/sh\ncat '{tmp_path / 'answer.json'}'\n")
    (bin_ / "gh").chmod(0o755)
    (tmp_path / "answer.json").write_text(json.dumps({"body": body}))
    (tmp_path / "event.json").write_text(json.dumps(
        {"pull_request": {"number": 7, "body": event_body, "head": {"sha": head}}}))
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
    assert "Fingerprint: " in out and "gh run rerun 4242 --failed" in out and "fresh agent" in out


def test_the_review_it_asks_for_lets_it_through(repo, monkeypatch, tmp_path, capsys):
    head = repo()
    _ci(monkeypatch, tmp_path, head, "")
    mark = re.search(r"^Fingerprint: (\w+)", capsys.readouterr().out, re.M)[1]
    # Added after the run began: the event still has the old text.
    assert _ci(monkeypatch, tmp_path, head, _body(mark)) == 0
    # GitHub does not answer: the event's text decides, never a pass.
    assert _ci(monkeypatch, tmp_path, head, None, event_body=_body(mark)) == 0
    assert _ci(monkeypatch, tmp_path, head, None) == 1


def test_an_ordinary_pull_request_is_not_asked(repo, monkeypatch, tmp_path):
    assert _ci(monkeypatch, tmp_path, repo("apps/things/services.py", "def total(): return 1\n"), "") == 0


@pytest.mark.parametrize("event", ["merge_group", "push", "schedule", "workflow_dispatch"])
def test_it_passes_where_there_is_no_pull_request(repo, monkeypatch, tmp_path, event):
    assert _ci(monkeypatch, tmp_path, repo(), None, name=event) == 0


def test_the_required_check_waits_for_it():
    """`Backend tests` is what the ruleset requires, and it needs the job this runs in."""
    jobs = workflow()
    (step,) = [s for s in jobs["pr-fast-checks"]["steps"] if "scripts/access_review.py" in str(s.get("run", ""))]
    assert step["if"] == "always()"  # said beside whatever else fails, not after it is fixed
    assert "GH_TOKEN" in step["env"]
    assert "pr-fast-checks" in jobs["test-backend-gate"]["needs"]
    checkout = jobs["pr-fast-checks"]["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0  # it compares with where the branch left main
