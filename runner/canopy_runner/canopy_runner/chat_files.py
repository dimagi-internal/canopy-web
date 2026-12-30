"""A READ-MODE chat's files on a cloud machine, for one turn.

canopy-web says which files the turn's agent may open (the claim's `chat_files`, canopy-web
`apps/canopy_sessions/chat_files.py`): the ones its asker sent in this very chat. `hand_over` downloads those, and
asks for no other, into the turn's own folder. The folder is outside every checkout (read mode opens the whole
worktree, so a folder in it would be open to the conversation's other turns), owner-only, named to the guard as the
profile's `attachment_dirs` exactly as a private conversation's folder is, and deleted by the runner when the turn ends.

Read by `ec2/cloud_runner.py` from the clone, so: standard library only, and nothing of canopy_runner. A runner whose
clone lacks this module withholds the files, as it does for any other confined session.
"""
from __future__ import annotations

import pathlib

WITHHELD_BY_AN_OLD_GUARD = "the machine serving this chat cannot yet open files in a read-only chat"


def named(turn: dict) -> dict[str, dict]:
    """The files canopy-web lets this turn's agent open, by id. An older server sends none."""
    files = turn.get("chat_files")
    return {str(f["id"]): f for f in files if isinstance(f, dict) and f.get("id")} if isinstance(files, list) else {}


def hand_over(turn: dict, prompt: str, folder: pathlib.Path, *, guard_opens: bool, fetch, forget,
              name, say, log) -> tuple[str, list[pathlib.Path]]:
    """(the prompt, saying what became of this message's files; `[folder]` if anything is in it, else []).

    Files sent earlier in the chat are told of in the envelope instead (`conversation.earlier_files`), which the canopy
    plugin's prompt hook says to the agent. `fetch(id, prefix)` puts one file in `folder` and is its path; `forget`
    deletes a folder, never what a link in its place points at; `name` cleans a file's name; `say(prompt, came, missing,
    withheld, why)` words the note."""
    may = named(turn)
    refs = (turn.get("origin_ref") or {}).get("attachments")
    sent = [(n, str(r["id"]), name(str(r.get("filename") or ""))) for n, r in
            enumerate(refs if isinstance(refs, list) else [], start=1) if isinstance(r, dict) and r.get("id")]
    if not may:
        return say(prompt, [], [], [called for _n, _id, called in sent]), []
    if not guard_opens:
        return say(prompt, [], [], [called for _n, _id, called in sent], WITHHELD_BY_AN_OLD_GUARD), []
    forget(folder)
    came: list[pathlib.Path] = []
    missing: list[str] = []
    withheld: list[str] = []

    def got_or_none(aid: str, prefix: str) -> pathlib.Path | None:
        try:
            return fetch(aid, prefix)
        except Exception as exc:  # noqa: BLE001 — one file must never crash the turn's worker
            log(f"turn {str(turn.get('id'))[:8]}: attachment {aid} could not be fetched "
                f"({type(exc).__name__}); continuing without it")
            return None

    for n, aid, called in sent:
        if aid not in may:
            withheld.append(called)
        elif (path := got_or_none(aid, str(n))) is not None:
            came.append(path)
        else:
            missing.append(called)
    mine = {aid for _n, aid, _called in sent}
    old = [aid for aid, f in may.items() if f.get("earlier") and aid not in mine]
    got = [got_or_none(aid, f"earlier-{n}") for n, aid in enumerate(old, start=1)]
    if old:
        env = turn["caller_context"]
        env["conversation"] = {**(env.get("conversation") or {}), "earlier_files": {
            "paths": [str(p) for p in got if p], "not_fetched": sum(p is None for p in got)}}
    return say(prompt, came, missing, withheld), [folder] if came or any(got) else []
