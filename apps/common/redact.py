"""Best-effort secret scrubbing for shared transcripts and for every learning read (`apps/brain`).

Lives here, below every app; `apps/session_sharing/redact.py` re-exports it.

Transcripts routinely contain API keys, tokens, ``.env`` values, and
``Authorization`` and ``Cookie`` headers. Before a session is persisted (and therefore
shareable), every turn's ``plaintext`` and every string leaf of its
structured ``content`` is run through this scrub.

This is deliberately conservative: it targets well-known *shaped* secrets
(provider key prefixes, JWTs, private-key blocks) plus assignment-style
``KEY = secret`` lines for sensitive-looking names. It does NOT do generic
high-entropy detection — that mangles ordinary code and prose and erodes
trust in the output. It is best-effort, not a guarantee; the docs and the
visibility gate say so.

Each redaction substitutes a ``‹redacted:<kind>›`` marker and is counted.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

_MARK = "‹redacted:{kind}›"


def _whole(kind: str) -> Callable[[re.Match], str]:
    marker = _MARK.format(kind=kind)
    return lambda _m: marker


def _keep_prefix(kind: str, group: int = 1) -> Callable[[re.Match], str]:
    """Redact the secret but keep the labelling prefix group intact."""
    marker = _MARK.format(kind=kind)

    def _sub(m: re.Match) -> str:
        return f"{m.group(group)}{marker}"

    return _sub


#: Where a name starts: not inside a word, but also right after a line break written `\n` (a file in a JSON string).
_START = r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"
#: A quote, perhaps escaped (`\"`): a tool result often holds a file inside a JSON string.
_Q = r"\\{0,8}['\"]"

#: A name that says its value is a secret, whatever its case. Atomic, so a long word that repeats `TOKEN` and is
#: never assigned costs one pass: no other split of the same word is tried.
_SECRET_NAME = (r"(?>[A-Za-z0-9_]*?(?:SECRET|TOKEN|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE[_-]?KEY|ACCESS[_-]?KEY))"
                r"[A-Za-z0-9_]*+(?:-KEY[A-Za-z0-9_]*+)?")
#: Any other setting named `..._KEY` in capitals, or a kind of key that is always secret. Most keys in code are not
#: secrets (`cache_key`, `STORE_KEY = "app:view"`), so its value must be long and mix letters and digits.
_KEY_NAME = (r"(?:(?-i:[A-Z][A-Z0-9_]*+(?:(?<=_KEY)|(?<=_KEYS)|(?<=_KEY_V[0-9])|(?<=_KEY_OLD)|(?<=_KEY_NEW)))"
             r"|(?>[A-Za-z0-9_]*?(?:encryption|signing|fernet|hmac|master)[_-]?key)s?(?![A-Za-z0-9_]))")
#: The cookie that signs a person in, under the names servers give it. `sessionId` and `session_id` are left out:
#: in a transcript they name a conversation.
_SESSION_NAME = r"(?-i:(?>[A-Za-z0-9_]*?(?:sessionid|PHPSESSID|JSESSIONID))[A-Za-z0-9_]*+|connect\.sid)"

#: An auth key, however its name is written: `x.formplayerAuthKey`, `formplayer.auth.key`, `auth-key`, `AUTHKEY`, `-Dapp.authKey`.
_AUTH_NAME = r"(?>[A-Za-z0-9_.-]*?auth[._-]?key)(?:s|_(?:old|new|v?[0-9]))?(?![A-Za-z0-9_-])"

_AUTH_WORD = re.compile(_AUTH_NAME, re.IGNORECASE)
_SECRET_WORD = re.compile(_SECRET_NAME, re.IGNORECASE)
_KEY_WORD = re.compile(_KEY_NAME, re.IGNORECASE)
_SESSION_WORD = re.compile(_SESSION_NAME)
_COOKIE_HEADER = re.compile(r"(?:set-)?cookie", re.IGNORECASE)
#: A cookie or form field worth hiding where a tool lists names beside values (`storageState`, HAR, a hidden input).
_COOKIE_WORD = re.compile(r".*(?:sess(?:ion)?id|session|csrf|xsrf|jwt|login|auth(?!or)|\bsid).*", re.IGNORECASE)

#: A word no sentence holds: a digit between letters, a letter between digits, or a symbol inside it.
_ODD_WORD = re.compile(r"[A-Za-z]\d+[A-Za-z]|\d[A-Za-z]+\d|\w[$^&*#~|!%]+\w")
#: A setting whose whole name is the secret: plain words in it are a passphrase, unless they talk about one.
_PASSPHRASE_NAME = re.compile(r"[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|SECRET_KEY)")
_ABOUT_A_SECRET = re.compile(r"password|secret|token|key|please|enter", re.IGNORECASE)


def _assigned(m: re.Match) -> str:
    """An assignment with its value replaced: the name, the operator and the quotes stay."""
    return f"{m.group(1)}{m.group(2)}{_MARK.format(kind='secret')}{m.group(4)}"


def _mixed(value: str) -> bool:
    return bool(re.search(r"[0-9]", value) and re.search(r"[A-Za-z]", value))


def _is_secret(name: str, value: str) -> bool:
    """Whether the quoted `value` of a secret `name` is one. An unbroken string is; words may be a sentence
    (`"password": "Enter your password"`)."""
    if len(value) < 6 or value.startswith("‹"):
        return False
    if not re.search(r"\s", value):
        return True
    if _PASSPHRASE_NAME.fullmatch(name) and not _ABOUT_A_SECRET.search(value):
        return True
    return len(value) <= 200 and bool(_ODD_WORD.search(value))


#: What stands where a value would be: a type, a placeholder, nothing.
_NO_VALUE = re.compile(r"<.*|\$[A-Za-z_{(].*|\{.*\}\W*|\W*|x+|your.*|‹.*|(?:str|string|bytes|text|number|int|any|none|null|nil|undefined|true"
                       r"|false|required|optional|value|object|boolean|bool|integer|list|dict|uuid|key)\W*"
                       r"|%(?:[-\d.]*[a-z]|\([^)]*\)?[a-z]?)\W*"
                       # A word that says how the value stands.
                       r"|\W*(?:(?:not|un|is|was)?[ _-]?(?:set|missing|configured|changed|rotated|redacted|present|defined)|absent|empty|hidden|masked"
                       r"|removed|revoked|expired|invalid|not)\W*", re.IGNORECASE)
#: Code that reads the value from somewhere: a call or an index, a name with dots, a constant.
_CALL = re.compile(r"[A-Za-z_][\w.]*[(\[](?:.*[)\]][;,`]*)?")
_ATTRIBUTE = re.compile(r"[A-Za-z_]\w*(?:\??\.[A-Za-z_]\w*)+")
_CONSTANT = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
#: A variable handed on: `my_key2`, `authKey`.
_VARIABLE = re.compile(r"[a-z]+\d{0,2}(?:_[a-z]+\d{0,2})+|[a-z][A-Za-z]*(?:[Kk]ey|[Tt]oken|[Ss]ecret)[A-Za-z]*\d{0,2}")
#: A class named as a type: `SecretStr`.
_TYPE = re.compile(r"(?:[A-Z][a-z]+){2,}")
_CODE_ROOT = re.compile(r"(?:self|this|settings|os|process|config|conf|env|args|options|request|django)\??\.")


def _is_a_setting(name: str) -> bool:
    return name.rsplit(".", 1)[-1].isupper()


def _is_auth_key(name: str, value: str) -> bool:
    """Whether the quoted or separate `value` of an auth key is one: anything but a placeholder, short and plain words too.
    Words with spaces may describe the field, except under a setting's name in capitals."""
    if _NO_VALUE.fullmatch(value):
        return False
    return not re.search(r"\s", value) or _is_a_setting(name) or bool(_ODD_WORD.search(value))


def _is_bare_auth_key(m: re.Match) -> bool:
    """The same with no quotes around it, where it may be code: `auth_key=auth_key`, `authKey: string`, `AUTH_KEY = env(...)`."""
    name, value, spaced = m["name"], m["value"].lstrip("[("), bool(re.search(r"\s", m["op"]))
    after = m.string[m.end():m.end() + 200]
    if _NO_VALUE.fullmatch(re.split(r"[,;](?=[\w.-]+=)", value)[0]) or _is_code(value, spaced):
        return False
    if value.isalpha() and ":" in m["op"] and re.match(r"[ \t]+\w", after):
        return False                                             # a sentence: `AUTH_KEY: the key that ...`
    before = m.string[max(0, m.start() - 80):m.start()]
    first = not spaced and bool(re.search(r"(?:\A|[\r\n?&]|\\[nrt]|export )\Z", before))
    if (spaced or not first and not name.isupper()) and re.match(r"[A-Za-z_][\w.]*[(\[]", value) \
            and re.match(r",\s|[)\]]", after):
        return False                                             # a call, cut at its first space or its end
    if name.isupper() or first or re.search(r"[.-]", name) and not _CODE_ROOT.match(name):
        return True
    if not spaced and _VARIABLE.fullmatch(value) and re.match(r"\s*[,)]", after):
        return False                                             # an argument: `f(auth_key=my_key2)`
    if _is_yaml(m["op"], before, name, after) and not _TYPE.fullmatch(value) and value != name:
        return True
    return len(value) >= 6 and _mixed(value)


def _is_code(value: str, spaced: bool) -> bool:
    return bool(_CALL.fullmatch(value) or _ATTRIBUTE.fullmatch(value) and (spaced or _CODE_ROOT.match(value)) or spaced and _CONSTANT.fullmatch(value))


def _is_yaml(op: str, before: str, name: str, after: str) -> bool:
    """`some_auth_key: word` alone on its line, perhaps after a line number or a diff's mark, or with a comment."""
    return (name.islower() and bool(re.fullmatch(r"[ \t]*:[ \t]+", op))
            and bool(re.search(r"(?:(?:\A|[\r\n]|\\[nr])[+>]?|\d[:\-\t→])[ \t]*(?:-[ \t]+)?\Z", before))
            and bool(re.match(r"[ \t]*(?:\Z|[\r\n]|\\[nr]|\\{0,8}['\"]|[ \t]#)", after)))


def _says_secret(name: str) -> bool:
    return bool(_SECRET_WORD.fullmatch(name) or _KEY_WORD.fullmatch(name) or _AUTH_WORD.fullmatch(name))


def _is_listed_secret(name: str, value: str) -> bool:
    """The same for `{"name": ..., "value": ...}`, where counts, types and dates are common values. A parameter
    store's name is a path (`/app/DB_PASSWORD`)."""
    name = name.rsplit("/", 1)[-1]
    if _AUTH_WORD.fullmatch(name):
        return _is_auth_key(name, value)
    if re.fullmatch(r"[\d.,]+|string|number|boolean|integer|object|\d{4}-\d\d-\d\d.*", value):
        return False
    if _SECRET_WORD.fullmatch(name) or _COOKIE_HEADER.fullmatch(name):
        return _is_secret(name, value)
    if re.search(r"\s", value) or value.startswith("‹") or not _mixed(value):
        return False
    return len(value) >= 16 and bool(_KEY_WORD.fullmatch(name) or _COOKIE_WORD.fullmatch(name))


def _is_listed(m: re.Match) -> bool:
    """A name and its value listed apart. A pair called `key` is any record's, so its name must say more."""
    if m["pair"].lower() == "key" and not _says_secret(m["name"]):
        return False
    return _is_listed_secret(m["name"], m["value"])


def _in_a_bracket(m: re.Match) -> bool:
    """A list under a secret's name may hold paths, class names or labels: those have a digit or two at most."""
    return len(re.findall(r"\d", m["value"])) >= 3 and _mixed(m["value"])


def _hide_value(pattern: str, accept: Callable[[re.Match], bool]) -> Callable[[str], tuple[str, int]]:
    """Hide the group `value` wherever `accept` says so. A match it turns down is not consumed: the search goes on
    from its value, so a secret inside that is still found. Every part that can be turned down is bounded."""
    compiled = re.compile(pattern, re.IGNORECASE)

    def _rule(text: str) -> tuple[str, int]:
        out: list[str] = []
        done = at = n = 0
        while m := compiled.search(text, at):
            start, at = m.span("value")
            if accept(m):
                out += [text[done:start], _MARK.format(kind="secret")]
                done, n = at, n + 1
            else:
                at = max(start, m.start() + 1)
        return ("".join([*out, text[done:]]), n) if n else (text, 0)

    return _rule


#: A quoted value: up to the quote that opened it (one escaped more deeply is part of the value, and so is the shell's
#: `'"'"'`), or to the end of the line where the output was cut. With spaces in it, it must be short and closed.
_CHAR = r"(?:'\"'\"'|(?!(?<!\\)(?P=q))"
_QUOTED = (r"(?P<q>" + _Q + r")(?P<value>" + _CHAR + r"\S)*+(?=(?P=q)|[\r\n]|\Z)"
           r"|" + _CHAR + r"[^\r\n]){0,200}+(?=(?P=q)))")

#: What reads a setting, so that its other argument is the setting's fallback value.
_READS_A_SETTING = re.compile(r"(?:environ\.get|getenv|env(?:\.\w+)?|config|setdefault|setenv)\Z")


def _is_fallback(m: re.Match) -> bool:
    """The value a program falls back to for a secret: `env("X", default="...")`, `process.env.X || "..."`."""
    value = m["value"]
    if len(value) < 6 or re.search(r"\s", value) or value.startswith(("‹", "http://", "https://")):
        return False
    groups = m.groupdict()
    if "call" in groups and not (groups["setting"] or groups["default"]):
        return False                                             # `SECRET_KEY = env("X")`: the setting's name
    call = groups.get("call") or m.string[max(0, m.start() - 40):m.start()]
    if groups.get("default") or _READS_A_SETTING.search(call):
        return True
    return len(value) >= 8 and bool(_ODD_WORD.search(value))


#: A name the rules for secret names already cover, whatever characters its value holds.
_NOT_SECRET_NAME = "(?!" + _SECRET_NAME + ")"
_MIXED = r"(?=[^\s'\"]{0,200}[0-9])(?=[^\s'\"]{0,200}[A-Za-z])"
_DEFAULT = r"(?P<default>[^\n()'\"]{0,100}?\bdefault\s*=\s*)?"

#: Where such a name starts; also right after a line break written out, as in JSON (`\nAUTH_KEY=...`).
_AUTH_START = r"(?:(?<![A-Za-z0-9_.-])(?!(?<=\\)[nrt])|(?<=\\[nrt]))"

#: A bracket after an auth key's name, a line that goes on below it, or YAML's block below it.
_AUTH_LIST = re.compile(_AUTH_START + "(?P<name>" + _AUTH_NAME + ")(?:" + _Q + r"(?:\s*\])?)?[ \t]*(?:(?::[ \t]*[\w.\[\]| ]{1,40})?=>?|(?P<colon>:))[ \t]*"
                        r"(?:(?P<open>[(\[])|\\{1,8}(?:\r?\n|n)|(?(colon)(?P<block>[|>][-+]?)?[ \t]*(?=[\r\n]|\\[nr])|(?!)))", re.IGNORECASE)
_LIST_GAP = re.compile(r"(?:[\s,]|\\{1,8}[nrt]|#[^\r\n\\]*+)*+")
_LIST_QUOTED = re.compile("[bru]{0,2}" + _QUOTED + _Q, re.IGNORECASE)
_LIST_BARE = re.compile(r"(?P<value>[^\s'\"\\‹,()\[\]{}#]++)(?=\s*(?:[,)\]#]|\Z)|[ \t]*(?:[\r\n]|\\[nr]))")
_YAML_ITEM = re.compile(r"(?:\s|\\[nr])*+(?P<dash>-[ \t]+)?(?:" + _Q + r")?(?P<value>[^\s'\"\\‹,()\[\]{}#]++)(?:" + _Q + r")?(?=[ \t]*(?:\Z|[\r\n]|\\[nr]|[ \t]#[^\r\n]*))")


def _hide_auth_lists(text: str) -> tuple[str, int]:
    """Every value in a bracket after an auth key's name, or on the lines below it. It stops at the first thing that is no
    value (a call, a name with dots), and goes on from there."""
    out: list[str] = []
    done = at = n = 0
    while m := _AUTH_LIST.search(text, at):
        at = m.end()
        yaml = bool(m["colon"]) and not m["open"]
        while True:
            if yaml:
                item = _YAML_ITEM.match(text, at)
                if item is None or not (item["dash"] or m["block"]):
                    break
            else:
                at = _LIST_GAP.match(text, at).end()
                item = _LIST_QUOTED.match(text, at) or _LIST_BARE.match(text, at)
                if item is None:
                    break
            value, bare = item["value"], not yaml and "q" not in item.groupdict()
            hide = _is_auth_key(m["name"], value) and not _CONSTANT.fullmatch(value)
            if bare:
                plain = bool(m["colon"]) and (m["name"].islower() or m["name"].isupper())
                hide = hide and not _is_code(value, True) and not _VARIABLE.fullmatch(value) and (plain or len(value) >= 6 and _mixed(value))
            if hide:
                out += [text[done:item.start("value")], _MARK.format(kind="secret")]
                done, n = item.end("value"), n + 1
            at = item.end()
            if not (m["open"] or yaml and item["dash"]):
                break
    return ("".join([*out, text[done:]]), n) if n else (text, 0)


_NAMED_RULES = [
    _hide_auth_lists,
    # An auth key, in quotes and without.
    _hide_value(_AUTH_START + "(?P<name>" + _AUTH_NAME + ")(?:" + _Q + r"(?:\s*\])?)?\s*(?::[ \t]*[\w.\[\]| ]{1,40}=|=>|:=|[:=])\s*[bru]{0,2}"
                + _QUOTED, lambda m: _is_auth_key(m["name"], m["value"])),
    _hide_value(_AUTH_START + "(?P<name>" + _AUTH_NAME + r")(?P<op>[ \t]*[:=][ \t]*)(?P<value>(?![=>])"
                r"(?:[^\s'\"\\‹,;&)\]}]|[,;)\]}](?=[^\s'\"\\‹])|&(?![\w.-]{1,60}=))++)", _is_bare_auth_key),
    # The same beside its name with no `=` or `:`, as the fallback of a setting, and as a flag.
    _hide_value(r"\b(?:ENV|ARG|setx|setenv|set\s+-g?x)[ \t]+(?P<name>" + _AUTH_NAME + r")[ \t]+(?:" + _Q + r")?(?P<value>[^\s'\"\\‹]++)",
                lambda m: _is_auth_key(m["name"], m["value"]) and not _CALL.fullmatch(m["value"])),
    _hide_value(r"(?:\A|[\r\n])?[|│][ \t]*(?P<name>" + _AUTH_NAME + r")[ \t]*[|│][ \t]*(?P<value>[^\s'\"|│‹]++)",
                lambda m: len(m["value"]) >= 6 and _mixed(m["value"])),
    _hide_value("<(?P<name>" + _AUTH_NAME + r")>(?P<value>[^\s<‹]++)(?=</)", lambda m: _is_auth_key(m["name"], m["value"])),
    _hide_value(r"(?:(?<=\w)\(\s*" + _Q + "(?P<name>" + _AUTH_NAME + ")" + _Q + r"\s*,\s*(?:default\s*=\s*)?|" + _AUTH_START
                + "(?P<read>" + _AUTH_NAME + ")(?:" + _Q + r")?[\])]{0,2}\s*(?:\bor\b|\|\||\?\?)\s*)" + _QUOTED,
                lambda m: _is_auth_key(m["name"] or m["read"], m["value"])
                and (_is_a_setting(m["name"] or m["read"]) or _mixed(m["value"]))),
    _hide_value(r"(?<![A-Za-z0-9-])--(?P<name>" + _AUTH_NAME + r")(?P<op>[ =])(?:" + _Q + r")?(?P<value>[^\s'\"\\‹$<{-][^\s'\"\\‹]*+)",
                lambda m: not _NO_VALUE.fullmatch(m["value"]) and (m["op"] == "=" or _mixed(m["value"]))),
    # `NAME = "value"`, `"NAME": "value"`, `environ["NAME"] = "value"`, `NAME: str = b"value"`, `NAME => 'value'`.
    _hide_value(_START + "(?P<name>" + _SECRET_NAME + ")(?:" + _Q + r"(?P<item>\s*\])?)?\s*"
                r"(?::[ \t]*[\w.\[\]| ]{1,40}=|=>|:=|[:=])\s*[bru]{0,2}" + _QUOTED,
                lambda m: _is_secret(m["name"], m["value"]) and (
                    not m["item"] or bool(re.search(r"\[\s*\\*['\"]\Z", m.string[max(0, m.start() - 12):m.start()])))),
    # No quote around it, but one inside: `NAME=ab"cd`. Without a digit it may be a word (`password: can't be blank`).
    _hide_value(_START + _SECRET_NAME + r"\s*[:=]\s*(?![bruf]{1,2}['\"])"
                r"(?=\S{0,200}[0-9])(?P<value>[^\s'\"‹(\[{]{0,199}(?<=[A-Za-z0-9])['\"](?=[A-Za-z0-9])"
                r"(?:[^\s'\"‹]|(?<=[A-Za-z0-9])['\"](?=[A-Za-z0-9]))*+)", lambda m: len(m["value"]) >= 6),
    # The other keys (`_KEY_NAME`). In quotes the value may hold brackets and commas; without, those are code, and so is
    # a call (`signing_key=Ed25519PrivateKey.generate()`).
    _hide_value(_START + _NOT_SECRET_NAME + _KEY_NAME + "(?:" + _Q + r")?\s*[:=]\s*(?P<q>" + _Q + ")" + _MIXED
                + r"(?P<value>[^\s'\"\\:{}‹]{16,})(?P=q)", lambda _m: True),
    _hide_value(_START + _NOT_SECRET_NAME + "(?P<name>" + _KEY_NAME + ")(?:" + _Q
                + r")?\s*[:=]\s*(?P<q>" + _Q + "|)" + _MIXED
                + r"(?P<value>[A-Za-z0-9+/=_.~!@#$%^&*-]{16,})(?P=q)",
                lambda m: m.string[m.end():m.end() + 1] != "(" or len(m["value"]) > 200
                or m["name"].isupper() and not _ATTRIBUTE.fullmatch(m["value"])),
    # The fallback: `get("NAME", "value")`, `NAME = env("X", default="value")`, `NAME") or "value"`.
    _hide_value(r"(?<=\w)\(\s*" + _Q + "(?:" + _SECRET_NAME + "|" + _KEY_NAME + "|" + _SESSION_NAME + ")" + _Q
                + r"\s*,\s*" + _DEFAULT + _QUOTED, _is_fallback),
    _hide_value(_START + _SECRET_NAME + r"\s*(?::[\w ]{1,20})?=\s*(?P<call>[\w.]{1,60})\(\s*(?P<setting>" + _Q
                + r"[^'\"\n]{0,80}" + _Q + r"\s*,\s*)?" + _DEFAULT + _QUOTED, _is_fallback),
    _hide_value(_START + _SECRET_NAME + "(?:" + _Q + r")?[\])]{0,2}\s*(?:\bor\b|\|\||\?\?)\s*" + _QUOTED, _is_fallback),
    # A name and its value listed apart: a task definition, a browser's cookies, a hidden field, YAML.
    _hide_value(_START + "(?P<pair>name|key)(?:" + _Q + r")?\s*[:=]\s*" + _Q + "(?P<name>[A-Za-z0-9_./-]{1,100})" + _Q
                + r"(?:(?!\b(?:name|key)\b)[^{}<>]){0,200}?\bvalue(?:" + _Q + r")?\s*[:=]\s*" + _QUOTED,
                _is_listed),
    _hide_value(r"\bvalue" + _Q + r"\s*:\s*" + _QUOTED + _Q + r"[^{}<>]{0,200}?" + _Q + "(?P<pair>name|key)" + _Q
                + r"\s*:\s*" + _Q + "(?P<name>[A-Za-z0-9_./-]{1,100})" + _Q, _is_listed),
    _hide_value(_START + r"name:[ \t]*(?P<name>[A-Za-z0-9_.-]{1,100})[ \t]*(?:\r?\n|\\n)[ \t]*value:[ \t]*"
                "(?:" + _Q + r")?(?P<value>[^\s'\"\\]{6,}+)",
                lambda m: (_mixed(m["value"]) or bool(_AUTH_WORD.fullmatch(m["name"]))) and _is_listed_secret(m["name"], m["value"])),
    # In a bracket, a triple quote or a backtick on the same line: `NAME = ("value")`, `NAMES = ["value"]`.
    _hide_value(_START + _SECRET_NAME + "(?:" + _Q + r")?\s*[:=]\s*"
                r"(?:[(\[]\s*[bru]{0,2}(?:" + _Q + r"){1,3}|[bru]{0,2}(?:(?:\\{0,8}\"){3}|(?:\\{0,8}'){3}|`))"
                r"(?P<value>(?!--|\(\?)[^\s'\"\\`‹]{8,}+)", _in_a_bracket),
    # The value on the line below its name: a YAML block, a Python bracket.
    _hide_value(_START + _SECRET_NAME + r"(?::[ \t]*[|>][-+]?|\s*=\s*\()[ \t]*(?:\r?\n|\\n)[ \t]*[bru]{0,2}(?:" + _Q
                + r")?(?P<value>[^\s'\"\\‹]{6,}+)", lambda m: _mixed(m["value"])),
    # Beside its name with no `=` or `:`: a table's cells, `ENV NAME value`, `--password value`, a pair, an element.
    _hide_value(r"(?:(?P<cell>[|│]\s*|\A|[\r\n])|\b(?:ENV|ARG|setx|setenv|set\s+-g?x)\s+)" + _SECRET_NAME
                + r"(?(cell)(?:[ \t]*[|│][ \t]*|\t[ \t]*)|\s+)(?P<value>[^\s'\"|│‹]{8,}+)", lambda m: _mixed(m["value"])),
    _hide_value(r"(?<![A-Za-z0-9-])--(?>[a-z0-9-]*?(?:secret|token|password|passwd|api-key|private-key|access-key|auth-key))"
                r"[a-z0-9-]*+[ =]\s*(?:" + _Q + r")?(?P<value>[^\s'\"\\‹$<{/-][^\s'\"\\‹]{7,}+)", lambda m: _mixed(m["value"])),
    _hide_value(r"(?<=[(\[])\s*" + _Q + "(?P<name>" + _SECRET_NAME + ")" + _Q + r"\s*,\s*" + _QUOTED,
                lambda m: m["name"].isupper() and len(m["value"]) >= 8 and _mixed(m["value"]) and not re.search(r"\s", m["value"])),
    _hide_value("<(?P<name>" + _SECRET_NAME + r")>(?P<value>[^\s<‹]{6,}+)(?=</)", lambda m: _mixed(m["value"])),
    # Shorter names for a password, in capitals only.
    _hide_value(_START + r"(?-i:[A-Z][A-Z0-9_]*+(?:(?<=_PASS)|(?<=_PWD)|(?<=_SALT)))(?:" + _Q + r")?\s*[:=]\s*(?:" + _Q
                + r")?(?P<value>[^\s'\"\\‹/][^\s'\"\\‹]{5,}+)", lambda m: _mixed(m["value"])),
    # A key or a one-time code in an address.
    _hide_value(r"[?&](?:key|code|sig|signature|auth)=(?P<value>[A-Za-z0-9._~%+/-]{16,}+)", lambda m: _mixed(m["value"])),
]


# --- cookies: every cookie's value in a header goes, the names and attributes stay ---

_COOKIE_ATTRIBUTES = {"path", "domain", "expires", "max-age", "samesite", "priority", "version", "comment"}
#: What stands for a value in documentation and templates.
_PLACEHOLDER = re.compile(r"<.*|\$[A-Za-z_{(].*|\{.*\}\W*|\W*|x+|str|none|null|true|false|value\d?|your.*|‹.*",
                          re.IGNORECASE)
_COOKIE_PAIR = re.compile(r"((?:\A|[;,])\s*)([^\s=;,'\"\\]{1,120})="
                          r"(\\{0,8}\"[^\"\s;]*\"?|(?:[^\s;,\"\\]|,(?=[^\s\"\\]))*)")
#: From the first `name=` to the end of the line or the quote that closes the header.
_COOKIES = (r"([A-Za-z0-9_!#$%&*+.^`|~-]{1,120}="
            r"(?:(?<==)\\{0,8}\"[^\"\s;]*+\"|[^\r\n'\"\\]|(?<=[A-Za-z0-9])['\"](?=[A-Za-z0-9%]))*+)")
_COOKIE_LINE = re.compile(
    "(" + _START + r"(?:(?:set-)?cookie(?:[ \t]*:[ \t]*|" + _Q + r"\s*(?:=>|[:,])\s*)|HTTP_COOKIE" "(?:" + _Q + r")?\s*[:=]\s*)"
    "(?:b?" + _Q + r")?|--cookie[ =](?:" + _Q + r")?|<Cookie[ ]|"
    r"\bdocument\.cookie\s*=\s*(?:" + _Q + r"|`)|(?P<b>\s-[A-Za-z]{0,8}b(?:\s*" + _Q + r"|\s+)))" + _COOKIES, re.IGNORECASE)
#: Several headers in one list, as Node prints them: `'set-cookie': ['a=...', 'b=...']`.
_COOKIE_LIST = re.compile("(cookie" + _Q + r"\s*:\s*\[)([^\]]*+)", re.IGNORECASE)
_COOKIE_ITEM = re.compile("(" + _Q + ")" + _COOKIES)


#: A header alone on its line, read to the line's end whatever quotes its values hold.
_COOKIE_ALONE = re.compile(r"(?m)^([ \t>*<←→-]{0,40}(?:set-)?cookie:[ \t]*)([^\r\n]+)$", re.IGNORECASE)
#: `cookies={'name': 'value'}`, whatever the names.
_COOKIE_DICT = re.compile(r"\bcookies[ \t]*[=:][ \t]*\{[^{}]{1,4000}\}", re.IGNORECASE)
_DICT_VALUE = re.compile("(:[ \t]*" + _Q + ")([^\\s'\"\\\\‹]{12,}+)(?=" + _Q + ")")


def _hide_alone(m: re.Match) -> str:
    """Each cookie of a header alone on its line; one with no name is hidden whole."""
    parts = m.group(2).split(";")
    for i, part in enumerate(parts):
        name, eq, value = part.partition("=")
        bare = (value if eq else name).strip().strip("'\"")
        if (eq and (name.strip().lower() in _COOKIE_ATTRIBUTES or re.search(r"\s", name.strip()))) or (
                not eq and i) or re.search(r"\s", bare) or not (len(bare) >= 16 and _mixed(bare)) or "‹" in bare:
            continue
        parts[i] = (name + eq if eq else "") + _MARK.format(kind="cookie")
    return m.group(1) + ";".join(parts)


def _hide_cookies(header: str) -> tuple[str, int]:
    """A cookie header's value with each cookie's value replaced."""
    hidden = 0

    def _sub(m: re.Match) -> str:
        nonlocal hidden
        value = m.group(3).strip('\\"')
        if len(value) < 4 or m.group(2).lower() in _COOKIE_ATTRIBUTES or _PLACEHOLDER.fullmatch(value):
            return m.group(0)
        hidden += 1
        return f"{m.group(1)}{m.group(2)}={_MARK.format(kind='cookie')}"

    return _COOKIE_PAIR.sub(_sub, header), hidden


def _cookie_headers(text: str) -> tuple[str, int]:
    total = 0

    def _header(m: re.Match) -> str:
        nonlocal total
        # `-b` is a cookie only to curl, not to git or to what curl's output is piped to.
        if m.re is _COOKIE_LINE and m["b"]:
            before = m.string[max(0, m.start() - 2000):m.start()]
            if before.rfind("curl") <= max(before.rfind("git "), before.rfind("| ")):
                return m.group(0)
        cookies, n = _hide_cookies(m.group(m.lastindex))
        total += n
        return m.group(1) + cookies

    def _count(rule: re.Pattern, sub: Callable[[re.Match], str], text: str) -> str:
        nonlocal total
        out = rule.sub(sub, text)
        total += out.count("‹redacted:cookie›") - text.count("‹redacted:cookie›")
        return out

    text = _count(_COOKIE_ALONE, _hide_alone, text)
    text = _count(_COOKIE_DICT, lambda m: _DICT_VALUE.sub(
        lambda v: v.group(1) + _MARK.format(kind="cookie") if _mixed(v.group(2)) else v.group(0), m.group(0)), text)
    text = _COOKIE_LIST.sub(lambda m: m.group(1) + _COOKIE_ITEM.sub(_header, m.group(2)), text)
    return _COOKIE_LINE.sub(_header, text), total


_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL)
_PRIVATE_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")


def _private_keys(text: str) -> tuple[str, int]:
    """PEM private-key blocks (any flavour), looked for only up to the last END: a BEGIN with none after it would
    be searched to the end of the text, each time."""
    end = 0
    for m in _PRIVATE_KEY_END.finditer(text):
        end = m.end()
    head, n = _PRIVATE_KEY.subn(_whole("private-key"), text[:end])
    return head + text[end:], n


#: The header, as a line, a dict's key or a tuple's first half.
_AUTHORIZATION = r"(\bauthorization(?:" + _Q + r")?\s*[:=,]\s*(?:b?" + _Q + ")?"

# (compiled pattern, substitution) — applied IN ORDER.
#
# Ordering matters: private-key blocks, cookies and the named rules above run first
# (`_RULES`); the single-line ``KEY = value`` assignment runs next so a secret that
# lives in an assignment (``TOKEN=ghp_…``) is redacted as one unit and the
# shaped-secret patterns below don't fire a *second* time on the same value.
_PATTERNS: list[tuple[re.Pattern[str], Callable[[re.Match], str]]] = [
    # Sensitive KEY = value / KEY: value assignments. Keep the name + operator.
    # Tried only where a word starts: the name's leading `*` covers the rest of the word, and trying it again at every
    # character makes one long unbroken string (a hex or base64 blob) take minutes.
    # A value already hidden (`‹redacted:…›`) is not hidden, or counted, again.
    (
        re.compile(r"(?<![A-Za-z0-9_])(" + _SECRET_NAME + r"\s*[:=]\s*)(\\{0,8}['\"]|)(?!‹)([^\s'\"]{6,})(\2)",
                   re.IGNORECASE),
        _assigned,
    ),
    # The same names quoted, as JSON writes them. The value must be quoted too: `"input_tokens": 1234567` is a count.
    (
        re.compile(r"(?<![A-Za-z0-9_])(" + _SECRET_NAME + r"\\{0,8}['\"]\s*:\s*)(\\{0,8}['\"])(?!‹)([^\s'\"]{6,})(\2)",
                   re.IGNORECASE),
        _assigned,
    ),
    # A session cookie assigned by name, outside any header, and a line of a cookie file (curl's `-c`).
    (
        re.compile("(" + _START + _SESSION_NAME + "(?:" + _Q + r")?\s*[:=]\s*(?:" + _Q + ")?)"
                   r"(?=[^\s'\"]{0,200}[0-9])[A-Za-z0-9+/=_.~:%-]{16,}", re.IGNORECASE),
        _keep_prefix("cookie"),
    ),
    (re.compile(r"(\b(?:TRUE|FALSE)\t\d+\t[^\t\r\n]{1,120}\t)[^\s‹]\S{3,}"), _keep_prefix("cookie")),
    # JWTs (three base64url segments). Inside a word that has dashes the first is bounded, or each `-eyJ` rescans it.
    (
        re.compile(r"(?:(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}+|(?<=-)eyJ[A-Za-z0-9_-]{8,512}+)\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        _whole("jwt"),
    ),
    # OpenAI / Anthropic-style keys.
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), _whole("api-key")),
    # canopy's own bearer tokens: personal (cpat_), delegated (cdt_), contact
    # (ccon_), caller (cct_), runner (crt_), chat key (chk_), HCP (hcpat_/hcprt_).
    (re.compile(r"\b(?:cpat|cdt|ccon|cct|crt|chk|hcpat|hcprt)_[A-Za-z0-9_-]{20,}"),
     _whole("canopy-token")),
    # canopy's act-as-you token (cact_), a sealed vault envelope (zks1), Google OAuth access tokens, a URL
    # carrying credentials, and a Basic auth header: what a transcript of agent work actually holds.
    (re.compile(r"\bcact_[A-Za-z0-9_-]{20,}"), _whole("canopy-token")),
    (re.compile(r"\bzks1[.:][A-Za-z0-9_.:+/=-]{16,}"), _whole("sealed-secret")),
    (re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}"), _whole("google-token")),
    (re.compile(r"(\b[a-z][a-z0-9+.-]{0,30}://[^\s/:@]+:)[^\s/@]{3,}(@)"),
     lambda m: f"{m.group(1)}{_MARK.format(kind='url-credential')}{m.group(2)}"),
    (re.compile(_AUTHORIZATION + r"basic\s+)[A-Za-z0-9+/=]{8,}", re.IGNORECASE), _keep_prefix("basic-auth")),
    # GitHub tokens (ghp_, gho_, ghu_, ghs_, ghr_).
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), _whole("github-token")),
    # GitHub fine-grained PAT.
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), _whole("github-token")),
    # AWS access key id.
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), _whole("aws-key")),
    # Google API key.
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), _whole("google-key")),
    # Slack tokens.
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), _whole("slack-token")),
    # Authorization: Bearer <token> (keep the "Authorization: Bearer " prefix).
    (
        re.compile(_AUTHORIZATION + r"bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
        _keep_prefix("bearer"),
    ),
    (
        re.compile(_AUTHORIZATION + r"(?:token|key|apikey)\s+)(?=[^\s'\"]{0,200}[0-9])[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
        _keep_prefix("bearer"),
    ),
]


#: The rules that run before `_PATTERNS`, each group with the words one of which its match must hold.
_RULES = (
    (("private key-----",), (_private_keys,)),
    (("cookie", "curl"), (_cookie_headers,)),
    (("secret", "token", "passw", "_pass", "key", "sess", "csrf", "xsrf", "jwt", "auth", "sid", "login", "_pwd", "salt",
      "code=", "sig"), _NAMED_RULES),
)


#: A terminal's colour codes, raw or as JSON writes them: `grep --color` puts them between a name and its value.
_COLOUR = re.compile(r"(?:\x1b|\\u001b|\\x1b|\\033)\[[0-9;]{0,20}[mK]")


def redact_text(text: str) -> tuple[str, int]:
    """Return (scrubbed_text, redaction_count).

    Also strips NUL bytes (``\\x00``): Postgres ``jsonb`` rejects the ``\\u0000``
    code point and ``text`` columns reject raw NULs, so a transcript carrying one
    (common in tool output) would 500 the whole upload at ``bulk_create``. NUL
    removal is not counted as a redaction — it's data sanitation, not a secret.
    """
    if not text:
        return text, 0
    out, n = _scrub(text.replace("\x00", ""))
    if _COLOUR.search(text):                                       # they stay unless they hid a secret
        plain, more = _scrub(_COLOUR.sub("", text.replace("\x00", "")))
        if more > n:
            return plain, more
    return out, n


def _scrub(out: str) -> tuple[str, int]:
    total = 0
    low = out.lower()
    for words, rules in _RULES:                                    # most texts hold none of the words
        for rule in rules if any(word in low for word in words) else ():
            out, n = rule(out)
            total += n
    for pattern, sub in _PATTERNS:
        out, n = pattern.subn(sub, out)
        total += n
    return out, total


#: An Authorization header's value: its scheme, and what it carries.
_CREDENTIAL = re.compile(r"((?:Bearer|Basic|Token)\s+)[^\s‹$<{][^\s]{7,}", re.IGNORECASE)


def _redact_value(value: Any) -> tuple[Any, int]:
    """Recursively scrub string leaves of a JSON-ish value."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        if len(value) == 2 and all(isinstance(one, str) for one in value) and (    # `["Cookie", "sid=..."]`
                _COOKIE_HEADER.fullmatch(value[0]) or value[0].lower() == "authorization"):
            scrubbed, n = _redact_named(*value)
            return [value[0], scrubbed], n
        total = 0
        new_list = []
        for item in value:
            scrubbed, n = _redact_value(item)
            new_list.append(scrubbed)
            total += n
        return new_list, total
    if isinstance(value, dict):
        total = 0
        new_dict = {}
        low = {key.lower(): item for key, item in value.items() if isinstance(key, str)}
        named = low.get("name", low.get("key"))
        listed = isinstance(named, str) and ("name" in low or _says_secret(named))
        for key, item in value.items():
            if listed and isinstance(item, str) and str(key).lower() == "value" and _is_listed_secret(named, item):
                scrubbed, n = _MARK.format(kind="secret"), 1
            else:
                scrubbed, n = _redact_named(key, item)
            new_dict[key] = scrubbed
            total += n
        return new_dict, total
    return value, 0


def _redact_named(key: Any, item: Any) -> tuple[Any, int]:
    """A dict's value, which its key may say is a secret: the text rules never see the two in one string."""
    if not isinstance(key, str) or not isinstance(item, str | list):
        return _redact_value(item)
    if _COOKIE_HEADER.fullmatch(key):
        if isinstance(item, str):
            return _hide_cookies(item)
        if all(isinstance(one, str) for one in item):
            pairs = [_hide_cookies(one) for one in item]
            return [text for text, _n in pairs], sum(n for _text, n in pairs)
    if isinstance(item, str) and key.lower() == "authorization" and (m := _CREDENTIAL.fullmatch(item)):
        return m.group(1) + _MARK.format(kind="secret"), 1
    if isinstance(item, str) and (
            (_AUTH_WORD.fullmatch(key) and _is_auth_key(key, item))
            or (_SECRET_WORD.fullmatch(key) and _is_secret(key, item))
            or (_KEY_WORD.fullmatch(key) and ":" not in item and _is_listed_secret(key, item))
            or (_SESSION_WORD.fullmatch(key) and _is_listed_secret(key, item))):
        return _MARK.format(kind="secret"), 1
    if isinstance(item, list) and _AUTH_WORD.fullmatch(key):
        pairs = [_redact_named(key, one) for one in item]
        return [one for one, _n in pairs], sum(n for _one, n in pairs)
    return _redact_value(item)


def redact_turn(plaintext: str, content: Any) -> tuple[str, Any, int]:
    """Scrub a single turn. Returns (plaintext, content, redaction_count).

    Both ``plaintext`` and ``content`` are scrubbed, but only ``content``'s
    redactions are counted: the parser derives ``plaintext`` from ``content``
    (it's a truncated/flattened copy), so ``content`` is a superset. Counting
    both would double-count every secret that appears in an assistant/user
    text turn.
    """
    new_plaintext, _ = redact_text(plaintext)
    new_content, n_content = _redact_value(content)
    return new_plaintext, new_content, n_content
