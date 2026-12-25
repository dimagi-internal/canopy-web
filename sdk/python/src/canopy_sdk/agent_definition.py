"""A stored agent's definition: the git repository canopy hosts for an agent with no GitHub repo.

A repo agent's definition is its GitHub repository. A STORED agent's is a git repository
canopy-web hosts and is the only writer of: each revision is a commit, a draft is
published by a person who administers the agent, and people and runners clone and fetch
it read-only from ``git_url(base, workspace, slug)`` with a canopy token.

This module is the part both sides must compute identically, so it lives here once:

* ``manifest_root(files)`` — a revision's manifest root: the sha256 of its canonical
  manifest. canopy-web reports it with every revision; a client checks a tree against it.
* ``check_tree(files, slug=...)`` — the file policy. canopy-web enforces it on every
  commit it writes; the CLI asks it first so a person hears the refusal before uploading.
* ``git_url`` / ``is_git_url`` — where a stored agent's repository is, and whether a
  clone's origin is one (the canopy CLI's fleet updater fetches those with a token header).

Standard library only. Contract: canopy-web ``docs/architecture/stored-agents.md``.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

#: The most files one revision may hold.
MAX_FILES = 10_000
#: The largest one file may be, in bytes.
MAX_FILE_BYTES = 10 * 1024 * 1024
#: The largest a whole revision may be, in bytes.
MAX_TREE_BYTES = 100 * 1024 * 1024
#: The longest a path may be, in characters.
MAX_PATH_CHARS = 200

#: The paths a person or an agent may write: any path a repository may hold (scripts, tests,
#: hooks, subagents, commands, MCP servers, lockfiles, images), less the generated ones and
#: what ``path_problem`` refuses. Shown to people as the policy.
EDITABLE_GLOBS: tuple[str, ...] = ("**",)

#: The paths canopy writes itself, on every publish. Refused as edits.
GENERATED_GLOBS: tuple[str, ...] = (".claude-plugin/marketplace.json", "bin/<slug>-email")

#: The paths an agent writes and canopy completes: canopy sets its own keys (the plugin's
#: name and version, the agent's ``CANOPY_AGENT``, its addresses in ``config/agent.json``) and leaves the rest as written.
MERGED_GLOBS: tuple[str, ...] = (".claude-plugin/plugin.json", ".claude/settings.json", ".gitignore",
                                 "config/agent.json")

#: Claude Code settings files in a definition: each is held to ``settings_problem``.
SETTINGS_PATHS = frozenset({".claude/settings.json", ".claude/settings.local.json"})
#: Files that must be a JSON object, because canopy reads or completes them.
_JSON_OBJECT_PATHS = SETTINGS_PATHS | {".claude-plugin/plugin.json", "config/agent.json"}

#: Characters HFS+ ignores in a name, so ``.g<one of these>it`` opens ``.git`` there.
_IGNORABLE = dict.fromkeys([*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF])


def generated_paths(slug: str) -> frozenset[str]:
    """The exact paths canopy alone writes for agent ``slug``."""
    return frozenset({".claude-plugin/marketplace.json", f"bin/{slug}-email"})


def merged_paths() -> frozenset[str]:
    """The paths an agent writes and canopy completes (``MERGED_GLOBS``)."""
    return frozenset(MERGED_GLOBS)


def _names_git_dir(segment: str) -> bool:
    """Does ``segment`` open ``.git`` on some filesystem (case, trailing dots and spaces,
    an alternate stream, NTFS's short name, the characters HFS+ ignores)?"""
    plain = segment.translate(_IGNORABLE).split(":", 1)[0].rstrip(". ").lower()
    return plain in (".git", "git~1")


def path_problem(path: str) -> str | None:
    """Why ``path`` is not a well-formed repo-relative path, or None."""
    if not isinstance(path, str) or not path:
        return "empty path"
    if len(path) > MAX_PATH_CHARS:
        return f"longer than {MAX_PATH_CHARS} characters"
    if "\x00" in path:
        return "contains NUL"
    if "\\" in path:
        return "contains a backslash"
    if path.startswith("/"):
        return "absolute path"
    if any(ord(c) < 32 or 0x7F <= ord(c) < 0xA0 or 0xD800 <= ord(c) < 0xE000 for c in path):
        return "contains a control character"
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return "empty, '.' or '..' segment"
    if any(_names_git_dir(p) for p in parts):
        return "inside .git/"
    return None


def editable(path: str) -> bool:
    """May a person or an agent write ``path``? (The paths canopy generates are not, and
    depend on the slug: ``generated_paths``.)"""
    return path_problem(path) is None and path != ".gitmodules" and path != ".claude-plugin/marketplace.json"


def settings_problem(settings: Mapping[str, Any], *, slug: str) -> str | None:
    """Why a Claude Code settings file may not be in a definition, or None. An agent
    declares its own hooks and permissions; it may not switch off canopy's rails: every
    hook at once, the canopy plugin, or the variables canopy's hooks read."""
    if settings.get("disableAllHooks"):
        return "disableAllHooks would turn off canopy's own hooks"
    plugins = settings.get("enabledPlugins")
    if plugins is not None and not isinstance(plugins, Mapping):
        return "enabledPlugins is not an object"
    if any(str(name).split("@", 1)[0] == "canopy" and on is not True for name, on in (plugins or {}).items()):
        return "it disables the canopy plugin, which holds the agent's rails"
    env = settings.get("env")
    if env is not None and not isinstance(env, Mapping):
        return "env is not an object"
    for name, value in (env or {}).items():
        if str(name).upper().startswith("CANOPY_") and not (name == "CANOPY_AGENT" and value == slug):
            return f"env sets {name}: canopy sets the CANOPY_ variables itself"
    return None


# --- secret shapes --------------------------------------------------------
# The shaped secrets canopy-web's transcript scrubber knows (`apps/common/redact.py`),
# kept here as detectors: a definition is code every runner of the agent reads, so a
# value of this shape in it is refused, never stored. A test in canopy-web keeps the
# two lists agreeing. Every repeat that can fail after matching is bounded, so a
# file at the size cap is searched in time linear in its length.

SECRET_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,512}\.[A-Za-z0-9_-]{8,8192}\.[A-Za-z0-9_-]{8,}\b")),
    ("api-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("canopy-token", re.compile(r"\b(?:cpat|cdt|ccon|cct|crt|chk|hcpat|hcprt|cact)_[A-Za-z0-9_-]{20,}")),
    ("sealed-secret", re.compile(r"\bzks1[.:][A-Za-z0-9_.:+/=-]{16,}")),
    ("google-token", re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}")),
    ("url-credential", re.compile(r"\b[a-z][a-z0-9+.-]{0,30}://[^\s/:@<>{}$]{1,256}:[^\s/@<>{}$]{3,1024}@")),
    ("basic-auth", re.compile(r"\b[Aa]uthorization\b\s*[:=]\s*[Bb]asic\s+[A-Za-z0-9+/=]{8,}")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("github-token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("bearer", re.compile(r"\b[Aa]uthorization\b\s*[:=]\s*[Bb]earer\s+[A-Za-z0-9._~+/=-]{20,}")),
)

#: `NAME = value` for a secret-sounding NAME, with a literal value. A placeholder
#: (`$VAR`, `<token>`, `{{x}}`, `...`, `your-…`, `xxx…`) is not a value.
_ASSIGNMENT = re.compile(
    r"(?:SECRET|TOKEN|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE[_-]?KEY|ACCESS[_-]?KEY)[A-Za-z0-9_]{0,64}"
    r"\s{0,64}[:=]\s{0,64}(['\"]?)([^\s'\"]{12,})\1",
    re.IGNORECASE,
)
#: An unquoted value that is code, not a literal: a call or an index (`token = make(1)`,
#: `argv[2]`), or a regular expression (`TOKEN = /[A-Z0-9]+/`).
_EXPRESSION = re.compile(r"^(?:/|[A-Za-z_$][\w$.]*[(\[])")
_PLACEHOLDER = re.compile(r"^(?:[$<{(\[*.]|your|my-|xxx|example|placeholder|redacted|changeme|‹)", re.IGNORECASE)


#: What a match of each shape must contain, lower-cased: a substring test is far cheaper
#: than a regex search, and most files hold none of these.
_LITERALS: dict[str, tuple[str, ...]] = {
    "private-key": ("-----begin ",), "jwt": ("eyj",), "api-key": ("sk-",),
    "canopy-token": ("cpat_", "cdt_", "ccon_", "cct_", "crt_", "chk_", "hcprt_", "cact_"),
    "sealed-secret": ("zks1",), "google-token": ("ya29.",), "url-credential": ("://",),
    "basic-auth": ("authorization",), "github-token": ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"),
    "aws-key": ("akia", "asia"), "google-key": ("aiza",), "slack-token": ("xox",), "bearer": ("authorization",),
}
_ASSIGNMENT_WORDS = ("secret", "token", "password", "passwd", "api", "private", "access")


def secret_kinds(text: str) -> list[str]:
    """The kinds of secret-shaped strings in ``text`` (empty when none). Text with a NUL
    is a binary file's: it is searched for the shaped secrets only, since ``NAME=value``
    there is noise."""
    lower = text.lower()
    found = [kind for kind, pattern in SECRET_SHAPES
             if any(word in lower for word in _LITERALS[kind]) and pattern.search(text)]
    assignable = "\x00" not in text and any(word in lower for word in _ASSIGNMENT_WORDS)
    for m in _ASSIGNMENT.finditer(text) if assignable else ():
        value = m.group(2)
        if not m.group(1) and _EXPRESSION.match(value):
            continue
        # A value with no digit is a word, not a credential (`TOKEN: required`).
        if not _PLACEHOLDER.match(value) and re.search(r"\d", value) and re.search(r"[A-Za-z]", value):
            found.append("secret-assignment")
            break
    return sorted(set(found))


# --- the policy over a whole tree -----------------------------------------


@dataclass(frozen=True)
class Problem:
    """One reason a tree is refused: ``path`` ("" for the whole tree), a stable ``code``
    and words for a person."""

    path: str
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "code": self.code, "message": self.message}


def _content_bytes(content: Any) -> bytes:
    if isinstance(content, bytes):
        return content
    if isinstance(content, bytearray | memoryview):
        return bytes(content)
    if isinstance(content, str):
        return content.encode("utf-8")
    raise TypeError("content must be bytes or str")


def _entries(files: Iterable[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]]):
    if isinstance(files, Mapping):
        for path, f in files.items():
            yield {"path": path, **dict(f)}
    else:
        for f in files:
            yield dict(f)


def _json_problem(path: str, data: bytes, slug: str) -> Problem | None:
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return Problem(path, "not_json", "not valid JSON")
    if not isinstance(value, dict):
        return Problem(path, "not_json", "not a JSON object")
    if path in SETTINGS_PATHS:
        why = settings_problem(value, slug=slug)
        if why is not None:
            return Problem(path, "guard_rails", why)
    return None


def check_tree(files: Iterable[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]], *, slug: str,
               allow_generated: bool = False, scanned: Container[str] = ()) -> list[Problem]:
    """Every reason ``files`` may not be a stored agent's tree; empty when it may.

    ``files`` is a list of ``{"path", "content" (bytes or str), "executable"?, "symlink"?}``
    or a ``{path: {...}}`` mapping. ``allow_generated`` is canopy-web's check of a whole
    revision, which holds the files it generated; a person's or an agent's edit is checked
    without it, so a generated path in it is refused (``server_generated``). ``scanned``:
    paths whose exact bytes already passed the secret scan, which is not run on them again.

    Any file a repository may hold is allowed, executable or binary. Refused: a path that
    leaves the tree or enters ``.git/``, a symbolic link or submodule, a file canopy
    generates, a settings file that switches off canopy's rails (``settings_problem``), a
    secret-shaped string, and anything over the caps.

    Codes: ``bad_path``, ``not_editable``, ``server_generated``, ``symlink``,
    ``duplicate``, ``path_conflict``, ``not_json``, ``guard_rails``, ``not_bytes``,
    ``too_large``, ``too_many_files``, ``tree_too_large``, ``secret``.
    """
    problems: list[Problem] = []
    generated = generated_paths(slug)
    seen: set[str] = set()
    total = 0
    count = 0
    for f in _entries(files):
        path = f.get("path")
        count += 1
        why = path_problem(path)
        if why is not None:
            problems.append(Problem(str(path or ""), "bad_path", f"not a valid path: {why}"))
            continue
        if path in seen:
            problems.append(Problem(path, "duplicate", "listed more than once"))
            continue
        seen.add(path)
        if f.get("symlink"):
            problems.append(Problem(path, "symlink", "a symbolic link; a stored agent holds files only"))
            continue
        if path in generated:
            if not allow_generated:
                problems.append(Problem(path, "server_generated",
                                        "canopy writes this file itself on every publish"))
                continue
        elif not editable(path):
            problems.append(Problem(path, "not_editable", "not a path a stored agent may hold"))
            continue
        try:
            data = _content_bytes(f.get("content", b""))
        except TypeError:
            problems.append(Problem(path, "not_bytes", "content is neither text nor bytes"))
            continue
        total += len(data)
        if len(data) > MAX_FILE_BYTES:
            problems.append(Problem(path, "too_large", f"larger than {MAX_FILE_BYTES // (1024 * 1024)} MB"))
            continue
        if path in _JSON_OBJECT_PATHS:
            problem = _json_problem(path, data, slug)
            if problem is not None:
                problems.append(problem)
                continue
        kinds = [] if path in scanned else secret_kinds(data.decode("utf-8", errors="replace"))
        if kinds:
            problems.append(Problem(path, "secret", f"looks like it holds a secret ({', '.join(kinds)}); "
                                    "secrets go in the agent's vault, never its definition"))
    for path in sorted(seen):
        parts = path.split("/")
        above = next((p for p in ("/".join(parts[:i]) for i in range(1, len(parts))) if p in seen), None)
        if above is not None:
            problems.append(Problem(path, "path_conflict", f"{above} is a file, so nothing can be inside it"))
    if count > MAX_FILES:
        problems.append(Problem("", "too_many_files", f"more than {MAX_FILES} files"))
    if total > MAX_TREE_BYTES:
        problems.append(Problem("", "tree_too_large", f"larger than {MAX_TREE_BYTES // (1024 * 1024)} MB in all"))
    return problems


# --- the manifest ---------------------------------------------------------


def sha256_hex(content: bytes | str) -> str:
    return hashlib.sha256(_content_bytes(content)).hexdigest()


def manifest_entry(path: str, content: bytes | str, executable: bool = False) -> dict[str, Any]:
    """One file's line in the manifest."""
    data = _content_bytes(content)
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
            "executable": bool(executable)}


def canonical_manifest(files: Iterable[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]]) -> bytes:
    """The canonical manifest: ``[{"path","sha256","size","executable"}]`` sorted by path,
    as compact JSON with sorted keys. Each entry carries those four fields only."""
    rows = [{"path": e["path"], "sha256": e["sha256"], "size": int(e["size"]),
             "executable": bool(e.get("executable", False))} for e in _entries(files)]
    rows.sort(key=lambda r: r["path"])
    return json.dumps(rows, sort_keys=True, separators=(",", ":")).encode("utf-8")


def manifest_root(files: Iterable[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]]) -> str:
    """The sha256 (hex) of ``canonical_manifest(files)``: a revision's identity.

    ``files`` is the manifest entries (``path``, ``sha256``, ``size``, ``executable``), or
    canopy-web's stored tree ``{path: {"sha256", "size", "executable"}}``."""
    return hashlib.sha256(canonical_manifest(files)).hexdigest()


def manifest_root_of_files(files: Iterable[Mapping[str, Any]]) -> str:
    """``manifest_root`` of files given with their content (``path``, ``content``,
    ``executable``) — e.g. an extracted archive."""
    return manifest_root([manifest_entry(f["path"], f["content"], bool(f.get("executable")))
                          for f in files])


def git_url(base_url: str, workspace: str, slug: str) -> str:
    """The address of a stored agent's repository: ``<base>/git/<workspace>/<slug>.git``."""
    return f"{base_url.rstrip('/')}/git/{workspace}/{slug}.git"


def is_git_url(url: str, base_url: str) -> bool:
    """Is ``url`` a stored agent's repository on the canopy at ``base_url``?"""
    url = (url or "").strip().rstrip("/")
    base = (base_url or "").strip().rstrip("/")
    if not base or not url.startswith(f"{base}/git/") or not url.endswith(".git"):
        return False
    parts = url[len(base) + len("/git/"):].split("/")
    return len(parts) == 2 and all(parts) and parts[1] != ".git"


def policy() -> dict[str, Any]:
    """The policy as data, for a person reading it (canopy-web's ``GET …/definition``)."""
    return {
        "max_files": MAX_FILES,
        "max_file_bytes": MAX_FILE_BYTES,
        "max_tree_bytes": MAX_TREE_BYTES,
        "editable": list(EDITABLE_GLOBS),
        "generated": list(GENERATED_GLOBS),
        "merged": list(MERGED_GLOBS),
    }


__all__ = [
    "EDITABLE_GLOBS", "GENERATED_GLOBS", "MAX_FILES", "MAX_FILE_BYTES", "MAX_TREE_BYTES", "MERGED_GLOBS",
    "Problem",
    "SECRET_SHAPES", "canonical_manifest", "check_tree", "editable", "generated_paths",
    "git_url", "is_git_url", "manifest_entry", "manifest_root", "manifest_root_of_files",
    "merged_paths", "path_problem", "policy", "secret_kinds", "settings_problem", "sha256_hex",
]
