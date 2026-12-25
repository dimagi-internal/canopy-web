"""A delete Claude Code holds back even in bypass goes back to the agent first.

Claude Code asks about a delete it cannot read (a relative path after a `cd`, a
variable in the path) or that would remove a working or home folder, whatever the
permission mode. Nearly always the agent only has to name the full path. So this
`PermissionRequest` hook refuses the first one with that advice, which the agent
reads as the command's result. If the next one is held too, it reaches the person;
a turn with nobody watching is refused again.

A hook, because it is the only way to say why: a "no" over ACP always reads "User
refused permission to run tool". `AcpAgent` attaches it to every session, and
`AcpConnection` waits HOLD_SECONDS for it before anyone is asked.

Stdlib only and self-contained: it runs as `python3 -I -c <this file> <mode>`, since
the agent's user may not be able to read the runner's folder.
"""
import json
import os
import re
import sys
import time

DELETES = re.compile(r"(?<![\w-])(?:rm|rmdir|unlink|shred|Remove-Item)(?![\w-])|\s-delete\b", re.I)
TOOLS = ("Bash", "PowerShell")
#: Two calls sent together are both a first try: no agent rewrites one this fast.
TOGETHER_SECONDS = 2
#: A held delete this long after the last is a new one, not the rewrite.
REWRITE_SECONDS = 180

WHY = ("Canopy sent this command back and none of it ran. No person refused it. Claude Code holds "
       "a delete when it cannot tell what would be removed, or when it could remove a working or "
       "home folder. Rewrite it so the check can read it: put the full literal path in the delete "
       "itself (a wildcard at the end is fine), with no cd before it in the same command and no "
       "variable or $(...) in the path. Do not delete by another route to avoid the check. ")
ADVICE = {
    "attended": WHY + "If the rewritten delete is held too, the person is asked.",
    "unattended": WHY + "Nobody is watching this turn, so if it is held again, leave the files, "
                        "carry on without the delete, and say so in your report.",
}


def is_delete(tool, command) -> bool:
    return tool in TOOLS and isinstance(command, str) and bool(DELETES.search(command))


def first_try(session_id, folder, now) -> bool:
    """Whether this is a new held delete, not the rewrite of one just sent back."""
    path = os.path.join(folder, re.sub(r"[^\w-]", "", str(session_id)) or "session")
    try:
        since = now - os.path.getmtime(path)
    except OSError:
        since = None
    if since is not None and TOGETHER_SECONDS < since < REWRITE_SECONDS:
        os.unlink(path)
        return False
    if since is None or since >= REWRITE_SECONDS:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        with open(path, "w"):
            pass
        os.utime(path, (now, now))
    return True


def answer(event, mode, folder, now):
    """The hook's output, or None to let the prompt go on to a person."""
    if event.get("permission_mode") != "bypassPermissions":
        return None
    if not is_delete(event.get("tool_name"), (event.get("tool_input") or {}).get("command")):
        return None
    if mode == "attended" and not first_try(event.get("session_id"), folder, now):
        return None
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {
        "behavior": "deny", "message": ADVICE[mode]}}}


if __name__ == "__main__":
    out = answer(json.load(sys.stdin), sys.argv[1],
                 os.path.expanduser("~/.canopy/held-deletes"), time.time())
    if out:
        print(json.dumps(out))
