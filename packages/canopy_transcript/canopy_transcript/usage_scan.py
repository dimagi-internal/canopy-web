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

Each report also splits that spend by prompt and model (`segments`), so canopy-web can say
which message, and so which person, spent it, and price it.

Incremental by file: `scan` takes and returns `seen` ({path: [mtime, size]}), and
a file that did not change is not read again. A report for a session carries its
WHOLE history (every day), so the server simply replaces what it had.
"""
from __future__ import annotations

import io
import json
import time
from bisect import bisect_right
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


def session_usage(path: Path, repo: str, cwd: str, extra: list[Path] | None = None,
                  copies: list[Path] | None = None) -> dict | None:
    """One session's report — its transcript, `extra` (its subagents') and `copies` (the same
    session's transcript in other folders, each call counted once), or None when it spent nothing."""
    by_message: dict[str, dict] = {}
    prompts: list[str] = []
    first_at, last_at = "", ""
    for part in [path, *(copies or []), *(extra or [])]:
        own: list[str] = []
        calls: dict[str, dict] = {}
        first_at, last_at = _read_usage(part, calls, first_at, last_at, own, len(by_message))
        if part not in (extra or []):
            prompts = sorted({*prompts, *own})
        elif own:
            # A subagent works for the prompt it was started by, however long it goes on after the next one.
            for u in calls.values():
                u["asked_at"] = min(own)
        by_message.update(calls)
    return _report(path, repo, cwd, by_message, first_at, last_at, prompts)


def _is_prompt(rec: dict) -> bool:
    """Whether a record is something sent to the session, not a tool's answer. A message sent while the
    session was working is an attachment."""
    attached = rec.get("attachment") if rec.get("type") == "attachment" else None
    if isinstance(attached, dict):
        return attached.get("type") == "queued_command"
    msg = rec.get("message") if rec.get("type") == "user" else None
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    return not (isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content))


def _read_usage(path: Path, by_message: dict, first_at: str, last_at: str,
                prompts: list[str], unnamed: int = 0) -> tuple[str, str]:
    """Fold one transcript's model calls into `by_message` (one entry per call:
    a call's content blocks repeat its usage), and when it was prompted into `prompts`. A call
    with no id is numbered from `unnamed`. Returns the widened time span."""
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
                if _is_prompt(rec):
                    prompts.append(at)
            u = record_usage(rec)
            if u:
                by_message[u["message_id"] or f"#{unnamed + len(by_message)}"] = u
    return first_at, last_at


#: The most segments one session reports; past it neighbouring prompts are counted together, and say so.
MAX_SEGMENTS = 4000
#: A prompt over this many tokens is priced higher on some models, so it is counted apart.
LONG_PROMPT_TOKENS = 100_000
_SEGMENT_COUNTS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "cache_1h_tokens",
                   "web_searches")


def _segments(by_message: dict, prompts: list[str], last_at: str) -> list[dict]:
    """The session's calls grouped by the prompt they answered (its subagents' too), UTC day, model and
    what sets the price. `at` is the group's first call and `asked_at`, when it differs, the time that
    says whose turn it was; zeros are left out."""
    together = 1
    while len(out := _grouped(by_message, prompts, last_at, together)) > MAX_SEGMENTS:
        if together > len(prompts):
            return []
        together *= 2
    return out if together == 1 else [{**s, "merged": True} for s in out]


def _grouped(by_message: dict, prompts: list[str], last_at: str, together: int) -> list[dict]:
    out: dict[tuple, dict] = {}
    for u in by_message.values():
        at = u.get("at") or last_at or ""
        if not at:
            continue
        long = u["input_tokens"] + u["cache_read_tokens"] + u["cache_creation_tokens"] > LONG_PROMPT_TOKENS
        asked = u.get("asked_at") or at
        key = (bisect_right(prompts, asked) // together, at[:10], u.get("model") or "", u["fast"], long)
        s = out.setdefault(key, {"at": at, "asked_at": asked, "model": key[2], "fast": key[3], "long_prompt": long, "messages": 0,
                                 **dict.fromkeys(_SEGMENT_COUNTS, 0)})
        s["at"], s["asked_at"] = min(s["at"], at), min(s["asked_at"], asked)
        s["messages"] += 1
        for k in _SEGMENT_COUNTS:
            s[k] += u[k]
    return [{k: v for k, v in s.items() if v and not (k == "asked_at" and v == s["at"])}
            for s in sorted(out.values(), key=lambda s: s["at"])]


def _report(path: Path, repo: str, cwd: str, by_message: dict, first_at: str, last_at: str,
            prompts: list[str]) -> dict | None:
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
        "segments": _segments(by_message, prompts, last_at),
    }


def _in_work(cwd: str, work: Path | None) -> bool:
    return bool(cwd) and work is not None and work in Path(cwd).parents


def scan(claude_home: Path, *, home: Path, repos: set[str], seen: dict | None = None,
         work: Path | None = None, seconds: float = SCAN_SECONDS) -> tuple[list[dict], dict]:
    """Reports for every changed session in a known repo or under `work` (`repo` is ""
    when its folder names none), and the new `seen`. What `seconds` did not leave time
    for is not in `seen`, so the next scan takes it up. A session is its transcript, and any copy of it another
    folder holds (a chat that went on from an agent's turn), plus its subagents' (`subagent_transcripts`), and
    changes when any of them does — its report always carries all of them, because
    the server replaces what it held for the session."""
    seen = dict(seen or {})
    out: list[dict] = []
    if not claude_home.is_dir() or not (repos or work):
        return out, seen
    changed = []
    sessions: dict[str, list[Path]] = {}
    for path in claude_home.glob("*/*.jsonl"):
        if is_plain(path):
            sessions.setdefault(path.stem, []).append(path)
    for held in sessions.values():
        try:
            held.sort(key=lambda p: (p.lstat().st_mtime, str(p)), reverse=True)  # the one still written to first
            path, *copies = held
            extra = [p for h in held for p in subagent_transcripts(h) if is_plain(p)]
            stats = [p.lstat() for p in [path, *copies, *extra]]
        except OSError:
            continue
        stamp = [stats[0].st_mtime, stats[0].st_size]
        if len(stats) > 1:
            stamp.append([[s.st_mtime, s.st_size] for s in stats[1:]])
        if seen.get(str(path)) != stamp:
            changed.append((max(s.st_mtime for s in stats), str(path), path, copies, extra, stamp))
    until = time.monotonic() + seconds
    for _, key, path, copies, extra, stamp in sorted(changed, reverse=True, key=lambda c: c[:2]):
        if time.monotonic() > until:
            break
        cwds = [_cwd(p) for p in [path, *copies]]
        if cwds[0] is None:
            continue  # not remembered: it is read once it can be
        seen[key] = stamp
        cwd = cwds[0]
        repo = next((r for r in (repo_for_cwd(c or "", home=home, repos=repos) for c in cwds) if r), "")
        if not repo and not any(_in_work(c or "", work) for c in cwds):
            continue
        report = session_usage(path, repo, cwd, extra, copies)
        if report:
            out.append(report)
    return out, seen


#: Sessions, and segments, per POST; a report body stays below the server's limit (2.5 MB).
REPORT_CHUNK = 100
REPORT_SEGMENTS = 4000


def _chunks(sessions: list[dict]):
    chunk: list[dict] = []
    held = 0
    for s in sessions:
        n = len(s.get("segments") or [])
        if chunk and (len(chunk) >= REPORT_CHUNK or held + n > REPORT_SEGMENTS):
            yield chunk
            chunk, held = [], 0
        chunk.append(s)
        held += n
    if chunk:
        yield chunk


#: Where `seen` keeps the `work` it was made under, with the number of the rules it was made by: raised
#: when a scan learns to report what an earlier one skipped, so boxes scan again. Never a transcript's path.
_WORK = "work"
_RULES = 3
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
    made_by = [_RULES, str(work or "")]
    if seen.get(_WORK) != made_by:
        seen = {_WORK: made_by}
    sessions, seen = scan(home / ".claude" / "projects", home=home, repos=set(repos), seen=seen, work=work)
    unknown: set[str] = set()
    for chunk in _chunks(sessions):
        answer = post(chunk)
        unknown.update((answer or {}).get("unknown") or [])
    if unknown:
        since = time.time() - UNKNOWN_SECONDS
        seen = {k: v for k, v in seen.items() if k == _WORK or Path(k).stem not in unknown or v[0] < since}
    seen_path.parent.mkdir(parents=True, exist_ok=True)
    seen_path.write_text(json.dumps(seen))
    return len(sessions)
