"""What looks like a mistake, or like spam, in one finished email. Pure functions: no database.

A `Reason` has a stable `code`, the sentence a person reads, and `hard`: a hard reason cannot be
waived from the Email screen. False alarms cost as much as misses here (people stop reading), so
each rule looks at the value a placeholder produced where it can, not at the prose around it.
"""
from __future__ import annotations

import datetime as dt
import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Reason:
    code: str
    text: str
    hard: bool = False

    def out(self) -> dict:
        return {"code": self.code, "text": self.text, "hard": self.hard}


# --- addresses -----------------------------------------------------------------------------

_ADDRESS = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_RESERVED_TLD = {"test", "example", "invalid", "localhost", "local", "internal", "lan"}
_RESERVED_DOMAIN = {"example.com", "example.org", "example.net", "domain.com", "test.com", "email.test"}
_TEST_LOCAL = {"test", "testing", "test1", "test123", "asdf", "qwerty", "foo", "none", "null", "undefined", "na", "noemail"}
#: The providers people mistype. A domain one edit from one of these, and not itself a real one, is a likely typo.
_COMMON = ("gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "live.com",
           "aol.com", "protonmail.com")
_REAL_NEIGHBOURS = {"ymail.com", "mail.com", "gmx.com", "email.com", "yahoo.co", "hotmail.co", "olive.com", "love.com",
                    "life.com", "line.com", "aol.co", "aon.com", "a1.com", "live.co", "dive.com", "five.com", "alive.com"}


def _edits(a: str, b: str) -> int:
    """Edit distance with a swap of neighbours as one edit, stopping early past 2."""
    if abs(len(a) - len(b)) > 2:
        return 3
    before: list[int] = []
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            best = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                best = min(best, before[j - 2] + 1)
            cur.append(best)
        before, prev = prev, cur
    return prev[-1]


def well_formed(addr: str) -> bool:
    local = addr.partition("@")[0]
    return (len(addr) <= 254 and bool(_ADDRESS.match(addr)) and ".." not in addr
            and not local.startswith(".") and not local.endswith("."))


def address(addr: str) -> list[Reason]:
    if not well_formed(addr):
        return [Reason("address", "the address is not one that can receive email", hard=True)]
    local, _, host = addr.partition("@")
    if host in _RESERVED_DOMAIN or host.rpartition(".")[2] in _RESERVED_TLD:
        return [Reason("address", f"{host} is reserved for examples and receives no email", hard=True)]
    if local in _TEST_LOCAL:
        return [Reason("address_test", "the address looks like one typed as a test")]
    if host not in _COMMON and host not in _REAL_NEIGHBOURS:
        near = next((c for c in _COMMON if _edits(host, c) == 1), None)
        if near:
            return [Reason("address_typo", f"{host} is one letter from {near}: probably a typing mistake")]
    return []


# --- the words -----------------------------------------------------------------------------

_LEFT_OVER = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\$\{[^}]*\}|<<[^>]{1,40}>>|"
                        r"\[(?:insert\b[^\]]{0,40}|(?:first |last |full |your |candidate |applicant |company |job )?"
                        r"(?:name|title|date|company|link))\]", re.I)
_BROKEN = re.compile(r"\[object Object\]|\bundefined\b|\bNaN\b")
#: What a missing value turns into. Only judged as the whole value of a placeholder: "None of the times" is prose.
_BLANK_WORDS = {"none", "null", "undefined", "nan", "[object object]", "n/a", "nil"}
_GREETS_NOBODY = re.compile(r"^\s*(?:hi|hello|dear|hey)\s+(?:none|null|undefined|nan)\b", re.I)
_TESTING = re.compile(r"\blorem ipsum\b|\btest(?:ing)?[ ,]+test(?:ing)?\b|\basdf|\bqwerty\b|\bTODO\b|\bTKTK\b|"
                      r"\bXXX+\b|\bignore this (?:email|test)\b|\bthis is a test\b", re.I)


def words(subject: str, body: str, *, values: list[tuple[str, str]], missing: list[str]) -> list[Reason]:
    """`values`: (placeholder, what it became); `missing`: placeholders with no value that are not optional."""
    out: list[Reason] = []
    if "\r" in subject or "\n" in subject:
        out.append(Reason("header", "the subject has a line break in it", hard=True))
    if missing:
        out.append(Reason("unfilled", "nothing to fill in " + ", ".join(f"{{{{{p}}}}}" for p in missing[:5])))
    blank = [p for p, v in values if v.strip().lower() in _BLANK_WORDS]
    left = _LEFT_OVER.search(subject) or _LEFT_OVER.search(body)
    broken = _BROKEN.search(subject) or _BROKEN.search(body)
    if blank:
        out.append(Reason("unfilled", f"{{{{{blank[0]}}}}} came out as a missing value"))
    elif left or broken or _GREETS_NOBODY.search(body):
        found = left or broken
        out.append(Reason("unfilled", f"“{found.group(0)[:40]}” is still in the text" if found
                          else "the greeting has a missing name"))
    if not subject.strip():
        out.append(Reason("empty", "there is no subject", hard=True))
    if not body.strip():
        out.append(Reason("empty", "there is no text", hard=True))
    # "TODO" only in capitals: "todo" is an everyday word in Spanish.
    hit = next((h for t in (subject, body) for h in _TESTING.finditer(t)
                if h.group(0).upper() != "TODO" or h.group(0) == "TODO"), None)
    if hit or subject.strip().lower() in {"test", "testing", "subject", "hello world"}:
        out.append(Reason("test_words", f"it reads like a test (“{hit.group(0) if hit else subject.strip()}”)"))
    return out


# --- links ---------------------------------------------------------------------------------

#: Written out, or bare with a path (`evil.org/login`), which most mail apps also make pressable.
_LINK = re.compile(r"(?:https?://|www\.)[^\s<>\"']+|(?<![\w@.\-/])(?:[a-z0-9-]+\.)+[a-z]{2,24}/[^\s<>\"']+", re.I)
_PLAIN_HOST = re.compile(r"[a-z0-9.-]+")
SHORTENERS = {"bit.ly", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "buff.ly", "rebrand.ly", "cutt.ly", "shorturl.at",
              "rb.gy", "t.ly", "tiny.cc", "lnkd.in", "bl.ink", "s.id", "v.gd", "short.io", "soo.gd", "clck.ru", "qr.ae"}


def links(text: str) -> list[str]:
    """Every web link in `text`, without the punctuation that ends a sentence."""
    return [m.rstrip(".,;:!?)]}’”'\"") for m in _LINK.findall(text or "")]


def host_of(link: str) -> str:
    """The host a browser would open, or "" when the link is written so that two readers could disagree."""
    where = re.split(r"[/?#]", link.partition("://")[2] if "://" in link else link, maxsplit=1)[0]
    host = re.sub(r":\d*$", "", where).lower().rstrip(".").removeprefix("www.")
    if "\\" in link or not _PLAIN_HOST.fullmatch(host):
        return ""
    return host


def _under(host: str, allowed: str) -> bool:
    return host == allowed or host.endswith("." + allowed)


def link_reasons(text: str, *, hosts: set[str], exact: set[str]) -> list[Reason]:
    """`hosts`: declared by the app; `exact`: whole links canopy itself put there (the private link)
    or a member typed into a link field."""
    odd: list[str] = []
    for link in links(text):
        host = host_of(link)
        if any(_under(host, s) for s in SHORTENERS):
            return [Reason("shortener", f"{host} hides where a link goes: use the full link", hard=True)]
        if not host or re.fullmatch(r"[\d.]+", host) or "xn--" in host:
            return [Reason("link_odd", "a link is written in a way used to hide where it goes", hard=True)]
        if link not in exact and not any(_under(host, h) for h in hosts):
            odd.append(host)
    if odd:
        return [Reason("link", "it links to " + ", ".join(sorted(set(odd))[:3]) + ", which this app does not list")]
    return []


# --- text a visitor typed ------------------------------------------------------------------

_DOMAINISH = re.compile(r"\w{2,}\.\w{2,}|://|www|@", re.I)
_CLOCK = re.compile(r"^(?:[01]?\d|2[0-3]):[0-5]\d$")
#: Field types whose value cannot carry words of the visitor's own.
WORDLESS = ("date", "number", "bool", "enum")


def reads_as_name(value: str) -> bool:
    """A person's name, in any script: letters and their marks, and the few signs names hold."""
    v = unicodedata.normalize("NFC", value.strip())
    if not v or len(v) > 60 or len(v.split()) > 6 or _DOMAINISH.search(v):
        return False
    return all(unicodedata.category(c)[0] in "LM" or c in " '’.-,·" or c in "\u200c\u200d" for c in v)


def clock(value: str) -> bool:
    return bool(_CLOCK.match(value.strip()))


# --- passing as canopy ---------------------------------------------------------------------

_LOOKALIKE = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "@": "a", "$": "s", "а": "a", "е": "e",
                            "о": "o", "р": "p", "с": "c", "у": "y", "ο": "o", "α": "a", "ν": "v", "ρ": "p"})
_ACCOUNT = re.compile(r"\b(?:security|sign[ -]?in|log[ -]?in|password|passkey|account|verify|verification|support|admin)\b", re.I)


def _plain(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text).lower().translate(_LOOKALIKE)
    return re.sub(r"[^a-z]", "", folded)


def names_canopy(name: str) -> bool:
    return "canopy" in _plain(name)


def passes_as_canopy(sender: str, subject: str) -> list[Reason]:
    """A sender name holding canopy's, or a subject about someone's canopy account."""
    if names_canopy(sender):
        return [Reason("imitates", "the app or workspace name reads as canopy's own", hard=True)]
    if names_canopy(subject) and _ACCOUNT.search(subject):
        return [Reason("imitates", "the subject reads like canopy's own account mail", hard=True)]
    return []


# --- invites -------------------------------------------------------------------------------


def invite(*, start: dt.datetime | None, zoned: bool, now: dt.datetime) -> list[Reason]:
    """`start`: aware when the zone is known; None when the day or time could not be read."""
    if start is None:
        return [Reason("invite_time", "the date or time of the invite cannot be read: write the time as 14:30")]
    # Without a zone the time could be as late as UTC-12's: only call it past when it is past everywhere.
    if (start if zoned else start + dt.timedelta(hours=12)) < now:
        return [Reason("past", "the invite is for a time that has already passed")]
    if not zoned:
        return [Reason("invite_zone", "the invite does not say which time zone it is in")]
    return []
