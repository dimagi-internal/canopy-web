"""Which of a provider's permissions one app's pages need, so the hour it asks for is no wider.

A workspace's Google app is one OAuth client with one list of chosen scopes, shared by every app in the
workspace. A grant for screens is for one app (`TemporaryAccess.for_app`), so it asks only for the chosen
scopes that app's declared calls use: an app that reads a folder asks for Drive and never for mail, and
ticking Drive for it doesn't make every other app ask for Drive.

`needed` answers for a `Surface`'s declaration: what to ask for at the start, what the answer must hold
(`temporary.complete`) and what a live grant must still hold (`access_sources.GrantSource.for_screen`).
None means no narrowing: a screen in no app (one grant serves them all), and every provider but Google.
"""
from __future__ import annotations

from . import declarations

_S = "https://www.googleapis.com/auth/"
_META, _READ, _FILE = f"{_S}drive.metadata", f"{_S}drive.readonly", f"{_S}drive.file"
_MAIL, _COMPOSE, _MODIFY = f"{_S}gmail.readonly", f"{_S}gmail.compose", f"{_S}gmail.modify"
_CAL, _EVENTS = f"{_S}calendar.readonly", f"{_S}calendar.events"
_SHEETS, _DOCS = f"{_S}spreadsheets", f"{_S}documents"

#: The scopes that cover a rule in full, any one of them, narrowest first.
GOOGLE_SCOPES: dict[tuple[str, str], tuple[str, ...]] = {
    ("GET", "files"): (_META, _READ),
    ("GET", "files/{id}"): (_META, _READ),
    ("GET", "files/{id}/listLabels"): (_META, _READ),
    ("GET", "files/{id}/content"): (_READ,),
    ("POST", "files/{id}/modifyLabels"): (_META,),
    ("POST", "files"): (_FILE,),
    ("GET", "gmail/profile"): (_MAIL, _COMPOSE, _MODIFY),
    ("GET", "gmail/messages"): (_MAIL, _MODIFY),
    ("GET", "gmail/messages/{gid}"): (_MAIL, _MODIFY),
    ("GET", "gmail/threads/{gid}"): (_MAIL, _MODIFY),
    ("POST", "gmail/drafts"): (_COMPOSE, _MODIFY),
    ("GET", "calendar/calendars/primary"): (_CAL,),
    ("GET", "calendar/calendars/primary/events"): (_CAL, _EVENTS),
    ("GET", "sheets/{id}"): (_READ, _SHEETS),
    ("GET", "sheets/{id}/values:batchGet"): (_READ, _SHEETS),
    ("POST", "sheets/{id}/values:batchUpdate"): (_SHEETS,),
    ("POST", "sheets/{id}/values/{range}:append"): (_SHEETS,),
    ("POST", "sheets/{id}:batchUpdate"): (_SHEETS,),
    ("GET", "docs/{id}"): (_READ, _DOCS),
    ("POST", "docs/{id}:batchUpdate"): (_DOCS,),
}


def needed(surface: declarations.Surface, provider: str, chosen: tuple[str, ...]) -> tuple[str, ...] | None:
    """The scopes among `chosen` (the workspace app's) that `surface`'s own calls need. A call none of them
    covers adds `drive.file` when that is chosen and may do (a file the app itself made), else nothing:
    asking for something unrelated would not make it work."""
    if provider != "google" or surface.kind != "app":
        return None
    wanted: list[tuple[str, ...]] = []
    out: set[str] = set()
    for rule in declarations.viewer_rules(surface.current_declared, provider):
        can = tuple(s for s in GOOGLE_SCOPES[rule.method, rule.pattern] if s in chosen)
        if can:
            wanted.append(can)
        elif _FILE in chosen and rule.pattern.split("/")[0] in ("files", "sheets", "docs"):
            out.add(_FILE)
    # The calls with one possible scope settle what must be asked; the rest reuse it where they can.
    covering: set[str] = set()
    for can in sorted(wanted, key=len):
        if not covering.intersection(can):
            covering.add(can[0])
    return tuple(s for s in chosen if s in covering | out)
