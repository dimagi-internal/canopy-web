#!/usr/bin/env python3
"""canopy-aws-broker: one hour of a read-only AWS role, for an agent whose turns run as a user of its own.

docs/architecture/runners.md § The AWS broker. The instance role is root's (an iptables
rule closes IMDS to every runner uid), so a runner's turn cannot call AWS as the machine,
and must not: the instance role reads the runner seed secrets. This root-owned daemon
assumes, on a runner's behalf, ONLY the roles named in `ROLES`, and only for the agents
named beside each:

* a Unix socket at `/run/canopy-aws/sock` (mode 0666: any local process may CONNECT);
* **which agent is asking comes from the kernel, never from the request.** The caller's uid
  (`SO_PEERCRED`) must be a runner in root's `/etc/canopy-runner/runners.json` that serves ONE
  agent (`agent:<slug>` in the stack's `Runners`), and that agent must be listed for the role.
  A runner that serves a workspace tree is always refused itself: all its agents' turns may run
  as its uid, so nothing on the box can tell which of them asked. On such a runner, though, the
  turn broker (turn_broker.py) can run each agent's turns as that agent's own turn user,
  `ct-<runner id>-<agent>`, which only root creates. A caller whose uid is the turn user of an
  agent in `ROLES` on a tree runner in runners.json is that agent, on that runner;
* **and a person vouched for that runner's key for that agent.** The request carries the
  agent's device endorsements (`vouches`, from `GET /api/agents/{slug}/aws-credentials/vouches`),
  and one of them must be a zk-v1 §7 signature by a key pinned in `VOUCHERS` over
  `canopy-vault/v1/endorse|<AGENT_IDS[agent]>|device|<jkt>|<jkt>`, where `<jkt>` is the
  thumbprint of THIS runner's own KMS ECDH key (runners.json `kms_key`, read from KMS here,
  never from the request). It is the same signature the person makes when they give the agent's
  vault to that runner. For a turn user on a tree runner, the person's approval of the fleet for
  the whole tree also counts (`charters`: their signature over
  `canopy-vault/v1/charter|<tree>|<fleet id>|<jkt>|<account>|<role arn>|<owner>|scope=tree|<issued>`,
  with this runner's tree and key), since the agents a role is for are the reviewed list in
  `ROLES`. The broker checks it itself, on every request, so canopy-web (which
  only relays it) cannot make one up. The key is KMS's and outlives the instance, so a
  replaced machine that keeps its runner's key keeps its vouch. A vouch cannot be withdrawn by
  deleting it from canopy-web: stop it by taking the runner off the machine, giving the runner
  a new key, or changing `VOUCHERS`;
* one JSON line per connection, one JSON line back:

      {"role": "labs-read", "vouches": [{"key_jkt", "by_jkt", "sig"}, ...],
       "charters": [{"statement", "by_jkt", "sig"}, ...]}
          -> {"Version": 1, "AccessKeyId", "SecretAccessKey", "SessionToken",
              "Expiration", "RoleArn"}        (the AWS CLI's credential_process shape)
      not for this caller        -> {"error": "<reason>", "refused": true}
      anything else, any failure -> {"error": "<reason>"}

  A request may also name an `agent`; one that is not the runner's own is refused.

No long-lived key is on the box or in canopy-web, and canopy-web has no part in it. Only
read-only roles belong in `ROLES`: a write role needs a person's approval, which this
broker cannot check.

Every session is stamped: `SourceIdentity` = `canopy-agent-<slug>`, session tags `agent`,
`runner` and `delivery=box`, and `RoleSessionName` `<runner>.<agent>`, all from
runners.json, so CloudTrail names the agent and the machine on every call.

The role's own trust policy must name this machine's instance role (connect-labs
`infra/labs-observe-readonly.yml`, `RunnerRoleNamePattern`: the devops box only), and the
instance role must be allowed `sts:AssumeRole` on it (runner.cfn.yaml): neither side alone
lets anything in. Keys are cached per (uid, role) until 5 minutes before they expire, held
in memory only, and never logged.

`aws_broker.py --install` (root): write and start `canopy-aws-broker.service` from this
file's own location. `cloud_runner.py --setup-runners` copies this file and the
kms_broker.py it imports (same sha) into /opt/canopy-runner/aws-broker/ and runs it on
every start of canopy-runners.service, so a box picks the broker up the next time the
updater restarts root's setup; an operator can run it on a live box without touching
any runner.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import os
import pathlib
import re
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kms_broker import (  # noqa: E402  (a sibling file in /opt/canopy-runner)
    ConnectionDeadline,
    Credentials,
    Kms,
    _imds,
    b64u,
    b64u_decode,
    peer_uid,
    read_request,
    sigv4_headers,
)

SOCKET_PATH = os.environ.get("CANOPY_AWS_BROKER_SOCKET", "/run/canopy-aws/sock")
RUNNERS_FILE = os.environ.get("CANOPY_RUNNERS_FILE", "/etc/canopy-runner/runners.json")
UNIT_PATH = pathlib.Path(os.environ.get("CANOPY_SYSTEMD_DIR", "/etc/systemd/system")) / "canopy-aws-broker.service"
#: name -> (role NAME in this machine's account, the agents it is for). The only roles this
#: broker will ever assume. The agents are canopy-web's standing list for the role
#: (settings.CANOPY_AWS_ROLE_AGENTS; tests/test_aws_broker_agents.py keeps the two equal).
#: `labs-observe` is labs-read's old name. Code, not configuration: a change is reviewed.
ROLES: dict[str, tuple[str, frozenset[str]]] = {
    "labs-read": ("labs-jj-observe-readonly", frozenset({"ada", "hal"})),
    "labs-observe": ("labs-jj-observe-readonly", frozenset({"ada", "hal"})),
}
#: Whose vouch counts: vault public keys by their RFC 7638 thumbprint. Jonathan Jackson's
#: (canopy user 7), the person who approves the agents' AWS grants.
VOUCHERS: dict[str, dict] = {
    "WWx6TS76cA9tIlca158Y5ALUoPiWtf2yEN1tUwgUyG4": {
        "kty": "EC", "crv": "P-256",
        "x": "hAZj9fIjmwqmfpSj_kLI2Smao8kfm-knvp86pay0QAs",
        "y": "5Koi93KMJ2Lu6jNZkX4jcAq7zdpg7485nFQqXU9y-pA"},
}
#: canopy-web's id of each agent in `ROLES`: a vouch is signed over the agent's id, not its slug.
AGENT_IDS: dict[str, str] = {"hal": "3", "ada": "5"}
CHARTER_PREFIX = "canopy-vault/v1/charter|"
MAX_VOUCHES = 64
SESSION_SECONDS = 3600
REFRESH_BEFORE = 300
MAX_CONNECTIONS = 16
CONNECTION_DEADLINE_SECONDS = 5.0
TIMEOUT = 15
_STS_BAD = re.compile(r"[^\w+=,.@-]")
_NS = {"sts": "https://sts.amazonaws.com/doc/2011-06-15/"}


def _log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} canopy-aws-broker: {msg}", flush=True)


def sts_name(text: str) -> str:
    out = _STS_BAD.sub("-", text)[:64]
    return out if len(out) >= 2 else (out + "--")[:2]


def turn_user(runner_id: str, slug: str) -> str:
    """The turn broker's name for `slug`'s turn user on runner `runner_id` (turn_broker.turn_user:
    tests/test_aws_broker.py keeps the two equal)."""
    name = f"ct-{runner_id}-{slug}"
    if len(name) <= 32:
        return name
    return "ct-" + hashlib.sha256(f"{runner_id}/{slug}".encode()).hexdigest()[:20]


def user_name(uid: int) -> str:
    import pwd

    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError):
        return ""


def turn_caller(uid: int, runners: dict[int, dict], user_of=user_name) -> tuple[dict, str] | None:
    """(tree runner, agent) when `uid` is the turn user of an agent in `ROLES` on a tree runner
    here, else None. From the kernel's uid and root's files only."""
    if uid <= 0 or uid in runners:
        return None
    name = user_of(uid)
    if not name.startswith("ct-"):
        return None
    agents = set().union(*(a for _, a in ROLES.values()))
    for runner in runners.values():
        rid = str(runner.get("id") or "")
        if runner.get("kind") != "tree" or not rid:
            continue
        for agent in sorted(agents):
            if turn_user(rid, agent) == name:
                return runner, agent
    return None


def load_runners(path: str | None = None) -> dict[int, dict]:
    """{uid: runner} from runners.json — only real runner uids."""
    try:
        doc = json.loads(open(path or RUNNERS_FILE).read())
    except (OSError, ValueError):
        return {}
    out = {}
    for runner in doc.get("runners") or []:
        uid = runner.get("uid")
        if isinstance(uid, int) and uid > 0:
            out[uid] = runner
    return out


class Sts:
    """AssumeRole with the instance role, SigV4-signed by hand (stdlib only)."""

    def __init__(self, creds: Credentials | None = None, opener=urllib.request.urlopen):
        self.creds = creds or Credentials(opener=opener)
        self._opener = opener
        self._account = ""

    def account(self) -> str:
        if not self._account:
            token = _imds("/latest/api/token", put=True, opener=self._opener,
                          headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"})
            info = json.loads(_imds("/latest/meta-data/iam/info", token=token, opener=self._opener))
            # arn:aws:iam::<account>:instance-profile/<name>
            self._account = str(info["InstanceProfileArn"]).split(":")[4]
        return self._account

    def role_arn(self, role: str) -> str:
        return role if role.startswith("arn:") else f"arn:aws:iam::{self.account()}:role/{role}"

    def assume(self, role_arn: str, *, session_name: str, source_identity: str,
               tags: dict[str, str]) -> dict:
        creds = self.creds.get()
        region = os.environ.get("CANOPY_AWS_STS_REGION", "us-east-1")
        host = os.environ.get("CANOPY_AWS_STS_HOST", "") or f"sts.{region}.amazonaws.com"
        params = {"Action": "AssumeRole", "Version": "2011-06-15", "RoleArn": role_arn,
                  "RoleSessionName": session_name, "DurationSeconds": str(SESSION_SECONDS),
                  "SourceIdentity": source_identity}
        for i, (k, v) in enumerate(sorted(tags.items()), start=1):
            params[f"Tags.member.{i}.Key"] = k
            params[f"Tags.member.{i}.Value"] = v
        body = urllib.parse.urlencode(params)
        headers = sigv4_headers(
            creds, region=region, service="sts", host=host, body=body,
            amz_date=time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8", "Host": host})
        req = urllib.request.Request(f"https://{host}/", data=body.encode(), method="POST")
        for k, v in headers.items():
            req.add_header(k, v)
        try:
            with self._opener(req, timeout=TIMEOUT) as resp:
                doc = ET.fromstring(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                code = ET.fromstring(exc.read()).findtext(".//sts:Code", default="", namespaces=_NS)
            except ET.ParseError:
                code = ""
            raise RuntimeError(f"STS AssumeRole answered {exc.code} {code}".strip()) from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f"STS unreachable ({exc.reason})") from None
        c = doc.find(".//sts:Credentials", _NS)
        if c is None:
            raise RuntimeError("STS returned no credentials")
        return {"Version": 1,
                "AccessKeyId": c.findtext("sts:AccessKeyId", namespaces=_NS),
                "SecretAccessKey": c.findtext("sts:SecretAccessKey", namespaces=_NS),
                "SessionToken": c.findtext("sts:SessionToken", namespaces=_NS),
                "Expiration": c.findtext("sts:Expiration", namespaces=_NS),
                "RoleArn": role_arn}


def _expires_at(expiration: str) -> float:
    try:
        return float(calendar.timegm(time.strptime(expiration[:19], "%Y-%m-%dT%H:%M:%S")))
    except (TypeError, ValueError):
        return 0.0


class Cache:
    def __init__(self):
        self._lock = threading.Lock()
        self._items: dict[tuple, dict] = {}

    def get(self, key: tuple, now: float) -> dict | None:
        with self._lock:
            hit = self._items.get(key)
            if hit and _expires_at(hit["Expiration"]) - REFRESH_BEFORE > now:
                return hit
            return None

    def put(self, key: tuple, value: dict) -> None:
        with self._lock:
            self._items[key] = value


# ── a vouch: ECDSA P-256 / SHA-256 verification, stdlib only (it verifies public data, so
# nothing here is secret and constant time does not matter) ─────────────────────────────

_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
      0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    (x1, y1), (x2, y2) = a, b
    if x1 == x2:
        if (y1 + y2) % _P == 0:
            return None
        lam = (3 * x1 * x1 - 3) * pow(2 * y1, -1, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    return x3, (lam * (x1 - x3) - y1) % _P


def _mul(k: int, pt):
    out = None
    while k:
        if k & 1:
            out = _add(out, pt)
        pt = _add(pt, pt)
        k >>= 1
    return out


def p256_verify(jwk: dict, msg: bytes, sig: str) -> bool:
    """Is `sig` (b64u IEEE P1363 r||s, as WebCrypto signs) the ECDSA P-256/SHA-256 signature
    over `msg` by the public `jwk`? Never raises."""
    try:
        x = int.from_bytes(b64u_decode(jwk["x"]), "big")
        y = int.from_bytes(b64u_decode(jwk["y"]), "big")
        raw = b64u_decode(str(sig))
    except Exception:  # noqa: BLE001
        return False
    if len(raw) != 64 or not (0 < x < _P and 0 < y < _P) or (y * y - x * x * x + 3 * x - _B) % _P:
        return False
    r, s = int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")
    if not (0 < r < _N and 0 < s < _N):
        return False
    e = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    w = pow(s, -1, _N)
    pt = _add(_mul(e * w % _N, _G), _mul(r * w % _N, (x, y)))
    return pt is not None and pt[0] % _N == r


def thumbprint(jwk: dict) -> str:
    """RFC 7638 thumbprint of a P-256 public JWK (canopy's `jkt`)."""
    canon = json.dumps({k: jwk[k] for k in ("crv", "kty", "x", "y")}, separators=(",", ":"), sort_keys=True)
    return b64u(hashlib.sha256(canon.encode()).digest())


def vouched(agent: str, jkt: str, vouches) -> bool:
    """Did a pinned voucher sign "this key may read this agent" for `jkt` (zk-v1 §7)?"""
    agent_id = AGENT_IDS.get(agent)
    if not agent_id or not isinstance(vouches, list):
        return False
    msg = f"canopy-vault/v1/endorse|{agent_id}|device|{jkt}|{jkt}".encode()
    for v in vouches[:MAX_VOUCHES]:
        if not isinstance(v, dict) or v.get("key_jkt") != jkt:
            continue
        signer = VOUCHERS.get(str(v.get("by_jkt") or ""))
        if signer and p256_verify(signer, msg, v.get("sig") or ""):
            return True
    return False


def chartered(tree: str, jkt: str, charters) -> bool:
    """Did a pinned voucher approve this fleet key for the whole of `tree` (a fleet charter)?"""
    if not tree or not isinstance(charters, list):
        return False
    for c in charters[:MAX_VOUCHES]:
        if not isinstance(c, dict):
            continue
        statement = c.get("statement")
        if not isinstance(statement, str) or not statement.startswith(CHARTER_PREFIX):
            continue
        parts = statement.split("|")
        if len(parts) != 9 or parts[1] != tree or parts[3] != jkt or parts[7] != "scope=tree":
            continue
        signer = VOUCHERS.get(str(c.get("by_jkt") or ""))
        if signer and p256_verify(signer, statement.encode(), c.get("sig") or ""):
            return True
    return False


def _refuse(why: str) -> dict:
    return {"error": why, "refused": True}


def answer(line: bytes, uid: int, runners: dict[int, dict], sts, cache: Cache, kms,
           now: float | None = None, user_of=user_name) -> dict:
    """The reply to ONE request line from `uid`. Never raises."""
    runner = runners.get(uid)
    turn_agent = ""
    if runner is None:
        found = turn_caller(uid, runners, user_of)
        if found is None:
            return _refuse(f"uid {uid} is not a runner on this machine, nor the turn user of an agent "
                           "this broker serves")
        runner, turn_agent = found
    try:
        req = json.loads(line.decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        return {"error": "the request is not one JSON line"}
    if not isinstance(req, dict):
        return {"error": "the request is not a JSON object"}
    role = str(req.get("role") or "")
    if role not in ROLES:
        return _refuse(f"this broker does not vend a role named {role!r} (it vends: {', '.join(sorted(ROLES))})")
    if turn_agent:
        agent = turn_agent
    else:
        agent = str(runner.get("slug") or "") if runner.get("kind") == "agent" else ""
    if not agent:
        return _refuse("this runner serves several agents, so this machine cannot tell which one asks: "
                       f"{role} goes only to an agent with a runner of its own")
    asked = str(req.get("agent") or agent)
    if asked != agent:
        return _refuse(f"this is {agent}'s runner, and the request names another agent")
    role_name, agents = ROLES[role]
    if agent not in agents:
        return _refuse(f"{role} is not for {agent} on this machine")
    kms_key = str(runner.get("kms_key") or "")
    if not kms_key:
        return _refuse(f"{agent}'s runner here has no key of its own, so nobody can have vouched for it")
    try:
        jkt = thumbprint(kms.public_key(kms_key))
    except Exception as exc:  # noqa: BLE001
        return {"error": f"could not read this runner's key: {str(exc)[:200]}"}
    tree = str(runner.get("workspace") or "") if turn_agent else ""
    if not (vouched(agent, jkt, req.get("vouches")) or chartered(tree, jkt, req.get("charters"))):
        return _refuse(f"nobody this machine trusts has vouched for {agent} on this runner (its key {jkt}): "
                       "a person vouches when they give the agent's vault to the runner")
    name = str(runner.get("name") or runner.get("id") or uid)
    key = (uid, role, agent)
    now = time.time() if now is None else now
    hit = cache.get(key, now)
    if hit:
        return hit
    try:
        out = sts.assume(sts.role_arn(role_name), session_name=sts_name(f"{name}.{agent}"),
                         source_identity=sts_name(f"canopy-agent-{agent}"),
                         tags={"agent": agent, "delivery": "box", "runner": name})
    except Exception as exc:  # noqa: BLE001 — every failure is an answer, never a crash
        return {"error": str(exc)[:300]}
    cache.put(key, out)
    _log(f"uid {uid} ({name}): {role} for agent {agent}, until {out.get('Expiration')}")
    return out


class Broker(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str, sts, kms, runners_loader=load_runners, uid_of=peer_uid):
        self.sts, self.kms, self.runners_loader, self.uid_of = sts, kms, runners_loader, uid_of
        self.cache = Cache()
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(path, _Handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b'{"error": "busy: too many connections"}\n')
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server: Broker = self.server  # type: ignore[assignment]
        deadline = time.monotonic() + CONNECTION_DEADLINE_SECONDS
        try:
            uid = server.uid_of(self.request)
        except OSError:
            uid = -1
        try:
            line = read_request(self.request, deadline)
        except ConnectionDeadline:
            return
        reply = ({"error": "request too long"} if line is None
                 else answer(line.strip(), uid, server.runners_loader(), server.sts, server.cache,
                             server.kms))
        if "error" in reply:
            _log(f"uid {uid}: {reply['error']}")
        try:
            self.request.settimeout(max(0.5, deadline - time.monotonic()))
            self.request.sendall((json.dumps(reply) + "\n").encode())
        except OSError:
            pass


def serve(path: str = SOCKET_PATH) -> None:
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    creds = Credentials()
    server = Broker(path, Sts(creds), Kms(creds))
    os.chmod(path, 0o666)   # any local process may CONNECT; only a runner uid is answered
    _log(f"listening on {path}; vends {', '.join(sorted(ROLES))}")
    server.serve_forever()


UNIT = """[Unit]
Description=Canopy AWS broker: one hour of a read-only AWS role, for an agent's own runner or turn user
After=canopy-runners.service network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=-/etc/canopy-runner/box.env
ExecStart=/usr/bin/python3 {path}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def install(*, run=subprocess.run, unit_path: pathlib.Path | None = None) -> bool:
    """ROOT: write canopy-aws-broker.service for this file and start it. Idempotent;
    restarts the broker only when its unit changed. Returns whether it changed."""
    unit_path = unit_path or UNIT_PATH
    text = UNIT.format(path=os.path.abspath(__file__))
    try:
        changed = unit_path.read_text() != text
    except OSError:
        changed = True
    if changed:
        unit_path.write_text(text)
        run(["systemctl", "daemon-reload"], capture_output=True)
    # --no-block: `--setup-runners` runs this inside canopy-runners.service, which the unit is
    # After=, so waiting for it would be waiting for our own caller to finish.
    run(["systemctl", "enable", "--now", "--no-block", "canopy-aws-broker.service"], capture_output=True)
    if changed:
        run(["systemctl", "restart", "--no-block", "canopy-aws-broker.service"], capture_output=True)
    return changed


if __name__ == "__main__":
    if os.geteuid() != 0:
        sys.exit("canopy-aws-broker runs as root (it holds the instance role)")
    if sys.argv[1:2] == ["--install"]:
        install()
        sys.exit(0)
    serve()
