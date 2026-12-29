"""Rewrite `apps/agents/aws_actions.json`: which things each AWS action can be limited to, from AWS's own reference.

    uv run --no-project --with policy_sentry python scripts/refresh_aws_actions.py

`apps/agents/aws_limits.py` reads it so a session policy never names a thing an action cannot be limited to (AWS would
then refuse the very call a person approved). policy_sentry (MIT) carries AWS's Service Authorization Reference as data,
with the kinds of thing AWS marks as required. AWS's machine-readable reference (servicereference.us-east-1.amazonaws.com)
adds what that lacks: action names newer than policy_sentry, the API calls whose name is no action (HeadObject) and what
AWS checks for them, and the calls that hand a role over (`iam:PassRole`). A service not in the file still works: its ARNs
go in as given. An action name missing from a service that is here is refused, so run this when AWS adds one.
"""
from __future__ import annotations

import json
import re
import urllib.request
from importlib import resources
from pathlib import Path

SERVICES = ("acm autoscaling cloudformation cloudtrail cloudwatch dynamodb ec2 ec2-instance-connect ecr ecs elasticache "
            "elasticloadbalancing events iam kms lambda logs rds route53 s3 scheduler secretsmanager sns sqs ssm sts").split()
OUT = Path(__file__).resolve().parents[1] / "apps" / "agents" / "aws_actions.json"


def _from_aws(name: str) -> dict:
    url = f"https://servicereference.us-east-1.amazonaws.com/v1/{name}/{name}.json"
    with urllib.request.urlopen(url, timeout=30) as answer:  # noqa: S310 — a fixed https host
        return json.load(answer)


def main() -> None:
    source = json.loads((resources.files("policy_sentry") / "shared/data/iam-definition.json").read_text())
    lines = []
    for name in SERVICES:
        service, aws = source[name], _from_aws(name)
        checks = {each["Name"]: [f"{a['Service']}:{a['Name']}" for a in each.get("AuthorizedActions", [])]
                  for each in aws.get("Operations", [])}
        known = {*service["privileges"], *(each["Name"] for each in aws["Actions"])}
        row = {
            # kind of thing -> its ARN, `*` for each part that varies
            "arns": {kind.replace(" ", "-"): re.sub(r"\$\{[^}]+\}", "*", each["arn"].replace("${Partition}", "aws"))
                     for kind, each in sorted(service["resources"].items())},
            # action -> the kinds it can be limited to, `!` on one AWS always checks; "" is none
            "actions": {action: " ".join(kind.replace(" ", "-") + ("!" if each["required"] else "")
                                         for kind, each in sorted(spec["resource_types"].items()) if kind)
                        for action, spec in sorted(service["privileges"].items())},
            # actions AWS has and policy_sentry does not yet: what they can be limited to is not known here
            "newer": sorted(known - set(service["privileges"])),
            # an API call that is no action -> this service's actions AWS may check for it
            "calls": {call: " ".join(a.split(":")[1] for a in actions if a.startswith(f"{name}:"))
                      for call, actions in sorted(checks.items()) if call not in known},
            # actions whose call may hand a role to a service
            "passes_role": sorted(call for call, actions in checks.items() if call in known and "iam:PassRole" in actions)}
        lines.append(f"{json.dumps(name)}: {json.dumps(row, separators=(',', ':'))}")
    OUT.write_text("{\n" + ",\n".join(lines) + "\n}\n")
    print(f"{OUT}: {len(SERVICES)} services, {OUT.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
