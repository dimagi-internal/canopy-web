"""What the Claude Code sessions on this box spent — per session, per UTC day.

Both runners run this over `~/.claude/projects/*/*.jsonl` and post the result to
canopy-web (`POST /runners/{id}/usage`). It reads only usage and a little identity
— the session's working directory, its repo, when it ran — never shipping content.
canopy-web keeps the usage of the sessions it already has and drops the rest. Scoped to the repos canopy-web names for the box
(`GET /runners/{id}/usage-scope`: its declared projects and the agents it serves),
so nothing else on the machine is read past its first records. A cloud box also names
the folder it runs canopy's own sessions in (`work`): those are named after the session,
not a repo, and every one of them is canopy's, so all are reported.

Subagents count: a session's report includes the transcripts of the subagents it
ran (`subagent_transcripts`), which Claude Code keeps in their own files.

Incremental by file: `scan` takes and returns `seen` ({path: [mtime, size]}), and
a file that did not change is not read again. A report for a session carries its
WHOLE history (every day), so the server simply replaces what it had.
"""
from __future__ import annotations

import io
import json
import time
from pathlib import Path

from .files import is_plain, open_plain
from .paths import parse_emdash_worktree
from .rows import record_usage

#: How far into a transcript to look for its working directory.
_CWD_PROBE_LINES = 50
#: How long one scan may read. The runner's loop waits for it, so a box with a long
#: history reports over several scans, the sessions that ran last first.
SCAN_SECONDS = 20


def repo_for_cwd(cwd: str, *, home: Path, repos: set[str]) -> str:
    """The canopy-known repo a session's working directory belongs to, or "".

    An emdash worktree names its repo (`parse_emdash_worktree`); anything else
    (an agent's checkout `~/emdash-projects/<slug>`, a cloud box's agent root
    `<root>/<slug>`, a plain clone) is matched on its path segments, innermost
    first — so `…/canopy-web/packages/x` is `canopy-web`."""
    if not cwd:
        return ""
    parsed = parse_emdash_worktree(cwd, home=home)
    if parsed and parsed[0] in repos:
        return parsed[0]
    for part in reversed(Path(cwd).parts):
        if part in repos:
            return part
    return ""


def _cwd(path: Path) -> str | None:
    """Where the session ran, "" when its first records do not say, None when it cannot be read now."""
    try:
        with io.TextIOWrapper(open_plain(path), encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= _CWD_PROBE_LINES:
                    break
                if '"cwd"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and isinstance(rec.get("cwd"), str):
                    return rec["cwd"]
    except OSError:
        return None
    return ""


def subagent_transcripts(path: Path) -> list[Path]:
    """The transcripts of the subagents a session ran: Claude Code writes each to
    `<session>/subagents/agent-*.jsonl` beside `<session>.jsonl`. They are the
    session's spend — often as much again as the main thread — so a session's
    report counts them with it (`session_usage`)."""
    return sorted((path.parent / path.stem / "subagents").glob("*.jsonl"))


def session_usage(path: Path, repo: str, cwd: str, extra: list[Path] | None = None) -> dict | None:
    """One session's report — its transcript and `extra` (its subagents'), or None
    when it spent nothing."""
    by_message: dict[str, dict] = {}
    first_at, last_at = "", ""
    for part in [path, *(extra or [])]:
        first_at, last_at = _read_usage(part, by_message, first_at, last_at)
    return _report(path, repo, cwd, by_message, first_at, last_at)


def _read_usage(path: Path, by_message: dict, first_at: str, last_at: str) -> tuple[str, str]:
    """Fold one transcript's model calls into `by_message` (one entry per call:
    a call's content blocks repeat its usage). Returns the widened time span."""
    try:
        f = io.TextIOWrapper(open_plain(path), encoding="utf-8", errors="replace")
    except OSError:
        return first_at, last_at
    with f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            at = str(rec.get("timestamp") or "")
            if at:
                first_at = min(first_at, at) if first_at else at
                last_at = max(last_at, at)
            u = record_usage(rec)
            if u:
                by_message[u["message_id"] or f"#{len(by_message)}"] = u
    return first_at, last_at


def _report(path: Path, repo: str, cwd: str, by_message: dict, first_at: str, last_at: str) -> dict | None:
    if not by_message:
        return None
    days: dict[str, dict] = {}
    for u in by_message.values():
        day = (u.get("at") or last_at or "")[:10]
        if not day:
            continue
        d = days.setdefault(day, {"day": day, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
                                  "cache_creation_tokens": 0, "messages": 0, "_models": {}})
        for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
            d[k] += int(u.get(k) or 0)
        d["messages"] += 1
        if u.get("model"):
            d["_models"][u["model"]] = d["_models"].get(u["model"], 0) + int(u.get("output_tokens") or 0)
    for d in days.values():
        models = d.pop("_models")
        d["model"] = max(models, key=models.get) if models else ""
    return {
        "claude_session": path.stem, "repo": repo, "cwd": cwd,
        "first_at": first_at, "last_at": last_at, "days": sorted(days.values(), key=lambda d: d["day"]),
    }


def _in_work(cwd: str, work: Path | None) -> bool:
    return bool(cwd) and work is not None and work in Path(cwd).parents


def scan(claude_home: Path, *, home: Path, repos: set[str], seen: dict | None = None,
         work: Path | None = None, seconds: float = SCAN_SECONDS) -> tuple[list[dict], dict]:
    """Reports for every changed session in a known repo or under `work` (`repo` is ""
    when its folder names none), and the new `seen`. What `seconds` did not leave time
    for is not in `seen`, so the next scan takes it up. A session is its transcript plus its subagents' (`subagent_transcripts`), and
    changes when any of them does — its report always carries all of them, because
    the server replaces what it held for the session."""
    seen = dict(seen or {})
    out: list[dict] = []
    if not claude_home.is_dir() or not (repos or work):
        return out, seen
    changed = []
    for path in claude_home.glob("*/*.jsonl"):
        if not is_plain(path):
            continue
        extra = [p for p in subagent_transcripts(path) if is_plain(p)]
        try:
            stats = [p.lstat() for p in [path, *extra]]
        except OSError:
            continue
        stamp = [stats[0].st_mtime, stats[0].st_size]
        if extra:  # a plain session keeps its old stamp, so upgrading re-reads nothing
            stamp.append([[s.st_mtime, s.st_size] for s in stats[1:]])
        if seen.get(str(path)) != stamp:
            changed.append((max(s.st_mtime for s in stats), str(path), path, extra, stamp))
    until = time.monotonic() + seconds
    for _, key, path, extra, stamp in sorted(changed, reverse=True, key=lambda c: c[:2]):
        if time.monotonic() > until:
            break
        cwd = _cwd(path)
        if cwd is None:
            continue  # not remembered: it is read once it can be
        seen[key] = stamp
        repo = repo_for_cwd(cwd, home=home, repos=repos)
        if not repo and not _in_work(cwd, work):
            continue
        report = session_usage(path, repo, cwd, extra)
        if report:
            out.append(report)
    return out, seen


#: Sessions per POST; a report body stays far below the server's limits.
REPORT_CHUNK = 100


#: Where `seen` keeps the `work` it was made under, with the number of the rules it was made by: raised
#: when a scan learns to report what an earlier one skipped, so boxes scan again. Never a transcript's path.
_WORK = "work"
_RULES = 2
#: How long a session canopy did not know is sent again: its record can arrive after the box's report.
UNKNOWN_SECONDS = 24 * 3600


def send_report(post, *, home: Path, repos: list[str], work: Path | None = None) -> int:
    """Scan and send: THE report both runners make. `post(sessions)` sends one
    chunk and returns canopy's answer; the sessions it did not know (`unknown`) are sent again for a day. What was sent is remembered in
    `~/.canopy/usage-seen.json`, written only after every chunk was taken, so a
    failed post is simply sent again. What was remembered under another `work` skipped
    sessions this one reports, so it is dropped. Returns how many sessions were reported."""
    seen_path = home / ".canopy" / "usage-seen.json"
    try:
        seen = json.loads(seen_path.read_text())
    except (OSError, ValueError):
        seen = {}
    if work is not None and seen.get(_WORK) != [_RULES, str(work)]:
        seen = {_WORK: [_RULES, str(work)]}
    sessions, seen = scan(home / ".claude" / "projects", home=home, repos=set(repos), seen=seen, work=work)
    unknown: set[str] = set()
    for i in range(0, len(sessions), REPORT_CHUNK):
        answer = post(sessions[i:i + REPORT_CHUNK])
        unknown.update((answer or {}).get("unknown") or [])
    if unknown:
        since = time.time() - UNKNOWN_SECONDS
        seen = {k: v for k, v in seen.items() if k == _WORK or Path(k).stem not in unknown or v[0] < since}
    seen_path.parent.mkdir(parents=True, exist_ok=True)
    seen_path.write_text(json.dumps(seen))
    return len(sessions)
