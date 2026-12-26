"""An app email's words: rendered from one record, with who typed each value kept beside it.

`{{field}}`, `{{ref.field}}` (one hop), `{{settings.key}}`, `{{param.name}}`, `{{link}}`. A placeholder that
may be blank is written `{{field?}}`: when it is, its whole line is left out. Every other blank is a
reason to hold (`checks.words`).

A field is VISITOR-WRITTEN when a public or link action takes it as input, or a `then` step copies it from
one. That is read from the manifest, so it holds however a record was made (`visitor_written`).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from django.utils import timezone

from ..models import AppInstallation, AppRecord
from . import checks

PLACEHOLDER = re.compile(r"\{\{\s*([a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)?)(\?)?\s*\}\}")
OUTSIDE = ("public", "link")
MAX_SUBJECT, MAX_BODY = 200, 20_000


def setting(m: dict, key: str):
    s = (m.get("settings") or {}).get(key) or {}
    return s.get("value", s.get("default"))


def visitor_written(m: dict) -> set[tuple[str, str]]:
    """Every (collection, field) whose value a visitor or a link holder may have typed."""
    out: set[tuple[str, str]] = set()
    for a in m["actions"].values():
        if a["role"] in OUTSIDE:
            out |= {(a["collection"], k) for k in a.get("input") or []}
            # A visitor's `$actor.*` is the address they typed.
            out |= {(a["collection"], k) for k, v in (a.get("set") or {}).items() if str(v).startswith("$actor.")}
    grew = True
    while grew:
        grew = False
        for a in m["actions"].values():
            for step in a.get("then") or []:
                for k, v in (step.get("set") or {}).items():
                    v = str(v)
                    typed = (v.startswith("$record.") and (a["collection"], v.split(".", 1)[1]) in out) \
                        or (v.startswith("$actor.") and a["role"] in OUTSIDE)
                    if typed and (step["collection"], k) not in out:
                        out.add((step["collection"], k))
                        grew = True
    return out


def encrypted_app(m: dict) -> bool:
    return any(c.get("encrypted") for c in m["collections"].values())


@dataclass
class Ctx:
    """One email being written: the record, the manifest, and what the rendering found."""

    inst: AppInstallation
    m: dict
    rec: AppRecord
    params: dict
    link: str = ""
    typed: set = field(default_factory=set)
    #: Found while rendering.
    values: list[tuple[str, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    visitor_values: list[tuple[str, str, str]] = field(default_factory=list)  # (path, field type, value)
    used: set[str] = field(default_factory=set)                               # record paths, for the fingerprint
    links: set[str] = field(default_factory=set)                              # links a member typed as links
    private: list[str] = field(default_factory=list)                          # an encrypted app's own fields
    _refs: dict = field(default_factory=dict)

    def __post_init__(self):
        self.typed = self.typed or visitor_written(self.m)

    def _spec(self, path: str) -> tuple[str, str, dict] | None:
        """(collection, field, spec) of a record path, one hop allowed."""
        head, _, tail = path.partition(".")
        fields = self.m["collections"][self.rec.collection]["fields"]
        f = fields.get(head)
        if f is None:
            return None
        if not tail:
            return self.rec.collection, head, f
        if f["type"] != "ref":
            return None
        other = self.m["collections"].get(f["collection"], {}).get("fields", {})
        return (f["collection"], tail, other[tail]) if tail in other else None

    def raw(self, path: str):
        head, _, tail = path.partition(".")
        if not tail:
            return self.rec.data.get(head)
        if head not in self._refs:
            self._refs[head] = AppRecord.objects.filter(
                installation=self.inst, space=self.rec.space, pk=self.rec.data.get(head) or 0).first()
        other = self._refs[head]
        return (other.data if other else {}).get(tail)

    def is_visitor_written(self, path: str) -> bool:
        s = self._spec(path)
        return bool(s) and (s[0], s[1]) in self.typed

    def _value(self, path: str) -> str:
        head, _, tail = path.partition(".")
        if path == "link":
            return self.link
        if head == "settings" and tail:
            return str(setting(self.m, tail) or "")
        if head == "param" and tail:
            if encrypted_app(self.m):
                self.private.append(path)
                return ""
            return _text(self.params.get(tail))
        s = self._spec(path)
        if s is None:
            return ""
        coll, _name, spec = s
        if encrypted_app(self.m):
            self.private.append(path)
            return ""
        if spec.get("read") or spec["type"] in ("json", "file", "ref"):
            return ""  # a restricted field is never mailed, nor one that has no words
        self.used.add(path)
        value = _text(self.raw(path))
        if value and self.is_visitor_written(path):
            self.visitor_values.append((path, spec["type"], value))
        elif value and spec["type"] == "url":
            self.links.add(value)
        return value

    def render(self, text: str) -> str:
        """`text` filled in. A line whose `{{field?}}` is blank is left out."""
        lines: list[str] = []
        for line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            drop = False

            def one(match):
                nonlocal drop
                path, optional = match.group(1), bool(match.group(2))
                value = self._value(path)
                if value.strip():
                    self.values.append((path, value))
                elif optional:
                    drop = True
                else:
                    self.missing.append(path)
                return value

            filled = PLACEHOLDER.sub(one, line)
            if not drop:
                lines.append(filled)
            elif lines and not lines[-1].strip():
                lines.append("\0")  # the blank line after a dropped paragraph goes with it
        out: list[str] = []
        for line in lines:
            if line == "\0":
                continue
            if not line.strip() and out and not out[-1].strip() and "\0" in lines:
                continue
            out.append(line)
        return "\n".join(out).strip("\n")


def _text(value) -> str:
    if value is None or value == "":
        return ""
    if value is True or value is False:
        return "yes" if value else "no"
    return str(value)


def visitor_reasons(ctx: Ctx, *, outside: bool, to_visitor: bool) -> list[checks.Reason]:
    """Text a visitor typed, on its way to an address a visitor typed. From a public or link action only a value
    that cannot carry words goes; from a member's action, only one that reads as a name."""
    if not to_visitor:
        return []
    for path, kind, value in ctx.visitor_values:
        if kind in checks.WORDLESS or checks.clock(value):
            continue
        if outside:
            return [checks.Reason("relay", f"{{{{{path}}}}} is text a visitor typed: an email a visitor sets off has "
                                           "fixed wording", hard=True)]
        if not checks.reads_as_name(value):
            return [checks.Reason("visitor_text", f"{{{{{path}}}}} was typed by a visitor and does not read as a name")]
    return []


# --- the invite ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Slot:
    start: dt.datetime | None
    zoned: bool
    minutes: int


def slot(ctx: Ctx, ics: dict) -> Slot:
    """The invite's start: in UTC when the record says which zone, else as the wall clock reads."""
    dur = ctx.raw(ics.get("duration_field") or "") if ics.get("duration_field") else 45
    minutes = int(dur) if str(dur or "").isdecimal() and int(dur) > 0 else 45
    ctx.used |= {ics[k] for k in ("date_field", "time_field", "duration_field", "location_field", "timezone_field")
                 if ics.get(k)}
    day, at = str(ctx.raw(ics["date_field"]) or ""), str(ctx.raw(ics["time_field"]) or "")
    try:
        if not checks.clock(at):
            raise ValueError
        naive = dt.datetime.fromisoformat(f"{day}T{at.strip():0>5}:00")
    except ValueError:
        return Slot(None, False, minutes)
    name = str(ctx.raw(ics["timezone_field"]) or "").strip() if ics.get("timezone_field") else ""
    try:
        zone = ZoneInfo(name) if name else None
    except (KeyError, ValueError, OSError):
        zone = None
    return Slot(naive.replace(tzinfo=zone or dt.UTC).astimezone(dt.UTC), zone is not None, minutes)


def ics_text(*, uid: str, title: str, at: Slot, location: str, description: str, cancel: bool = False,
             sequence: int = 0) -> str:
    """One calendar event. The same `uid` on a cancellation takes the event off the calendar."""
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace(";", r"\;").replace(",", r"\,").replace("\r", "").replace("\n", r"\n")

    fmt = "%Y%m%dT%H%M%S" + ("Z" if at.zoned else "")
    method = "CANCEL" if cancel else "REQUEST"
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//canopy//workspace apps//EN", f"METHOD:{method}", "BEGIN:VEVENT",
             f"UID:{uid}", f"DTSTAMP:{timezone.now().strftime('%Y%m%dT%H%M%SZ')}", f"SEQUENCE:{sequence}",
             f"DTSTART:{at.start.strftime(fmt)}", f"DTEND:{(at.start + dt.timedelta(minutes=at.minutes)).strftime(fmt)}",
             f"SUMMARY:{esc(title)}", f"LOCATION:{esc(location)}", f"DESCRIPTION:{esc(description)}",
             f"STATUS:{'CANCELLED' if cancel else 'CONFIRMED'}", "END:VEVENT", "END:VCALENDAR", ""]
    return "\r\n".join(_fold(line) for line in lines)


def _fold(line: str) -> str:
    """RFC 5545 § 3.1: at most 75 octets a line, continued with a space."""
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode()) > 73:
            out.append(cur)
            cur = " "
        cur += ch
    return "\r\n".join([*out, cur])


# --- fingerprints --------------------------------------------------------------------------


def sha(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def used_values(inst: AppInstallation, m: dict, rec: AppRecord, paths) -> dict:
    ctx = Ctx(inst, m, rec, {}, typed={("", "")})
    return {p: ctx.raw(p) for p in sorted(paths)}


def template(m: dict, effect: dict, part: str) -> str:
    """The approved wording of an email's subject or body."""
    return str(setting(m, effect.get(f"{part}_setting") or "") or "")


def digest(inst: AppInstallation, m: dict, action: str, index: int) -> str:
    """What an admin approved: who runs it, who gets it, when, its link and invite, its wording, and every setting
    the wording names. Any change to one of these makes the message a new one."""
    a = m["actions"][action]
    e = a["effects"][index]
    texts = [template(m, e, "subject"), template(m, e, "body")]
    named = sorted({p.split(".", 1)[1] for t in texts for p, _ in PLACEHOLDER.findall(t) if p.startswith("settings.")})
    return sha(e, texts, {k: setting(m, k) for k in named}, a["role"], a["op"], a["collection"], a.get("link"),
               sorted(a.get("input") or []), a.get("set") or {}, a.get("when") or {}, a.get("params") or {},
               bool(a.get("bulk")), (m.get("email") or {}).get("hosts") or [], inst.name)


def why(m: dict, action: str, effect: dict) -> str:
    """Why this person got it, for the footer: the app's own sentence, else what set it off."""
    if effect.get("why"):
        return effect["why"]
    label = m["actions"][action]["label"]
    return f"this address is on a record in the app, and someone there chose “{label}”" \
        if m["actions"][action]["role"] not in OUTSIDE else f"this address was given in the app when someone chose “{label}”"
