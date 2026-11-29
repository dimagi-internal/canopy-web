#!/usr/bin/env python3
"""Render a runner fleet's stack template (`fleet.cfn.yaml` → `fleet.rendered.cfn.yaml`).

A fleet member is built exactly as a single box is: the same cloud-init, from the
same place. So the fleet template does not carry a copy of it — it has one line,
`__RUNNER_USER_DATA__`, and this replaces it with runner.cfn.yaml's own UserData,
changed in exactly two ways (`member_user_data`):

* `RUNNER_NAME` is `<fleet>-<instance id>`, read from IMDS at boot, not a parameter:
  every member is its own runner, and the fleet's join (canopy-web
  apps/harness/fleets.py) accepts an instance only under that name;
* box.env says it is a fleet member — the group and its launch lifecycle hook —
  which turns on `cloud_runner.py --fleet-ready` (it completes the hook once the box
  has bootstrapped).

And, with `--egress-addresses N` (fleet.sh: MaxMembers + WarmPoolSize), the fleet's own
Elastic IPs: N `AWS::EC2::EIP`s tagged `canopy-fleet-egress: <fleet>` in place of
`__EGRESS_ADDRESSES__`, their addresses as the `EgressIps` output in place of
`__EGRESS_OUTPUT__`, and `RUNNER_FLEET_EGRESS` in box.env, so each member claims a free one
at boot (`cloud_runner.claim_egress_address`) and leaves from an address the labs roles can
name (connect-labs RunnerEgressIps). N = 0 renders none.

Stdlib only, like everything that runs beside up.sh. Usage:

    python3 fleet_template.py fleet.cfn.yaml runner.cfn.yaml [--egress-addresses N] > fleet.rendered.cfn.yaml
"""
from __future__ import annotations

import re
import sys

PLACEHOLDER = "__RUNNER_USER_DATA__"
#: How the box's own name is written into box.env (runner.cfn.yaml).
NAME_LINE = "RUNNER_NAME=${RunnerName}"
#: A member's name: the fleet's, then its instance id without "i-". IMDSv2 — the
#: script runs as root, the only user IMDS is open to on a box.
MEMBER_NAME_LINE = (
    "RUNNER_NAME=${FleetName}-$(T=$(curl -fsS -X PUT http://169.254.169.254/latest/api/token "
    "-H 'X-aws-ec2-metadata-token-ttl-seconds: 60'); curl -fsS -H \"X-aws-ec2-metadata-token: $T\" "
    "http://169.254.169.254/latest/meta-data/instance-id | sed 's/^i-//')"
)
FLEET_LINES = ("RUNNER_FLEET=${FleetName}", "RUNNER_FLEET_GROUP=${GroupName}",
               "RUNNER_FLEET_HOOK=${LifecycleHookName}")
#: box.env's line telling a member to claim one of its fleet's addresses (the tag's value).
EGRESS_LINE = "RUNNER_FLEET_EGRESS=${FleetName}"
EGRESS_PLACEHOLDER, EGRESS_OUTPUT_PLACEHOLDER = "__EGRESS_ADDRESSES__", "__EGRESS_OUTPUT__"
#: The tag a fleet's own Elastic IPs carry (the member role may associate only these).
EGRESS_TAG = "canopy-fleet-egress"


def runner_user_data(runner_template: str) -> list[str]:
    """runner.cfn.yaml's UserData `!Sub |` body, as its lines (indentation kept)."""
    lines = runner_template.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "Fn::Base64: !Sub |")
    indent = len(lines[start + 1]) - len(lines[start + 1].lstrip())
    body = []
    for line in lines[start + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line)
    while body and not body[-1].strip():
        body.pop()
    return body


def member_user_data(body: list[str], *, egress: bool = False) -> list[str]:
    """The box's UserData as a fleet member's (the changes in the module doc)."""
    names = [i for i, line in enumerate(body) if line.strip() == NAME_LINE]
    if len(names) != 1:
        raise SystemExit(f"runner.cfn.yaml must write {NAME_LINE!r} exactly once (found {len(names)})")
    i = names[0]
    pad = body[i][: len(body[i]) - len(body[i].lstrip())]
    lines = FLEET_LINES + ((EGRESS_LINE,) if egress else ())
    return body[:i] + [pad + MEMBER_NAME_LINE] + [pad + line for line in lines] + body[i + 1:]


def egress_resources(n: int, pad: str) -> list[str]:
    """N Elastic IPs tagged for this fleet, as template lines at `pad`."""
    out = []
    for k in range(1, n + 1):
        out += [f"{pad}EgressAddress{k}:", f"{pad}  Type: AWS::EC2::EIP", f"{pad}  Properties:",
                f"{pad}    Domain: vpc", f"{pad}    Tags:",
                f"{pad}      - {{ Key: {EGRESS_TAG}, Value: !Ref FleetName }}",
                f"{pad}      - {{ Key: Name, Value: !Sub 'canopy-fleet-${{FleetName}}-egress-{k}' }}"]
    return out


def egress_output(n: int, pad: str) -> list[str]:
    if not n:
        return []
    refs = ", ".join(f"!Ref EgressAddress{k}" for k in range(1, n + 1))
    return [f"{pad}EgressIps:", f"{pad}  Description: The members' addresses (the labs roles' RunnerEgressIps).",
            f"{pad}  Value: !Join [',', [{refs}]]"]


def render(fleet_template: str, runner_template: str, *, egress_addresses: int = 0) -> str:
    if egress_addresses < 0:
        raise SystemExit("--egress-addresses must be 0 or more")
    out = []
    for line in fleet_template.splitlines():
        pad = line[: len(line) - len(line.lstrip())]
        if line.strip() == EGRESS_PLACEHOLDER:
            out += egress_resources(egress_addresses, pad)
            continue
        if line.strip() == EGRESS_OUTPUT_PLACEHOLDER:
            out += egress_output(egress_addresses, pad)
            continue
        if line.strip() != PLACEHOLDER:
            out.append(line)
            continue
        body = member_user_data(runner_user_data(runner_template), egress=egress_addresses > 0)
        base = min(len(b) - len(b.lstrip()) for b in body if b.strip())
        out += [(pad + b[base:]) if b.strip() else "" for b in body]
    text = "\n".join(out) + "\n"
    for marker in (PLACEHOLDER, EGRESS_PLACEHOLDER, EGRESS_OUTPUT_PLACEHOLDER):
        if marker in text:
            raise SystemExit(f"{marker} must be a line of its own")
    if re.search(r"\$\{RunnerName\}", text):
        raise SystemExit("a fleet member has no RunnerName parameter")
    return text


if __name__ == "__main__":
    args = sys.argv[1:]
    n = 0
    if "--egress-addresses" in args:
        i = args.index("--egress-addresses")
        try:
            n = int(args[i + 1])
        except (IndexError, ValueError):
            raise SystemExit(__doc__) from None
        args = args[:i] + args[i + 2:]
    if len(args) != 2:
        raise SystemExit(__doc__)
    with open(args[0]) as f, open(args[1]) as g:
        sys.stdout.write(render(f.read(), g.read(), egress_addresses=n))
