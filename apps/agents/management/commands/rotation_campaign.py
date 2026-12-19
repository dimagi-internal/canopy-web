"""Rotation campaigns from the shell (`credentials/rotation_campaigns.py`; the API is
`/api/crypto/rotation-campaigns`, the same as MCP tools).

    manage.py rotation_campaign start --reason "move to RSA-4096" --mode when_ready \\
        [--vault ID …] [--conversations all|none|ID …] [--policy target|current] \\
        [--deadline 2027-01-31T00:00:00Z] [--by EMAIL]
    manage.py rotation_campaign status [ID] [--entries] [--state waiting]
    manage.py rotation_campaign check [ID]          # re-read every vault and conversation now (else every active campaign)
    manage.py rotation_campaign cancel ID
    manage.py rotation_campaign downgrade-readiness [--fail]   # is every active runner writing what the guard needs

Every vault is in scope unless `--vault` names some. Prints JSON.
"""
from __future__ import annotations

import json
import sys

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_datetime

from apps.agents.credentials import rotation_campaigns
from apps.agents.models import RotationCampaign


class Command(BaseCommand):
    help = "Start, read, check or cancel a vault-key rotation campaign (crypto agility)."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        start = sub.add_parser("start")
        start.add_argument("--reason", required=True)
        start.add_argument("--mode", required=True, choices=["when_ready", "immediate"])
        start.add_argument("--vault", action="append", default=[], help="a vault id (repeat); default every vault")
        start.add_argument("--no-vaults", action="store_true", help="conversations only")
        start.add_argument("--conversations", nargs="+", default=["none"],
                           help="all, none (the default) or session ids")
        start.add_argument("--policy", default="target",
                           help="target (RSA-4096 only, the default), current, or a JSON {\"kem\": {…}}")
        start.add_argument("--deadline", default="", help="ISO 8601, when_ready only")
        start.add_argument("--by", default="", help="the superuser it is started as (recorded, and files tasks)")
        status = sub.add_parser("status")
        status.add_argument("id", nargs="?")
        status.add_argument("--entries", action="store_true", help="every vault and conversation in it")
        status.add_argument("--state", default="")
        check = sub.add_parser("check")
        check.add_argument("id", nargs="?")
        cancel = sub.add_parser("cancel")
        cancel.add_argument("id")
        ready = sub.add_parser("downgrade-readiness")
        ready.add_argument("--fail", action="store_true", help="exit 1 when a runner is behind")

    def _out(self, data) -> None:
        self.stdout.write(json.dumps(data, indent=2, sort_keys=True, default=str))

    def _campaign(self, pk) -> RotationCampaign:
        c = RotationCampaign.objects.filter(pk=pk).first()
        if c is None:
            raise CommandError(f"no rotation campaign {pk}")
        return c

    def handle(self, *args, action, **o):
        if action == "start":
            by = None
            if o["by"]:
                by = get_user_model().objects.filter(email__iexact=o["by"]).first()
                if by is None or not by.is_superuser:
                    raise CommandError(f"--by {o['by']}: no superuser with that email")
            policy = o["policy"]
            if policy.startswith("{"):
                policy = json.loads(policy)
            deadline = None
            if o["deadline"]:
                deadline = parse_datetime(o["deadline"])
                if deadline is None:
                    raise CommandError("--deadline is an ISO 8601 date and time")
            convs = o["conversations"]
            scope = {"vaults": "none" if o["no_vaults"] else (o["vault"] or "all"),
                     "conversations": convs[0] if convs in (["all"], ["none"]) else convs}
            try:
                c = rotation_campaigns.start(reason=o["reason"], mode=o["mode"], scope=scope, target_policy=policy,
                                             deadline=deadline, by=by)
            except rotation_campaigns.CampaignError as exc:
                raise CommandError(str(exc)) from exc
            self._out(rotation_campaigns.campaign_out(c))
        elif action == "status":
            if o["id"]:
                self._out(rotation_campaigns.campaign_out(self._campaign(o["id"]), items=o["entries"] or bool(o["state"]),
                                                          state=o["state"]))
            else:
                self._out([rotation_campaigns.campaign_out(c) for c in RotationCampaign.objects.all()[:50]])
        elif action == "check":
            if o["id"]:
                self._out(rotation_campaigns.campaign_out(rotation_campaigns.check(self._campaign(o["id"]))))
            else:
                self._out({"checked": rotation_campaigns.tick()})
        elif action == "cancel":
            self._out(rotation_campaigns.campaign_out(rotation_campaigns.cancel(self._campaign(o["id"]))))
        elif action == "downgrade-readiness":
            out = rotation_campaigns.downgrade_readiness()
            self._out(out)
            if o["fail"] and not out["ready"]:
                sys.exit(1)
