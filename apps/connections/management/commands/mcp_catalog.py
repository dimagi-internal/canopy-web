"""Write or check a provider's MCP catalog snapshot (`apps/connections/mcp_catalog.py`) against its live servers."""
from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from apps.connections import mcp_catalog, providers


class Command(BaseCommand):
    help = ("Compare a provider's committed MCP catalog with what its servers list now (--check, exit 1 on any "
            "difference), or write the snapshot from them (--write).")

    def add_arguments(self, parser) -> None:
        parser.add_argument("provider")
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--check", action="store_true")
        mode.add_argument("--write", action="store_true")

    def handle(self, *args, **options) -> None:
        try:
            cls = providers.get_class(options["provider"])
        except providers.UnknownProvider:
            raise CommandError(f"unknown provider {options['provider']}") from None
        if not cls.mcp_catalog:
            raise CommandError(f"{cls.title} has no MCP catalog")
        path = mcp_catalog.CATALOG_DIR / f"{cls.mcp_catalog}.json"
        old = json.loads(path.read_text(encoding="utf-8"))
        new = mcp_catalog.fetch(mcp_catalog.servers(cls))
        if options["write"]:
            path.write_text(json.dumps(new, indent=1) + "\n", encoding="utf-8")
            self.stdout.write(f"wrote {path.name}: {sum(len(s['tools']) for s in new['servers'])} tools")
            return
        lines = mcp_catalog.diff(old, new)
        for line in lines:
            self.stdout.write(line)
        if lines:
            raise CommandError(f"{len(lines)} difference(s); run --write and review the diff")
        self.stdout.write("catalog matches the live servers")
