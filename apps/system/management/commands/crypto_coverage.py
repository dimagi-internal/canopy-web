"""Print the crypto coverage report (`apps/system/crypto_coverage.py`) as JSON.

    manage.py crypto_coverage                 # the whole report
    manage.py crypto_coverage --disallowed    # only what policy would refuse to write today

Exit status 1 with `--fail-on-disallowed` when anything is stored under an algorithm the
policy in force does not allow: the gate a rotation run waits on before the policy is
tightened (docs/architecture/vault-crypto.md § Policy).
"""
from __future__ import annotations

import json
import sys

from django.core.management.base import BaseCommand

from apps.system import crypto_coverage


def _only_disallowed(node):
    if isinstance(node, dict) and "by_alg" in node:
        return node if node["disallowed"] else None
    if isinstance(node, dict):
        kept = {k: v for k, v in ((k, _only_disallowed(v)) for k, v in node.items()) if v}
        return kept or None
    return None


class Command(BaseCommand):
    help = "Count keys, wraps and sealed values per algorithm, per vault (crypto agility)."

    def add_arguments(self, parser):
        parser.add_argument("--disallowed", action="store_true",
                            help="show only the tallies with something the policy no longer allows")
        parser.add_argument("--fail-on-disallowed", action="store_true",
                            help="exit 1 when anything is stored under a disallowed algorithm")

    def handle(self, *args, disallowed=False, fail_on_disallowed=False, **options):
        out = crypto_coverage.report()
        if disallowed:
            out = {"totals": out["totals"], **(_only_disallowed({k: v for k, v in out.items()
                                                                   if k not in ("policy", "totals")}) or {})}
        self.stdout.write(json.dumps(out, indent=2, sort_keys=True))
        if fail_on_disallowed and out["totals"]["disallowed"]:
            sys.exit(1)
