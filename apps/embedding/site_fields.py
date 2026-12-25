"""What each field of a host site is called, in the order the Host sites page asks for them.

One label per field, for everything a person reads: the page (`frontend/src/pages/hostSites/fields.ts` holds the same
list), refusals, the connection test, the approval's preview, the API's descriptions and the docs. The API's own field
names are a contract and stay as they are. `tests/test_host_site_labels.py` fails when any of them drifts.
"""
from __future__ import annotations

#: API field -> the label on the page, in the page's order.
LABELS: dict[str, str] = {
    "name": "Name",
    "jwks_url": "Signing keys URL",
    "public_keys": "Public key",
    "origins": "Site URLs",
    "agents": "Agents it may offer",
    "show_on_canopy_pages": "Show the agent panel on canopy's own pages",
    "host_issuer": "Sign-in issuer",
    "host_mcp_resource": "MCP server",
    "default_agent": "Default agent",
    "reply_webhook_url": "Reply webhook URL",
    "reply_mode": "Reply mode",
}

NAME = LABELS["name"]
KEYS_URL = LABELS["jwks_url"]
PUBLIC_KEY = LABELS["public_keys"]
SITE_URLS = LABELS["origins"]
AGENTS = LABELS["agents"]
ISSUER = LABELS["host_issuer"]
MCP_SERVER = LABELS["host_mcp_resource"]
REPLY_WEBHOOK = LABELS["reply_webhook_url"]


def described(field: str, what: str) -> str:
    """An API field's description, led by the words on the screen, so an agent telling a person what to type uses them."""
    return f'"{LABELS[field]}" on the Host sites page. {what}'
