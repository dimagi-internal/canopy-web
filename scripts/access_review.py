"""A pull request that adds or alters an access rule carries an adversarial review made before it merges.

    uv run python scripts/access_review.py                 # what this branch changed, and the section to fill in
    uv run python scripts/access_review.py --history 200   # which of the last 200 merged changes it would stop

CI runs it on every pull request (`PR fast checks`, which the required `Backend tests` waits for). In the
merge queue, on a push and on a schedule it passes: the pull request had to pass to get there.

What is an access rule is declared below: RULE_FILES, every `access.py` and `gates.py` under apps/, any function
there named `may_…` (the name this code gives the question "may this person do that"), and the `@gate` of a route
that already exists. Only code counts: a comment, a docstring or a moved line is no change. So a new rule in a
new file is caught by its name: call it `may_…`, or list its file.

The review is a section of the pull request's text that carries a fingerprint of the changed rules as they are
now. Change a rule again and the fingerprint moves, so a review of an earlier version does not count; a rebase
or a change elsewhere leaves it alone.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVERYTHING = None
#: Path -> the names in it that are access rules, or EVERYTHING: the file is nothing else.
RULE_FILES: dict[str, tuple[str, ...] | None] = {
    # Workspaces: who is a member, what a role may do, what a request reaches.
    "apps/workspaces/permissions.py": EVERYTHING,
    "apps/workspaces/role_cap.py": EVERYTHING,
    "apps/workspaces/guests.py": EVERYTHING,
    "apps/workspaces/teams.py": EVERYTHING,
    "apps/workspaces/login_gate.py": EVERYTHING,
    "apps/workspaces/services.py": (
        "ensure_member", "_direct_slugs", "inherited_roles", "_inherited_roles_of", "inherited_owner_slugs",
        "user_workspace_slugs", "is_member", "_inherited_role", "membership", "_uncapped_membership",
        "member_roles", "member_roles_of", "_raw_roles_of", "member_role", "guest_scope", "guest_app_roles",
        "has_role_at_least", "pinned_read_scope", "read_scope", "write_scope", "tree_scope", "member_scope",
        "_site_outsider", "request_workspace_slugs", "request_write_slugs", "request_member_slugs",
        "request_workspace_slugs_at_least", "set_member_role", "add_tree_member", "_grant"),
    # Agents: who may use, change or run one.
    "apps/agents/grants.py": EVERYTHING,
    "apps/agents/roles.py": EVERYTHING,
    "apps/agents/roleadmin.py": EVERYTHING,
    "apps/agents/member_access.py": EVERYTHING,
    "apps/agents/member_roles.py": EVERYTHING,
    "apps/agents/project_members.py": EVERYTHING,
    "apps/agents/specialties.py": EVERYTHING,
    "apps/agents/specialty_sharing.py": EVERYTHING,
    "apps/agents/turn_context.py": EVERYTHING,
    "apps/agents/published_profiles.py": EVERYTHING,
    "apps/agents/holding.py": EVERYTHING,
    "apps/agents/vault_gates.py": EVERYTHING,
    "apps/agents/credentials/vault_members.py": EVERYTHING,
    "apps/agents/services/projects.py": ("project_read_q", "task_read_q", "shared_with_q"),
    # Sessions, turns and what a login or a token may reach.
    "apps/canopy_sessions/page_access.py": EVERYTHING,
    "apps/harness/turn_access.py": EVERYTHING,
    "apps/harness/turn_queries.py": ("visible_sessions", "visible_turns_qs"),
    "apps/harness/runner_queries.py": ("runner_read_q",),
    "apps/harness/turn_gates.py": EVERYTHING,
    "apps/harness/act_as.py": EVERYTHING,
    "apps/harness/acting_person.py": EVERYTHING,
    "apps/harness/fleet_admins.py": EVERYTHING,
    "apps/harness/runner_auth.py": EVERYTHING,
    "apps/passkeys/stepup.py": EVERYTHING,
    "apps/common/mfa_enforcement.py": EVERYTHING,
    "apps/common/admin_access.py": EVERYTHING,
    "apps/api/tenancy.py": EVERYTHING,
    # What an anonymous visitor reaches.
    "apps/common/middleware.py": EVERYTHING,
    # Apps, and who learns from what.
    "apps/workspace_apps/scope.py": EVERYTHING,
    "apps/brain/consent.py": EVERYTHING,
    "apps/brain/eligibility.py": EVERYTHING,
    "apps/brain/readers.py": EVERYTHING,
    "apps/contacts/viewers.py": EVERYTHING,
    # This check: what it covers, and what it asks for.
    "scripts/access_review.py": EVERYTHING,
}
#: A file of this name anywhere under apps/ is access rules and nothing else.
RULE_FILE_NAMES = ("access.py", "gates.py")
MAY = re.compile(r"^_?may(_\w+)?$")
#: Worth parsing: a file nobody listed holds no rule without one of these.
MIGHT_HOLD_ONE = re.compile(r"def _?may\b|def _?may_|@gate\(")
HEADING = "Access rule review"
#: How many ways round the rule a review tried, at least.
ATTEMPTS = 3
OUTCOMES = ("refused", "gap")


# ── what changed ────────────────────────────────────────────────────────────────


def _without_words(tree: ast.Module) -> ast.Module:
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and ast.get_docstring(n) is not None:
            n.body = n.body[1:] or [ast.Pass()]
    return tree


def _gate(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    """A route's `@gate`: who may call it, and whether a browser steps up. What kind of write it is says nothing
    about who."""
    for d in node.decorator_list:
        if isinstance(d, ast.Call) and getattr(d.func, "id", getattr(d.func, "attr", "")) == "gate":
            steps = any(k.arg == "step_up" and getattr(k.value, "value", None) is True for k in d.keywords)
            return f"{sorted(ast.unparse(a) for a in d.args)} step_up={steps}"
    return None


def rules_in(path: str, source: str) -> dict[str, str]:
    """name -> code of every access rule in one file, a route's gate as `@gate of <view>`."""
    listed = is_rule_file(path)
    names = RULE_FILES.get(path, EVERYTHING)
    found: dict[str, str] = {}

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                gate = _gate(node)
                if gate:
                    found[f"@gate of {prefix}{node.name}"] = gate
                if MAY.match(node.name) or (listed and (names is EVERYTHING or node.name in names)):
                    found[prefix + node.name] = ast.unparse(node)
            elif isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")
                if listed and names is EVERYTHING:
                    rest = [n for n in node.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
                    found[f"class {prefix}{node.name}"] = "\n".join(
                        [ast.unparse(b) for b in node.bases] + [ast.unparse(n) for n in rest if not _is_words(n)])
            elif listed and names is EVERYTHING and not _is_words(node) \
                    and not isinstance(node, (ast.Import, ast.ImportFrom)):
                targets = getattr(node, "targets", None) or [getattr(node, "target", None)]
                name = ast.unparse(targets[0]) if targets[0] is not None else type(node).__name__.lower()
                found[prefix + name] = found.get(prefix + name, "") + ast.unparse(node)

    if listed or MIGHT_HOLD_ONE.search(source):
        visit(_without_words(ast.parse(source)).body, "")
    return found


def _is_words(node: ast.stmt) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)


def _app_code(path: str) -> bool:
    parts = path.split("/")
    return (parts[0] == "apps" and path.endswith(".py") and not {"tests", "migrations", "management"} & set(parts)
            and not parts[-1].startswith("test_"))


def is_rule_file(path: str) -> bool:
    return path in RULE_FILES or (_app_code(path) and path.rpartition("/")[2] in RULE_FILE_NAMES)


def looked_at(path: str) -> bool:
    return is_rule_file(path) or _app_code(path)


def changed(files: list[str], before: Callable[[str], str], after: Callable[[str], str]) -> dict[str, str]:
    """`path: rule` -> its code now ("" once gone), for every access rule these files add, alter or remove."""
    now: dict[tuple[str, str], str] = {}
    gone: dict[tuple[str, str], str] = {}  # its code before
    new: set[tuple[str, str]] = set()
    for path in sorted({f for f in files if looked_at(f)}):
        old, here = rules_in(path, before(path)), rules_in(path, after(path))
        for name in old.keys() | here.keys():
            if old.get(name) == here.get(name):
                continue
            if name.startswith("@gate of ") and not (name in old and name in here):
                continue  # a new route's own gate moves no rule (tests/test_every_route_declares_its_gate.py)
            if name not in here:
                gone[path, name] = old[name]
                continue
            now[path, name] = here[name]
            if name not in old:
                new.add((path, name))
    # A rule that only moved to another file is no change to it.
    for (path, name), code in list(gone.items()):
        for to in sorted(new):
            if to[1] == name and now.get(to) == code:
                del now[to], gone[path, name]
                break
    return {f"{path}: {name}": code for (path, name), code in sorted({**now, **dict.fromkeys(gone, "")}.items())}


def fingerprint(rules: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(rules.items())).encode()).hexdigest()[:12]


# ── git ─────────────────────────────────────────────────────────────────────────


def _git(*args: str, ok_missing: bool = False) -> str:
    out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    if out.returncode and not ok_missing:
        raise SystemExit(f"git {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout if not out.returncode else ""


def between(base: str, head: str) -> dict[str, str]:
    files = _git("diff", "--name-only", "--no-renames", base, head).splitlines()
    return changed(files, lambda p: _git("show", f"{base}:{p}", ok_missing=True),
                   lambda p: _git("show", f"{head}:{p}", ok_missing=True))


def compare(base: str, head: str) -> dict[str, str]:
    """What `head` changed since it left `base`."""
    return between(_git("merge-base", base, head).strip(), head)


# ── the review ──────────────────────────────────────────────────────────────────


def section(body: str) -> str | None:
    """The review's part of the pull request's text, up to the next heading."""
    text = re.sub(r"<!--.*?-->", "", body.replace("\r\n", "\n"), flags=re.S)
    found = re.search(rf"^#+\s*{HEADING}\s*$(.*?)(?=^#+\s|\Z)", text, re.M | re.S | re.I)
    return found[1] if found else None


def _said(text: str, least: int) -> bool:
    """Filled in, not the template's `<…>`."""
    text = text.strip(" `*_.\n")
    return len(text) >= least and not re.match(r"<[^>]*>$", text)


def problems(body: str, rules: dict[str, str]) -> list[str]:
    """What is missing from the review; nothing when it holds."""
    if not rules:
        return []
    text = section(body)
    if text is None:
        return [f"the pull request's text has no `## {HEADING}` section"]
    out = []
    mark = fingerprint(rules)
    given = re.search(r"^\W*Fingerprint:\W*([0-9a-f]+)", text, re.M | re.I)
    if given is None:
        out.append(f"the review names no `Fingerprint:`. The rules as they are now: {mark}")
    elif given[1] != mark:
        out.append(f"the review is of an earlier version: it names {given[1]}, and the rules are now "
                   f"{mark}. Try them again as they are now, then name that")
    who = re.search(r"^\W*Reviewed by:(.*)$", text, re.M | re.I)
    if who is None or not _said(who[1], 3):
        out.append("`Reviewed by:` does not say who tried to get round the rule")
    tried: set[str] = set()
    for item in re.split(r"^\s*[-*]\s+(?=\W*Tried:)", text, flags=re.M | re.I)[1:]:
        line = " ".join(item.split("\n\n")[0].split())
        parts = re.match(r"\W*Tried:(.+?)(?:→|->)\W*(\w+)\W*:(.+)$", line, re.I)
        if parts is None or parts[2].lower() not in OUTCOMES or not _said(parts[1], 15) or not _said(parts[3], 10):
            out.append(f"this line is not `- Tried: <what> → refused: <what came back>` (or `→ gap: …`): {line[:120]}")
        elif parts[2].lower() == "gap" and not re.search(r"\b(fixed|closed)\b", parts[3], re.I):
            out.append(f"a gap is still open: say how it was fixed (`→ gap: …; fixed: …`): {line[:120]}")
        else:
            tried.add(re.sub(r"\W+", " ", parts[1]).strip().lower())
    if len(tried) < ATTEMPTS:
        out.append(f"it lists {len(tried)} way(s) tried to get round the rule; "
                   f"at least {ATTEMPTS} different ones are needed")
    return out


def template(rules: dict[str, str]) -> str:
    return "\n".join((
        f"## {HEADING}", f"Fingerprint: {fingerprint(rules)}",
        "Reviewed by: <a fresh agent that did not write the change>",
        *["- Tried: <one way round the rule, as whom> → refused: <what came back>"] * (ATTEMPTS - 1),
        "- Tried: <another> → gap: <what came back>; fixed: <how, and the test that holds it>"))


def how(rules: dict[str, str], again: str = "") -> str:
    return f"""
What to do, before this merges:
  1. Have a fresh agent, one that did not write the change, try to get round the rules listed above on this
     branch: every other route, tool or socket that writes or reads the same thing; an empty, null or missing
     value; a person with the next role down; an agent acting for someone who may not; a row in another
     workspace. It tries them against the code (a test or a local server), never production.
  2. Fix what it finds, with a test for each gap. That moves the fingerprint: run this script again.
  3. Put this in the pull request's text, filled in, at least {ATTEMPTS} different attempts. This repo is public:
     name the kind of gap, never a working exploit or a person.

{template(rules)}

  4. {again or "Push. `--body <file>` checks the text first."}
"""


# ── CI ──────────────────────────────────────────────────────────────────────────


def _body_now(event: dict) -> str:
    """The pull request's text as it is now: a job run again gets the text of the first run in its event."""
    number, repo = event["pull_request"]["number"], os.environ.get("GITHUB_REPOSITORY", "")
    try:
        out = subprocess.run(["gh", "api", f"repos/{repo}/pulls/{number}"], capture_output=True, text=True,
                             encoding="utf-8", timeout=30, check=True).stdout
        body = json.loads(out)["body"] or ""
        print("Read the pull request's text from GitHub.")
        return body
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        print(f"::warning::GitHub did not give the pull request's text ({type(exc).__name__}); using the text from "
              "when this run began. If you have edited it since, push again.")
        return event["pull_request"].get("body") or ""


def _report(rules: dict[str, str]) -> None:
    print(f"This change adds or alters {len(rules)} access rule(s) (fingerprint {fingerprint(rules)}):")
    for name, code in rules.items():
        print(f"  {name}{'' if code else ' (removed)'}")


def in_ci(event: dict) -> int:
    rules = compare("HEAD^1", event["pull_request"]["head"]["sha"])
    if not rules:
        print("No access rule is added or altered.")
        return 0
    _report(rules)
    wrong = problems(_body_now(event), rules)
    if not wrong:
        print("The review made before the merge is of these rules as they are now.")
        return 0
    print("::error::This pull request changes an access rule and carries no adversarial review of it as it is now.")
    print("\n".join(f"  - {w}" for w in wrong))
    run = os.environ.get("GITHUB_RUN_ID", "<this run>")
    print(how(rules, f"Then `gh run rerun {run} --failed` (it reads the new text), or push."))
    return 1


def history(n: int, ref: str) -> int:
    commits = _git("log", "--first-parent", f"-{n}", "--format=%h %s", ref).splitlines()
    stopped = 0
    for line in commits:
        sha, _, title = line.partition(" ")
        rules = between(f"{sha}^", sha)
        if rules:
            stopped += 1
            print(f"{sha} {title}\n    " + "\n    ".join(rules))
    print(f"{stopped} of {len(commits)} would have needed a review")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--body", type=Path, help="a file with the pull request's text, to check before pushing")
    parser.add_argument("--history", type=int, metavar="N", help="which of the last N changes on --base it would stop")
    args = parser.parse_args(argv)
    if args.history:
        return history(args.history, args.base)
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    if event == "pull_request":
        return in_ci(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")))
    if event:
        print(f"Nothing to check on {event}: the pull request passed this before it could get here.")
        return 0
    rules = compare(args.base, "HEAD")
    if not rules:
        print("No access rule is added or altered (committed work only).")
        return 0
    _report(rules)
    if args.body is None:
        print(how(rules))
        return 0
    wrong = problems(args.body.read_text(encoding="utf-8"), rules)
    print("\n".join(f"  - {w}" for w in wrong) or "The review holds.")
    return bool(wrong)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
