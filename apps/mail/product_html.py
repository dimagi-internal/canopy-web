"""What a product's HTML mail may hold: laid-out text and links, by an allowlist. Anything else refuses the message.

Refused, never cleaned: canopy sends what the product wrote or nothing, so nobody has to guess what a reader saw. No
picture of any kind, script, form, style sheet or comment, and nothing a mail program would fetch: an address is only
ever a link's own `href`. A refusal says where and why and never quotes the message, which may hold a secret.
"""
from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser

MAX_CHARS = 50_000
"""Well under what mail programs cut off (Gmail: about 100 KB)."""

_TAGS = frozenset(
    "html head title meta body div p span a br hr h1 h2 h3 h4 h5 h6 strong b em i u s small sub sup code pre blockquote "
    "ul ol li center table caption thead tbody tfoot tr td th".split())
_ATTRS = frozenset(
    "style align valign width height bgcolor border cellpadding cellspacing colspan rowspan role lang dir title "
    "aria-label aria-hidden".split())
_TAG_ATTRS = {"a": frozenset({"href", "target", "rel"}), "meta": frozenset({"charset", "name", "content"})}
#: Only these are named in a refusal: any other "tag" may be a piece of the message itself.
_NAMED = frozenset("img picture svg video audio script style link base form input button select textarea iframe object "
                   "embed".split())

_HREF = re.compile(r"(?ai:https://|mailto:)[^\s/\x00-\x1f\x7f][^\s\x00-\x1f\x7f]*")
_NOT_NAME = re.compile(r"[^\w-]")
_CSS_CALLS = frozenset({"rgb", "rgba", "hsl", "hsla", "calc"})


class NotAllowed(ValueError):  # noqa: N818 - reads as the condition
    """This HTML may not be sent. The message is for the product's developer and quotes nothing of the HTML."""


def _style_ok(css: str) -> bool:
    """Plain declarations. A function that may fetch (`url`, `image-set`, …) is refused by not being listed, and so are
    the escapes and comments that could hide one."""
    if any(s in css for s in ("\\", "/*", "@", "<")):
        return False
    # The word before each "(", found by splitting: a pattern that looks for it takes quadratic time on a long value.
    return all(_NOT_NAME.split(before.rstrip())[-1].lower() in _CSS_CALLS for before in css.split("(")[:-1])


class _Check(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.has_text = False
        self._in_title = False

    def _no(self, why: str):
        line, column = self.getpos()
        raise NotAllowed(f"line {line}, column {column + 1}: {why}")

    def handle_starttag(self, tag, attrs):
        if tag not in _TAGS:
            self._no(f"<{tag}> is not allowed" if tag in _NAMED else "this tag is not allowed")
        self._in_title = tag == "title"
        allowed = _ATTRS | _TAG_ATTRS.get(tag, frozenset())
        for name, value in attrs:
            if name not in allowed:
                self._no(f"an attribute of this <{tag}> is not allowed")
            if name == "href" and not _HREF.fullmatch(value or ""):
                self._no("a link starts with https:// or mailto: and holds no space")
            if name == "charset" and (value or "").lower() != "utf-8":
                self._no("the charset is utf-8")
            if name == "style" and not _style_ok(value or ""):
                self._no("a style holds plain declarations only: no url(), no @ rule, no comment, no backslash")

    def handle_endtag(self, tag):
        if tag not in _TAGS:
            self._no("this closing tag is not allowed")
        self._in_title = False

    def handle_data(self, data):
        # A "<" the parser took for text is where another program could still read a tag.
        if "<" in data:
            self._no("write &lt; for a < that is text")
        self._shows(data)

    def handle_entityref(self, name):
        self._shows(unescape(f"&{name};"))

    def handle_charref(self, name):
        self._shows(unescape(f"&#{name};"))

    def _shows(self, text: str):
        self.has_text = self.has_text or (not self._in_title and bool(text.strip()))

    def handle_comment(self, data):
        self._no("comments are not allowed")

    def handle_decl(self, decl):
        if decl.strip().lower() != "doctype html":
            self._no("the only declaration allowed is <!DOCTYPE html>")

    def handle_pi(self, data):
        self._no("processing instructions are not allowed")

    def unknown_decl(self, data):
        self._no("the only declaration allowed is <!DOCTYPE html>")


def check(html: str) -> None:
    """Raises `NotAllowed` unless every part of `html` is on the list and it says something."""
    parser = _Check()
    try:
        parser.feed(html)
        unread = parser.rawdata
        parser.close()
    except NotAllowed:
        raise
    except ValueError:  # Python reads no number of thousands of digits, as in `&#999…`
        raise NotAllowed("a character reference is too long") from None
    if "<" in unread:
        raise NotAllowed("the last tag is not closed")
    if not parser.has_text:
        raise NotAllowed("it shows no text")
