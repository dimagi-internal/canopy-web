"""A value under an auth key's name is hidden however the name is written, and code that only reads it stays readable."""
import json
import time

import pytest

from apps.common.redact import _redact_value, redact_text
from tests._speed import limit

MARK = "‹redacted:secret›"


@pytest.mark.parametrize("text, value", [
    ("x.formplayerAuthKey=ab12cd34ef", "ab12cd34ef"), ("commcarehq.formplayerAuthKey=quietmeadow", "quietmeadow"),
    ("formplayer.auth.key=ab12cd34ef", "ab12cd34ef"), ("formplayer.auth.key = quietmeadow", "quietmeadow"), ("formplayer.auth-key: quietmeadow", "quietmeadow"),
    ("auth_key=ab12cd34", "ab12cd34"), ("AUTHKEY=quiet", "quiet"), ("authkey=k9", "k9"), ("export auth_key=quietmeadow", "quietmeadow"),
    ("java -Dapp.authKey=quiet -jar x.jar", "quiet"), ("java -Dapp.auth.key=ab12cd -jar x.jar", "ab12cd"), ("run --auth-key ab12cd34ef --x", "ab12cd34ef"),
    ("https://x.example/a?auth_key=quietmeadow&b=1", "quietmeadow"),
    ('{"authKey": "quiet"}', "quiet"), ('{"formplayer.auth.key":"ab12"}', "ab12"), ('{"auth-key": "quietmeadow"}', "quietmeadow"), ("{'auth_key': 'quiet'}", "quiet"),
    (r'{"f": "a=1\nINTERNAL_AUTH_KEY=quiet\nb=2"}', "quiet"), (r'"{\"authKey\": \"quiet\"}"', "quiet"),
    ("FORMPLAYER_INTERNAL_AUTH_KEY = 'quiet'", "quiet"), ('FORMPLAYER_INTERNAL_AUTH_KEY = "secretkey"', "secretkey"), ("INTERNAL_AUTH_KEY=quiet", "quiet"),
    ("INTERNAL_AUTH_KEY: quiet", "quiet"), ("12:INTERNAL_AUTH_KEY = 'a b c'", "a b c"), ("INTERNAL_AUTH_KEY=abc.def", "abc.def"), ("INTERNAL_AUTH_KEY=ab(cd", "ab(cd"),
    ("X_AUTH_KEY = 1234", "1234"), ("self.authKey = 'quiet'", "quiet"), ("X_AUTH_KEY_OLD=quiet", "quiet"),
    ("- name: INTERNAL_AUTH_KEY\n  value: quietmeadow", "quietmeadow"), ('{"name": "INTERNAL_AUTH_KEY", "value": "quiet"}', "quiet"),
    ("ENV X_AUTH_KEY quiet", "quiet"), ("setenv X_AUTH_KEY quiet", "quiet"), ("<authKey>quiet</authKey>", "quiet"), ("| X_AUTH_KEY | ab12cd34 |", "ab12cd34"),
    ('os.environ.get("X_AUTH_KEY", "quiet")', "quiet"), ('process.env.X_AUTH_KEY || "quiet"', "quiet"), ("run --app-auth-key=quiet", "quiet"),
    # On the line below its name, in a list, and in lower-case YAML.
    ("AUTH_KEY = (\n    'quietmeadow'\n)", "quietmeadow"), ('"AUTH_KEY": (  # shared\n  "quiet",\n)', "quiet"), ("AUTH_KEY = \\\n    'quiet'", "quiet"),
    (r'{"t": "AUTH_KEY = (\n    \"quietmeadow\"\n)"}', "quietmeadow"), ("AUTH_KEY = (\n    ab12cd34\n)", "ab12cd34"),
    ("X_AUTH_KEYS=['quietmeadow']", "quietmeadow"), ("X_AUTH_KEYS = [\n  'quiet',\n]", "quiet"), ("auth_keys = ['quiet']", "quiet"), ('{"authKeys": ["quiet"]}', "quiet"),
    ("formplayer_internal_auth_key: quietmeadow", "quietmeadow"), ("a:\n  x_auth_key: quietmeadow\nb: 1", "quietmeadow"), ("- auth_key: quietmeadow  # shared", "quietmeadow"),
    ("12:  x_auth_key: quietmeadow", "quietmeadow"), ("a.yml-12-  x_auth_key: quietmeadow", "quietmeadow"), ("+x_auth_key: quietmeadow", "quietmeadow"), (r'{"t": "a: 1\nx_auth_key: quietmeadow\nb: 2"}', "quietmeadow"), ("auth_key: |\n  quietmeadow\nb: 1", "quietmeadow"),
])
def test_the_value_goes_and_the_name_stays(text, value):
    out, n = redact_text(text)
    assert value not in out and "‹redacted:" in out and n == 1
    assert out == text.replace(value, MARK, 1)


@pytest.mark.parametrize("text", [
    "AUTH_KEY = os.environ['X']", 'AUTH_KEY = os.environ["X_AUTH_KEY"]', "AUTH_KEY = env('X')", "X_AUTH_KEY = settings.FORMPLAYER_KEY", "X_AUTH_KEY=settings.OTHER_AUTH_KEY",
    "X_AUTH_KEY = os.getenv('X_AUTH_KEY')", "AUTH_KEY=$(vault read x)", "AUTH_KEY=$AUTH_KEY", 'AUTH_KEY="${AUTH_KEY}"', "AUTH_KEY = None", "AUTH_KEY = ''", "AUTH_KEY=",
    "AUTH_KEY=<your key>", "def f(auth_key: str, x): ...", "f(auth_key=auth_key)", "f(auth_key=key)", "authKey: string;", "auth_key = get_auth_key()", "const authKey = config.authKey;",
    "if auth_key == other: ...", "if settings.AUTH_KEY != given: ...", "headers['X-Auth-Key'] = settings.AUTH_KEY", "if (authKey === given) {", "authKey: process.env.AUTH_KEY,",
    "the auth key is set on the server", "author_key = 'name'", "AUTH_KEY = SECRET_SETTING", "auth.keys()", "auth_key_path = '/etc/keys/a.pem'", "grep AUTH_KEY localsettings.py",
    "{{ formplayer_auth_key }}", "auth_key: {{ formplayer_auth_key }}", '"auth_key": null', '"auth_key": {"type": "string"}', "AUTH_KEY = {'a': 1}", "INTERNAL_AUTH_KEY=‹redacted:secret›",
    "| X_AUTH_KEY | required | shared by both servers |", 'getattr(settings, "X_AUTH_KEY", "")', "use --auth-key to set it", "f(auth_key=key)", "<authKey>{key}</authKey>",
    # A word that says how the key stands, code, and a placeholder.
    "AUTH_KEY: missing", "AUTH_KEY=set", "AUTH_KEY = unset", "AUTH_KEY=rotated", "AUTH_KEY=REDACTED", "AUTH_KEY: [REDACTED]", "AUTH_KEY: none", "AUTH_KEY=True", "AUTH_KEY=false",
    "AUTH_KEY: set (32 characters)", "AUTH_KEY=set,OTHER=1", "AUTH_KEY='not set'", '{"authKey": "missing"}', "x_auth_key: rotated", "ENV AUTH_KEY unset", "<authKey>missing</authKey>",
    "auth_key = models.CharField(max_length=9)", "    auth_key = models.CharField(max_length=255, blank=True)", "AUTH_KEY = models.CharField(max_length=9)",
    "C(auth_key=my_key2)", "C(a, auth_key=my_key2, b=1)", "C(\n    auth_key=my_key2,\n)", "auth_key=%s", "?auth_key=%s", "auth_key = '%s'", "auth_key=%(key)s",
    "const authKey = f(key, nonce)", "const authKey = hmac256(key, nonce);", "AUTH_KEY = f(key, nonce)", "AUTH_KEYS = [settings.A_KEY]", "AUTH_KEYS = [\n    os.environ['X_KEY'],\n]",
    "AUTH_KEY = (\n    env('SOME_KEY')\n)", "auth_key: SecretStr", "  auth_key: str", "  auth_key: auth_key", "auth_key:\n  type: string", "AUTH_KEYS = ['X_AUTH_KEY']",
])
def test_code_that_reads_it_and_text_about_it_stay(text):
    assert redact_text(text) == (text, 0)


def test_every_key_of_a_list_goes():
    for text in ("X_AUTH_KEYS = ['quiet', 'meadow']", 'X_AUTH_KEYS=[\n  "quiet",  # old\n  "meadow",\n]', "auth_keys:\n  - quiet\n  - meadow\n", "auth_keys: [quiet, meadow]",
                 "AUTH_KEY = (\n  'quiet'\n  'meadow'\n)"):
        out, n = redact_text(text)
        assert n == 2 and out == text.replace("quiet", MARK).replace("meadow", MARK)
    assert _redact_value({"authKeys": ["quiet", "<key>", {"id": "a"}]}) == ({"authKeys": [MARK, "<key>", {"id": "a"}]}, 1)


def test_a_records_own_field():
    for name in ("authKey", "formplayer.auth.key", "AUTHKEY", "auth-key", "X_AUTH_KEY"):
        assert _redact_value({name: "quiet"}) == ({name: MARK}, 1)
        assert _redact_value({"name": name, "value": "quiet"})[0]["value"] == MARK
    for value in ("", "string", "$AUTH_KEY", "<key>", MARK):
        assert _redact_value({"authKey": value}) == ({"authKey": value}, 0)
    assert _redact_value({"auth_key": {"type": "string"}, "author_key": "quiet"})[1] == 0


@pytest.mark.parametrize("text", ["auth_key" * 20_000, "auth.key=" * 20_000, "a.b-" * 50_000 + "auth.key", "X_AUTH_KEY=" + "(" * 100_000, "auth_key='" * 20_000,
                                  "auth_key " * 20_000, '"auth_key": ' * 15_000,
                                  "auth_key=[" * 20_000, "AUTH_KEYS=[" + "'a', " * 15_000, "auth_key: a\n" * 15_000, "AUTH_KEYS=[" + " " * 100_000, "auth_keys:\n" + "  - a\n" * 30_000,
                                  " " * 100_000 + "auth_key: ab", "auth_key = f(" * 15_000], ids=range(14))
def test_a_long_text_is_quick(text):
    start = time.process_time()
    redact_text(text)
    assert time.process_time() - start < limit(3)     # about 1 s here, 3 on a busy CI runner; time that grows with the square goes far past it


def test_a_scrubbed_record_is_still_json():
    raw = json.dumps({"authKey": "quiet", "x.auth.key": "ab12", "n": 1})
    assert json.loads(redact_text(raw)[0]) == {"authKey": MARK, "x.auth.key": MARK, "n": 1}
