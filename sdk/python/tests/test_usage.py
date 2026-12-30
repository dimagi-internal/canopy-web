"""A host reads what its visitors spent (`canopy_sdk.usage`, `canopy_sdk.host.usage`)."""
import json

import pytest

from canopy_sdk import usage as wire
from canopy_sdk.host.config import HostConfig
from canopy_sdk.host.usage import usage_records, usage_summary
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

KEY = ec.generate_private_key(ec.SECP256R1())
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption()).decode()
CANOPY = "https://canopy.example.org"


def test_what_the_host_sends_is_what_canopy_reads():
    sent = []

    def post(url, body, *, content_type):
        sent.append((url, wire.verify_read(body.decode(), [KEY.public_key()], audiences=[url])))
        return 200, json.dumps({"ok": True}).encode(), {}

    config = HostConfig(app_name="game-site", signing_key=PEM, canopy_base_url=CANOPY, workspace="games")
    assert usage_summary(config, sub="acct:1", since="2026-12-01", post=post) == {"ok": True}
    usage_records(config, after="5_7", post=post)
    (url, claims), (records_url, records) = sent
    assert (url, records_url) == (f"{CANOPY}/api/sites/usage", f"{CANOPY}/api/sites/usage/records")
    assert (claims["iss"], claims["query"]) == ("game-site", {"sub": "acct:1", "since": "2026-12-01", "group_by": "person"})
    assert records["query"] == {"after": "5_7", "limit": 200}


@pytest.mark.parametrize("query", [{"site": "x"}, {"limit": 0}, {"limit": True}, {"sub": 7}, {"sub": ""}, {"sub": None}, {"sub": "x" * 201}, []])
def test_a_query_names_only_what_there_is(query):
    with pytest.raises(wire.UsageError):
        wire.check_query(query)
