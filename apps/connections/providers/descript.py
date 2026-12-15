"""Descript (its MCP server): OAuth 2.0 authorization-code flow with PKCE, against an
OAuth client registered at Descript's authorization server.

What differs from the generic provider: the sign-in is for one resource, Descript's MCP
server, named to the authorize endpoint (`resource`, RFC 8707) as every MCP client does;
the refresh token may rotate; the API host is fixed (no per-account `instance_url`); and
identity is the OpenID Connect userinfo. A connection reaches the one Descript Drive the
person was signed in to when they clicked Allow.

Descript has no page for creating an OAuth client: canopy registers the workspace's own
at the first connect (`register_url`), so nobody sets Descript up.
"""
from __future__ import annotations

from collections.abc import Mapping

import requests

from .base import Identity, Provider, ProviderError, ProviderUnavailable, TokenResponse

AUTHORIZE_URL = "https://web.descript.com/authorize"
TOKEN_URL = "https://auth.descript.com/v1/oauth2/token"
REVOKE_URL = "https://auth.descript.com/v1/oauth2/revoke"
REGISTER_URL = "https://auth.descript.com/v1/oauth2/register"
USERINFO_URL = "https://auth.descript.com/v1/oauth2/userinfo"
#: What an access token is for, and where a holder sends it.
MCP_URL = "https://api.descript.com/v2/mcp"


class DescriptProvider(Provider):
    name = "descript"
    title = "Descript"
    # The scopes the MCP server asks for, plus `email`, which only names the account in the UI.
    scopes = ("openid", "profile", "email", "offline_access", "mcp:call_tool", "mcp:full_access")
    # None are required by name: the `scope` Descript's token endpoint returns does not reliably
    # name the MCP scopes (its authorization server does not list them), and a check on it refused
    # a grant that had been allowed in full. `identity()` proves the grant instead: the userinfo
    # answers only for `openid`, and the MCP server answers only a token it accepts. A grant with
    # no refresh token is refused on its own.
    required_scopes = ()
    rotates_refresh_token = True
    register_url = REGISTER_URL

    def authorize_url_base(self) -> str:
        return AUTHORIZE_URL

    def token_url(self) -> str:
        return TOKEN_URL

    def revoke_url(self) -> str:
        return REVOKE_URL

    def authorize_params(self, *, owner_kind, owner) -> Mapping[str, str]:
        return {"resource": MCP_URL}

    def identity(self, token: TokenResponse) -> Identity:
        resp = self._call(
            requests.get, USERINFO_URL, "identity lookup",
            headers={"Authorization": f"Bearer {token.access_token}", "Accept": "application/json"},
        )
        if resp.status_code != 200:
            raise self._error(resp, "identity lookup")
        body = self._json(resp, "identity lookup")
        sub = str(body.get("sub") or "")
        if not sub:
            raise ProviderError("Descript identity response had no sub")
        self._check_mcp(token)
        email = str(body.get("email") or "").strip().lower()
        return Identity(account_id=sub, label=email or str(body.get("name") or "") or sub,
                        email=email if body.get("email_verified") is True else "")

    def _check_mcp(self, token: TokenResponse) -> None:
        """Refuse a grant the MCP server will not take: an MCP `initialize` with the token
        (no tool is called and nothing changes in Descript)."""
        resp = self._call(
            requests.post, MCP_URL, "MCP check", allow_redirects=False,
            headers={"Authorization": f"Bearer {token.access_token}", "Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "canopy", "version": "1"}}},
        )
        if resp.status_code >= 500 or resp.status_code == 429 or 300 <= resp.status_code < 400:
            raise ProviderUnavailable(f"Descript MCP check failed ({resp.status_code})")
        if resp.status_code != 200:
            raise ProviderError(f"Descript's MCP server refused the grant ({resp.status_code})",
                                code="insufficient_scope")
