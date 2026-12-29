"""The scrub measured both ways: texts whose secret must go, and texts that must come back unchanged.

Every secret here is invented, and filled in at run time so no line of this file looks like a real one.
"""
from __future__ import annotations

import json
import time

import pytest

from apps.common import redact
from tests._speed import limit

S = "k3v9x0q7" + "m2w8z5r1t6y4u0p9a7b3"                      # a session id: lower-case letters and digits
C = "Qw7Er2Ty" + "9Ui4Op1As6Df3Gh8Jk5"                       # a csrf token
D = "django-" + "insecure-x7(q_v!9z$w@e#r%2^t&y*u=i+o"       # a Django key, with the symbols Django draws from
P = "Tr0ub4dor" + "Zebra91"
SPACED = "vK8 q!2z" + " 77xW pLm"
WORDS = "correct horse " + "battery staple"

HIDDEN = {
    # A failed browser request's call log, and the other ways a cookie header is printed.
    "call log": "apiRequestContext.get: socket hang up\nCall log:\n  - → GET https://x.test/a\n    - accept: */*\n"
                "    - cookie: sessionid={S}; csrftoken={C}\n",
    "call log arrow": "  → cookie: csrftoken={C}; sessionid={S}",
    "call log response": "  - ← 302 Found\n    - set-cookie: "
                         "sessionid={S}; expires=Mon, 04 Jan 2027 10:00:00 GMT; Path=/",
    "call log in a JSON string": '"Call log:\\n  - cookie: sessionid={S}; csrftoken={C}\\n  - accept: */*"',
    "line start in a JSON string": '"GET / HTTP/1.1\\r\\nCookie: sid={S}\\r\\nHost: x"',
    "curl -v sent": "> Cookie: sessionid_canopy={S}; csrftoken_canopy={C}",
    "curl -v received": "< Set-Cookie: sessionid={S}; HttpOnly; Path=/; SameSite=Lax",
    "curl -H": "curl -H 'Cookie: sessionid={S}; theme=dark' https://x.test/",
    "curl -H double": 'curl -H "cookie: csrftoken={C}; sessionid={S}" https://x.test/',
    "curl --cookie": "curl --cookie 'sid={S}' https://x.test/",
    "curl -b": 'curl -s -b "sid={S}; other={C}" https://x.test/',
    "json header": '{{"cookie": "sid={S}; csrftoken={C}", "accept": "*/*"}}',
    "python header": "{{'Cookie': 'sid={S}', 'Accept': '*/*'}}",
    "escaped json header": '{{\\"Cookie\\": \\"sid={S}; other={C}\\"}}',
    "header tuple": "[('Content-Type', 'text/html'), ('Set-Cookie', 'sid={S}; Path=/')]",
    "node list": "'set-cookie': [\n  'sid={S}; Path=/',\n  'other={C}; Path=/'\n]",
    "har header": '{{"name": "Cookie", "value": "sid={S}; other={C}"}}',
    "quoted cookie value": 'Cookie: messages="{C}\\054x"; sid={S}',
    "folded set-cookie": "set-cookie: a={C}; Path=/, sid={S}; Path=/",
    "a cookie with no known name": "cookie: zzz={S}",
    "storage state": '{{"cookies": [{{"name": "sessionid", "value": "{S}", "domain": "x.test"}}, '
                     '{{"name": "csrftoken", "value": "{C}", "path": "/"}}]}}',
    "storage state escaped": '{{\\"name\\": \\"sessionid\\", \\"value\\": \\"{S}\\", \\"path\\": \\"/\\"}}',
    "storage state indented": '{{\n  "name": "__Host-sessionid",\n  "value": "{S}"\n}}',
    "python cookie": "{{'name': 'sessionid', 'domain': 'x.test', 'value': '{S}'}}",
    "form field": '<input type="hidden" name="csrfmiddlewaretoken" value="{C}">',
    "cookie jar": "x.test\tFALSE\t/\tTRUE\t1799999999\tsessionid\t{S}",
    "sessionid=": "sessionid={S}",
    "sessionid dict": "cookies={{'sessionid': '{S}', 'csrftoken': '{C}'}}",
    "sessionid json": '{{"sessionid": "{S}"}}',
    "cookies.set": "s.cookies.set('sessionid', '{S}', domain='x.test')",
    "PHPSESSID": "PHPSESSID={S}",
    # Shapes with no `=` or `:` between the name and the value, or with something else between them.
    "yaml env quoted": '- name: DB_PASSWORD\n  value: "{P}"',
    "yaml block": "DB_PASSWORD: |\n  {P}\n",
    "a password by its short name": "DB_PASS={P}",
    "bracket on one line": "SECRET_KEY = ('{D}')",
    "list on one line": "SECRET_KEY_FALLBACKS = ['{D}']",
    "triple quotes": 'SECRET_KEY = """{D}"""',
    "backticks": "SECRET_KEY = `{P}`",
    "key and value": '{{"key": "SECRET_KEY","value":"{D}"}}',
    "value before name": '{{"value": "{S}", "domain": "x.test", "name": "sessionid"}}',
    "curl -sb": "curl -sb 'sid={S}' https://x.test/",
    "curl -b bare": "curl -b sid={S} https://x.test/?a=1",
    "document.cookie": 'document.cookie="sid={S}; path=/"',
    "header pair": '[["Cookie","sid={S}"]]',
    "python bracket": "SECRET_KEY = (\n    '{D}'\n)",
    "table": "| DB_PASSWORD | {P} |",
    "tab": "DB_PASSWORD\t{P}",
    "dockerfile": "ENV DB_PASSWORD {P}",
    "fish": "set -x API_TOKEN {S}",
    "option": "tool --secret-key {S} --region x",
    "pair": "[('DB_PASSWORD', '{P}')]",
    "element": "<DB_PASSWORD>{P}</DB_PASSWORD>",
    "parameter store": '{{"Name":"/app/DB_PASSWORD","Value":"{P}"}}',
    "coloured grep": "\x1b[35m\x1b[Kbase.py\x1b[m\x1b[K:\x1b[01;31m\x1b[KDB_PASSWORD\x1b[m\x1b[K={P}",
    "short names": "DB_PASS={P} MYSQL_PWD={S}",
    "address": "https://x.test/cb?code={S}&state=1",
    "bearer in a dict": '{{"authorization": "Bearer {S}"}}',
    "bearer in capitals": "AUTHORIZATION: Bearer {S}",
    "token header": "authorization: Token {S}",
    "cookie after a json one": '    - cookie: prefs={{"a":"b"}}; sid={S}',
    "cookie with no name": "    - cookie: {S}",
    "cookie in quotes": "cookie: sid='{S}'",
    "cookie unquoted": "curl --cookie sid={S} https://x.test/",
    "cgi": "HTTP_COOKIE=sid={S}",
    "ruby cookie": '"Cookie"=>"sid={S}"',
    "python repr": "<Cookie labs_auth={S} for x.test/>",
    "cookies dict": "cookies={{'labs_auth': '{S}'}}",
    "state with an odd name": '{{"name":"labs_login","value":"{S}"}}',
    # A secret beside its name in a settings file.
    "django": "SECRET_KEY = '{D}'",
    "django double": 'SECRET_KEY = "{D}"',
    "django annotated": "SECRET_KEY: str = '{D}'",
    "django bytes": "SECRET_KEY = b'{D}'",
    "grep": "config/settings/base.py:23:SECRET_KEY = '{D}'",
    "grep context": "config/settings/base.py-23-SECRET_KEY = '{D}'",
    "read tool": "    23\tSECRET_KEY = '{D}'",
    "in a JSON string": '{{"stdout": "DEBUG = False\\nSECRET_KEY = \'{D}\'\\nX = 1"}}',
    "in a JSON string, escaped": '{{"stdout": "DEBUG = False\\nSECRET_KEY = \\"{D}\\"\\nX = 1"}}',
    "a _KEY after an escaped newline": '"A=1\\nINTERNAL_AUTH_KEY={C}\\nB=2"',
    "env default": 'SECRET_KEY = env("DJANGO_SECRET_KEY", default="{D}")',
    "env default, other name": 'SECRET_KEY = env("X", default="{D}")',
    "env default, cast": 'SECRET_KEY = config("X", cast=str, default="{D}")',
    "environ.get": 'SECRET_KEY = os.environ.get("SECRET_KEY", "{D}")',
    "environ.get, other name": "SIGNER = os.environ.get('SECRET_KEY', '{D}')",
    "getenv": 'x = os.getenv("DB_PASSWORD", "{P}")',
    "getenv positional": 'DB_PASSWORD = os.getenv("X", "{P}")',
    "environ or": 'SECRET_KEY = os.environ.get("SECRET_KEY") or "{D}"',
    "js or": 'const s = process.env.JWT_SECRET || "{P}"',
    "js nullish": "const s = process.env.JWT_SECRET ?? '{P}'",
    "environ assigned": 'os.environ["SECRET_KEY"] = "{D}"',
    "django settings dict": "'PASSWORD': '{P}',",
    "yaml": "  SECRET_KEY: {D}",
    "yaml quoted": '  secret_key: "{D}"',
    "yaml name and value": "- name: SECRET_KEY\n  value: {P}",
    "task definition": '{{"name": "DATABASE_PASSWORD", "value": "{P}"}}',
    "env file": "SECRET_KEY={D}",
    "export": "export DB_PASSWORD='{D}'",
    "compose": "      - SECRET_KEY={D}",
    "compose default": "      SECRET_KEY: ${{SECRET_KEY:-{P}}}",
    "ruby": "secret_key => '{D}'",
    "spaces": "DB_PASSWORD = '{SPACED}'",
    "spaces, json": '{{"db_password": "{SPACED}"}}',
    "words": "DB_PASSWORD = '{WORDS}'",
    "cut off": "SECRET_KEY = '{D}",
    "encryption key": "encryption_key: {C}",
    "versioned key": 'FIELD_KEY_V2 = "{C}"',
    "keys": 'FERNET_KEYS="{C}"',
}


@pytest.mark.parametrize("label", HIDDEN)
def test_the_secret_is_hidden(label):
    text = HIDDEN[label].format(S=S, C=C, D=D, P=P, SPACED=SPACED, WORDS=WORDS)
    out, n = redact.redact_text(text)
    assert n >= 1
    left = [v for v in (S, C, D, P, SPACED, WORDS) if v in text and (v[-6:] in out or v[:6] in out)]
    assert not left, out
    assert redact.redact_text(out) == (out, 0)                     # scrubbing twice changes and counts nothing


@pytest.mark.parametrize("text", [
    # An inner quote ends neither the value nor the hiding.
    "SECRET_KEY = \"ab1'cdefgh9x'yz\"", "SECRET_KEY = 'ab1\"cdefgh9x\"yz'", "SECRET_KEY=ab1\"cdefgh9x\"yz",
    "SECRET_KEY=ab1c" + "d" * 150 + "\"cdefgh9x(yz", "DB_PASSWORD='ab1'\"'\"'cdefgh9x'",
    'SECRET_KEY = "ab1\\"cdefgh9x"',
])
def test_a_value_split_by_quotes_is_hidden_whole(text):
    out, _ = redact.redact_text(text)
    assert "cdefgh9x" not in out and "ab1" not in out and "yz" not in out, out


@pytest.mark.parametrize("text", [
    '"input_tokens": 1234567', '{"name": "input_tokens", "value": "1234567"}', 'cache_key = "view-20261227-abcdef0123"',
    "def f(cookie: str, set_cookie: bool = False):", "cookie: str = None", 'cookie: Optional[str] = ""',
    "Cookie: <value>", "Cookie: sessionid=<your session id>; sid=<token>", "Cookie: sessionid=$SID",
    "-H 'Cookie: sessionid=${SESSION}'", 'f"Cookie: sessionid={sid}"', "Cookie: name=value",
    "Set-Cookie: sid=...; Path=/",
    "Cookie: we use cookies to improve this site. Accept all?", "cookie: https://x.test/a", "cookies: 3 set",
    "This site uses cookies; see our cookie policy: it lists them.", 'response.set_cookie("theme", "dark")',
    "SESSION_COOKIE_SECURE = True", 'SESSION_COOKIE_NAME = "sessionid_canopy"',
    "sessionid = request.COOKIES['sessionid']",
    '"sessionId": "0ebc9937-94a4-4552-9b60-d2493e97ccef"', 'session_id = "0ebc9937-94a4-4552-9b60-d2493e97ccef"',
    '{"name": "theme", "value": "dark-mode-2"}', '{"name": "author", "value": "someone-22"}',
    '{"name": "token", "type": "string", "required": true}', "- name: token\n  value: string",
    'FIELDS = ["password", "username1", "api_key", "email2"]', '("password", "Password1 field")',
    'getattr(settings, "SECRET_KEY", None)', "password: can't be blank", "the token: it's gone",
    '"password": "Enter your password"', 'INVALID_TOKEN = "That link has expired, ask for a new one"',
    'TOKEN_HELP = "Copy it from step 2, then paste it here"', '"token_note": "8-character code sent by mail"',
    "STORE_KEY = \"app:view:20261227\"", "PARTITION_KEY = 'region'", 'x = token or "anonymous"',
    'os.environ.get("SECRET_KEY")', 'env("API_TOKEN_URL", default="https://x.test/token")',
    "('tokens', '0051_remove_embedauditlog_a1b_idx')", 'slot: Literal["box", "token"] = "primary"',
    'if n >= max_tokens:\n    stop = "max_tokens"', 'the session cookie:\n    name=getattr(settings, "X")',
    "HostConfig(signing_key=Ed25519PrivateKey.generate(), app=1)",
    "git checkout -b feature/cookies-2", "git checkout -b topic=abc1234def5678 origin/main",
    "curl -s https://x.test/a && git checkout -b topic=abc1234def5678 origin/main",
    "CATEGORY_TOKENS = ['--chart-category-1']", "password: ['required', 'min:8']", '{"key": "commit", "value": "abc123def4567890abc1"}',
    "curl -b cookies.txt https://x.test/?a=12345678",
    "curl -s https://x.test/a | sort -b key=abcdef12", "PASSWORD_HASHERS = ['django.contrib.auth.Argon2PasswordHasher']",
    "SECRET_NAMES = ['labs-jj-app-stripe2']", 'tokens = ["oauth2/token.py"]',
    '{"key": "session_id", "value": "0ebc9937-94a4-4552-9b60-d2493e97ccef"}', "for key, value in secrets.items(): pass",
])
def test_ordinary_text_is_left_alone(text):
    assert redact.redact_text(text) == (text, 0)


def test_what_is_not_the_secret_stays_readable():
    out, _ = redact.redact_text(f"  - cookie: sessionid={S}; csrftoken={C}\n  - accept: */*")
    assert out == "  - cookie: sessionid=‹redacted:cookie›; csrftoken=‹redacted:cookie›\n  - accept: */*"
    out, _ = redact.redact_text(f"< Set-Cookie: sid={S}; Path=/; Max-Age=600; HttpOnly")
    assert out == "< Set-Cookie: sid=‹redacted:cookie›; Path=/; Max-Age=600; HttpOnly"
    text = json.dumps({"headers": {"cookie": f"sid={S}"}, "env": [{"name": "SECRET_KEY", "value": D}], "next": "x"})
    assert json.loads(redact.redact_text(text)[0])["next"] == "x"   # still JSON


def test_a_secret_named_by_its_key_in_structured_content_is_hidden():
    """A tool call's input is stored as an object, so the name and the value never share a string."""
    content = {"type": "tool_use", "id": "toolu_1", "name": "http", "input": {
        "headers": {"Cookie": f"sid={S}", "set-cookie": [f"other={C}; Path=/"]}, "env": {"SECRET_KEY": D, "TZ": "UTC"},
        "cookies": [{"value": S, "name": "sessionid", "path": "/"}], "max_tokens": 4096,
        "password": "Enter your password"}}
    _, out, n = redact.redact_turn("", content)
    assert n == 4 and not any(v in json.dumps(out) for v in (S, C, D)), out
    assert out["name"] == "http" and out["id"] == "toolu_1"
    assert out["input"]["env"]["TZ"] == "UTC" and out["input"]["cookies"][0]["path"] == "/"
    assert out["input"]["max_tokens"] == 4096 and out["input"]["password"] == "Enter your password"


PIECES = [
    "a1", "a.", "a-", "\\", "TOKEN", "A_KEY", "sessionid", "cookie", "cookie:", "cookie: a=", "cookie: a=b;",
    "'cookie': [", 'TOKEN="', "TOKEN='", 'TOKEN=\\"', "TOKEN=a'b", "TOKEN: str", "TOKEN or ", 'f("TOKEN",', 'TOKEN=f("',
    "TOKEN=f(default=", 'name="TOKEN"', "name:TOKEN ", "-b ", "TRUE\t1\t", " ", "\n", '"', "'a", "TOKEN ",
    "TOKEN='a b ", "TOKEN=1", "SECRET_KEY=", "TOKEN=['", "TOKEN=\"\"\"", "curl -b a=b ", "key='TOKEN' ", "signing_key=a1", "TOKEN=1a'b",
    "eyJ-", "-----BEGIN PRIVATE KEY-----", "TOKEN=(", "a://b:cc", "name='TOKEN' value='a b' ",
]


@pytest.mark.parametrize("content", [
    {"key": "DB_PASSWORD", "value": P}, {"Name": "DB_PASSWORD", "Value": P}, {"Authorization": f"Bearer {S}"},
    [["Cookie", f"sid={S}"], ["Accept", "*/*"]], {"value": S, "name": "sessionid"},
])
def test_a_pair_in_structured_content_is_hidden(content):
    _, out, n = redact.redact_turn("", content)
    assert n == 1 and S not in json.dumps(out) and P not in json.dumps(out), out


@pytest.mark.parametrize("content", [
    {"key": "commit", "value": "abc123def4567890abc1"}, {"key": "session_id", "value": "0ebc9937-94a4-4552-9b60-d2493e97"},
    {"Authorization": "Bearer $TOKEN_VALUE"}, ["cookie", "a policy page"],
])
def test_an_ordinary_pair_in_structured_content_is_left_alone(content):
    assert redact.redact_turn("", content)[1:] == (content, 0)


@pytest.mark.parametrize(("piece", "size"), [
    *((p, 200_000) for p in PIECES), ("a.", 1_000_000), ('TOKEN="', 1_000_000)])
def test_a_long_string_with_no_break_is_scrubbed_quickly(piece, size):
    """A rule that starts again at every character takes minutes here, and an upload waits for it."""
    text = piece * (size // len(piece))
    started = time.process_time()
    redact.redact_text(text)
    assert time.process_time() - started < limit(size / 40_000)
