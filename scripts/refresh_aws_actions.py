"""Rewrite `apps/agents/aws_actions.json`: which things each AWS action can be limited to, from AWS's own reference.

    uv run --no-project --with policy_sentry python scripts/refresh_aws_actions.py

`apps/agents/aws_limits.py` reads it so a session policy never names a thing an action cannot be limited to (AWS would
then refuse the very call a person approved). policy_sentry (MIT) carries AWS's Service Authorization Reference as data,
with the kinds of thing AWS marks as required. A service or action not in the file still works: its ARNs go in as given.
"""
from __future__ import annotations

import json
import re
from importlib import resources
from pathlib import Path

SERVICES = ("acm autoscaling cloudformation cloudtrail cloudwatch dynamodb ec2 ec2-instance-connect ecr ecs elasticache "
            "elasticloadbalancing events iam kms lambda logs rds route53 s3 scheduler secretsmanager sns sqs ssm sts").split()
OUT = Path(__file__).resolve().parents[1] / "apps" / "agents" / "aws_actions.json"


def main() -> None:
    source = json.loads((resources.files("policy_sentry") / "shared/data/iam-definition.json").read_text())
    lines = []
    for name in SERVICES:
        service = source[name]
        row = {
            # kind of thing -> its ARN, `*` for each part that varies
            "arns": {kind.replace(" ", "-"): re.sub(r"\$\{[^}]+\}", "*", each["arn"].replace("${Partition}", "aws"))
                     for kind, each in sorted(service["resources"].items())},
            # action -> the kinds it can be limited to, `!` on one AWS always checks; "" is none
            "actions": {action: " ".join(kind.replace(" ", "-") + ("!" if each["required"] else "")
                                         for kind, each in sorted(spec["resource_types"].items()) if kind)
                        for action, spec in sorted(service["privileges"].items())}}
        lines.append(f"{json.dumps(name)}: {json.dumps(row, separators=(',', ':'))}")
    OUT.write_text("{\n" + ",\n".join(lines) + "\n}\n")
    print(f"{OUT}: {len(SERVICES)} services, {OUT.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
