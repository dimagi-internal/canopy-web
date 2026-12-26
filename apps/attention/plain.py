"""The words a person is never sent.

An alert's title and body, and what an agent asks of a person, are read by someone who does not know
how canopy works, often on a phone. They say what happened and what to do. `jargon` finds the words
that only mean something to whoever builds it; what they say belongs in the alert's `details`.

`tests/test_alerts_plain_words.py` holds every alert source to it, and a hand-off an agent writes is
refused with what was found (`refuse_jargon`), so it is written again rather than sent.
"""
from __future__ import annotations

import re

#: Canopy's own machinery, and what to say instead.
INSTEAD = {
    "runner": "computer", "box": "computer", "fleet": "shared computers", "turn": "request, or work",
    "vault key": "access to its saved logins", "credential": "login", "wrap": "access",
    "keeper": "canopy", "routing": "which computer it uses", "bootstrap": "restart", "heartbeat": "offline",
    "repo": "project", "sha": "version", "p95": "the slowest", "p50": "usually", "dpop": "security check",
    "ecdh": "encryption", "rsa": "encryption", "thumbprint": "code", "stderr": "error",
    "traceback": "error", "endpoint": "page", "payload": "message", "idempotency": "repeat", "webhook": "message",
}
_WORDS = re.compile(r"(?<![\w-])(" + "|".join(sorted(map(re.escape, INSTEAD), key=len, reverse=True)) + r")(?:s|es)?(?![\w-])", re.I)
#: Code, whatever it says: `backticks`, snake_case, a.dotted.path(), ErrorNames, a commit's or a turn's id.
_CODE = re.compile(r"`[^`]+`|\b[a-z0-9]+(?:_[a-z0-9]+)+\b|\b\w+\(\)|\b[A-Z][a-z]+(?:[A-Z][a-z]+)*(?:Error|Exception)\b"
                   r"|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b"
                   r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f-]{20,}\b")
#: Where a name is not the sentence's own: a link, an address, something quoted, a computer's or person's login name.
_NAMES = re.compile(r"https?://\S+|\S+@\S+|“[^”]*”|\"[^\"]*\"")


#: "Turn it on" is English; "a turn" is not. The verb follows a word only a verb follows, or comes before its object
#: or particle, unless an article or the like in front of it makes it the noun ("the turn on that computer").
_TURN_THE_VERB = re.compile(
    r"\b(?:to|will|would|can|could|should|must|may|might|we|you|they|please|don't|not|never) turn\b|\bin turn\b"
    r"|(?:\b(?P<noun>an?|the|this|that|its|his|her|their|your|our|my|each|every|one|last|next|first|\w+ed) )?"
    r"\bturns? (?:(?:\w+ ){0,4}?(?:on|off)|out|into|up|down|over|around|back|away|it|this|that|them|the|an?|your|their|"
    r"its|these|those)\b", re.I)


def _without_the_verb(text: str) -> str:
    return _TURN_THE_VERB.sub(lambda m: m.group(0) if m.group("noun") else " ", text)


def jargon(text: str) -> list[str]:
    """The words of `text` a person should not have to know, in order, once each."""
    said = _without_the_verb(_NAMES.sub(" ", text or ""))
    found = sorted([(m.start(), m.group(0)) for p in (_WORDS, _CODE) for m in p.finditer(said)])
    return list(dict.fromkeys(word for _, word in found))


def refuse_jargon(text: str) -> None:
    """ValueError naming the words, for a line an agent wrote for a person."""
    found = jargon(text)
    if found:
        better = [f"{w} ({INSTEAD[k]})" if (k := w.lower().rstrip("s")) in INSTEAD else w for w in found]
        raise ValueError("write it for someone who does not know how canopy works: what happened to them and the one "
                         "thing to do. Take out: " + ", ".join(better) + ". Put a name that must stay in quotes")
