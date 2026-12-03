"""canopy-aws-broker: one hour of a read-only role, for an agent with a runner of its own.

Pinned here: which agent asks comes from the uid's entry in runners.json, so a runner that
serves several agents, another agent's runner, an unlisted agent, an unknown uid and an
unvended role all get a refusal and NO STS call; the session is stamped with the agent and
the runner; keys are cached per uid; the STS request is a signed AssumeRole whose XML answer
becomes credential_process JSON; the one-line framing over a real Unix socket; `--install`
writes its unit; and the file stays stdlib-only (it runs on the box's system python3, as root).
"""
from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import urllib.parse

import pytest

_DIR = pathlib.Path(__file__).resolve().parent.parent
_PATH = _DIR / "aws_broker.py"

RUNNERS = {
    1001: {"id": "dimagi", "kind": "tree", "slug": "", "name": "cloud-ec2-2", "uid": 1001},
    1002: {"id": "agent-hal", "kind": "agent", "slug": "hal", "name": "cloud-devops-agent-hal", "uid": 1002},
    1003: {"id": "agent-eva", "kind": "agent", "slug": "eva", "name": "cloud-devops-agent-eva", "uid": 1003},
    # A tree runner never counts as an agent's, whatever else its entry says.
    1004: {"id": "odd", "kind": "tree", "slug": "hal", "name": "odd", "uid": 1004},
}


@pytest.fixture
def ab():
    spec = importlib.util.spec_from_file_location("aws_broker", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class FakeSts:
    def __init__(self):
        self.calls = []

    def role_arn(self, role):
        return f"arn:aws:iam::858923557655:role/{role}"

    def assume(self, role_arn, **kw):
        self.calls.append({"role_arn": role_arn, **kw})
        return {"Version": 1, "AccessKeyId": "ASIA", "SecretAccessKey": "s", "SessionToken": "t",
                "Expiration": "2099-01-01T00:00:00Z", "RoleArn": role_arn}


def _ask(ab, sts, cache, uid=1002, **req):
    return ab.answer(json.dumps(req).encode(), uid, RUNNERS, sts, cache)


@pytest.mark.parametrize("uid, req, why", [
    (0, {"role": "labs-read"}, "not a runner"),
    (1002, {"role": "labs-readwrite"}, "does not vend"),
    (1002, {"role": "labs-config"}, "does not vend"),
    (1001, {"role": "labs-read"}, "several agents"),
    (1001, {"role": "labs-read", "agent": "hal"}, "several agents"),   # saying so is not being so
    (1004, {"role": "labs-read", "agent": "hal"}, "several agents"),
    (1003, {"role": "labs-read"}, "not for eva"),
    (1003, {"role": "labs-read", "agent": "hal"}, "another agent"),
    (1002, {"role": "labs-read", "agent": "ada"}, "another agent"),
])
def test_refused_without_asking_aws(ab, uid, req, why):
    sts = FakeSts()
    out = _ask(ab, sts, ab.Cache(), uid=uid, **req)
    assert why in out["error"] and out["refused"] is True
    assert sts.calls == []


def test_a_refusal_holds_when_the_agents_own_runner_has_keys_cached(ab):
    sts, cache = FakeSts(), ab.Cache()
    assert "AccessKeyId" in _ask(ab, sts, cache, role="labs-read")
    assert "AccessKeyId" not in _ask(ab, sts, cache, uid=1001, role="labs-read", agent="hal")


@pytest.mark.parametrize("line", [b"nope", b"[]", b"\xff"])
def test_a_malformed_request_is_an_error(ab, line):
    sts = FakeSts()
    assert "error" in ab.answer(line, 1002, RUNNERS, sts, ab.Cache())
    assert sts.calls == []


def test_session_is_stamped_with_the_agent_and_runner_and_cached(ab):
    sts, cache = FakeSts(), ab.Cache()
    out = _ask(ab, sts, cache, role="labs-read", agent="hal")
    assert out["AccessKeyId"] == "ASIA" and out["Version"] == 1
    (call,) = sts.calls
    assert call["role_arn"].endswith(":role/labs-jj-observe-readonly")
    assert call["source_identity"] == "canopy-agent-hal"
    assert call["session_name"] == "cloud-devops-agent-hal.hal"
    assert call["tags"] == {"runner": "cloud-devops-agent-hal", "agent": "hal", "delivery": "box"}
    assert _ask(ab, sts, cache, role="labs-read") == out
    assert len(sts.calls) == 1                      # served from the cache


def test_nearly_expired_keys_are_minted_again(ab):
    sts, cache = FakeSts(), ab.Cache()
    cache.put((1002, "labs-read", "hal"), {"Expiration": "2000-01-01T00:00:00Z"})
    _ask(ab, sts, cache, role="labs-read")
    assert len(sts.calls) == 1


def test_an_aws_failure_is_an_error_not_a_refusal(ab):
    class Down(FakeSts):
        def assume(self, role_arn, **kw):
            raise RuntimeError("STS AssumeRole answered 403 AccessDenied")

    out = _ask(ab, Down(), ab.Cache(), role="labs-read")
    assert "AccessDenied" in out["error"] and "refused" not in out


_STS_XML = b"""<AssumeRoleResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
<AssumeRoleResult><Credentials><AccessKeyId>ASIAX</AccessKeyId><SecretAccessKey>sec</SecretAccessKey>
<SessionToken>tok</SessionToken><Expiration>2026-10-29T18:00:00Z</Expiration></Credentials>
</AssumeRoleResult></AssumeRoleResponse>"""


class _Creds:
    def get(self):
        return {"access_key": "AKIA", "secret_key": "x", "token": "itok", "expires_at": 9e9}


def test_sts_assume_role_is_signed_and_parsed(ab):
    seen = {}

    def opener(req, timeout=None):
        seen["url"], seen["body"], seen["headers"] = req.full_url, req.data.decode(), dict(req.headers)
        return io.BytesIO(_STS_XML)

    sts = ab.Sts(creds=_Creds(), opener=opener)
    out = sts.assume("arn:aws:iam::1:role/labs-jj-observe-readonly", session_name="b.hal",
                     source_identity="canopy-runner-b", tags={"agent": "hal", "runner": "b"})
    assert out == {"Version": 1, "AccessKeyId": "ASIAX", "SecretAccessKey": "sec",
                   "SessionToken": "tok", "Expiration": "2026-10-29T18:00:00Z",
                   "RoleArn": "arn:aws:iam::1:role/labs-jj-observe-readonly"}
    body = dict(urllib.parse.parse_qsl(seen["body"]))
    assert seen["url"] == "https://sts.us-east-1.amazonaws.com/"
    assert body["Action"] == "AssumeRole" and body["SourceIdentity"] == "canopy-runner-b"
    assert body["DurationSeconds"] == "3600"
    assert {body["Tags.member.1.Key"], body["Tags.member.2.Key"]} == {"agent", "runner"}
    assert seen["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIA/")
    assert "/sts/aws4_request" in seen["headers"]["Authorization"]
    assert seen["headers"]["X-amz-security-token"] == "itok"


def test_one_line_over_a_real_unix_socket(ab):
    sts = FakeSts()
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        path = os.path.join(d, "s")
        server = ab.Broker(path, sts, runners_loader=lambda: RUNNERS, uid_of=lambda s: 1002)
        server.cache = ab.Cache()
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.connect(path)
            c.sendall(b'{"role": "labs-read", "agent": "hal"}\n')
            reply = json.loads(c.makefile().readline())
            c.close()
        finally:
            server.shutdown()
            server.server_close()
    assert reply["SessionToken"] == "t"


def test_install_writes_its_unit_and_starts_it(ab, tmp_path):
    calls = []
    unit = tmp_path / "canopy-aws-broker.service"
    assert ab.install(run=lambda argv, **kw: calls.append(argv), unit_path=unit) is True
    assert f"ExecStart=/usr/bin/python3 {_PATH}" in unit.read_text()
    assert ["systemctl", "enable", "--now", "--no-block", "canopy-aws-broker.service"] in calls
    calls.clear()
    assert ab.install(run=lambda argv, **kw: calls.append(argv), unit_path=unit) is False
    assert ["systemctl", "restart", "--no-block", "canopy-aws-broker.service"] not in calls


def test_stdlib_only():
    tree = ast.parse(_PATH.read_text())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module.split(".")[0])
    assert mods - set(sys.stdlib_module_names) == {"kms_broker"}


def test_only_the_read_only_role_is_vended(ab):
    assert {name for name, _ in ab.ROLES.values()} == {"labs-jj-observe-readonly"}
