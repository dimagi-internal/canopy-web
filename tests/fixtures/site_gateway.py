"""canopy-web as the gateway to a host's MCP, the world its suites share: a real
FastMCP server standing in for the host (checking every DPoP proof the way the
contract tells a host to), and canopy's side of one visitor's conversation on it.

Plain builders, not plugin fixtures: each suite wraps them in its own `host` / `w`
fixtures (`tests/test_site_gateway.py`, `tests/test_execution_statement.py`).
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
from datetime import timedelta

import httpx2
import jwt
from asgiref.sync import async_to_sync, sync_to_async
from canopy_sdk import contract
from django.contrib.auth.models import User
from django.utils import timezone
from fastmcp import FastMCP
from mcp.server.auth.middleware.auth_context import AuthenticatedUser, auth_context_var

from apps.agents import roles
from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.common.encryption import encrypt_secret
from apps.contacts.models import Contact
from apps.harness import caller_tokens
from apps.harness.models import Turn
from apps.host_grants import client_identity, host_gateway
from apps.mcp.auth import CanopyPATVerifier
from apps.mcp.server import mcp
from apps.tokens.models import AppCredential, AppCredentialAgent, HostGrant
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.access_helpers import allow, declare, editors_run

RESOURCE = "https://host.test/mcp/"
HOST_TOKEN = "host-at-SECRET"
IFACE = {"capabilities": {
    "connect": {"sites": ["connect-labs"],
                "ceiling": ["mcp__*connect_labs__marketplace_*"],
                "tools": ["mcp__*canopy-web__who_is_asking"]},
    "ask": {"tools": ["mcp__*canopy-web__who_is_asking"]},
}}


def let_visitors_in(agent, profiles=("connect", "ask")):
    """Members and contacts may use each named profile (read mode, stamped `ask` here, is what a
    `read_only` line opens), and workspace editors run the agent, manually: IFACE's access list."""
    for name in profiles:
        for contact in (True, False):
            if name == "ask":
                allow(agent, role=roles.READ_ONLY, contact=contact)
            else:
                allow(agent, capability=name, contact=contact)
    editors_run(agent)


# --- the host -------------------------------------------------------------------


class HostMCP:
    """A real MCP server behind a middleware that enforces DPoP as the contract
    requires of a host, and records what it saw."""

    def __init__(self):
        self.seen: list[dict] = []
        self.calls: list[str] = []
        server = FastMCP("host")

        @server.tool
        def marketplace_orgs_get() -> dict:
            self.calls.append("marketplace_orgs_get")
            return {"orgs": ["llo-foo"]}

        @server.tool
        def marketplace_rounds_list() -> dict:
            self.calls.append("marketplace_rounds_list")
            return {"rounds": []}

        @server.tool
        def admin_delete_everything() -> dict:
            self.calls.append("admin_delete_everything")
            return {"deleted": True}

        self.inner = server.http_app(path="/mcp/", stateless_http=True, json_response=True)
        self.app = self._verify

    async def _verify(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            self.seen.append(headers)
            error = self._check(scope, headers)
            if error:
                body = error.encode()
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.inner(scope, receive, send)

    def _check(self, scope, headers) -> str:
        auth = headers.get("authorization", "")
        if auth != f"DPoP {HOST_TOKEN}":
            return "bad authorization"
        proof = headers.get("dpop", "")
        try:
            jwk = jwt.get_unverified_header(proof)["jwk"]
            claims = jwt.decode(proof, jwt.PyJWK.from_dict(jwk).key,
                                algorithms=list(contract.GRANT_ALGORITHMS))
        except Exception as exc:  # noqa: BLE001
            return f"bad proof {exc}"
        if jwt.get_unverified_header(proof).get("typ") != "dpop+jwt":
            return "bad typ"
        if client_identity.thumbprint(jwk) != client_identity.dpop_jkt():
            return "proof key is not the bound key"
        if claims["htm"] != scope["method"]:
            return "htm"
        if claims["htu"] != f"https://host.test{scope['path']}":
            return f"htu {claims['htu']}"
        ath = base64.urlsafe_b64encode(hashlib.sha256(HOST_TOKEN.encode()).digest()).decode()
        if claims.get("ath") != ath.rstrip("="):
            return "ath"
        return ""

    def lifespan(self):
        return self.inner.router.lifespan_context(self.inner)


def host_side():
    """The host's verifier for canopy's statements, configured as connect-labs would be:
    `(HostConfig, ClientKeyResolver over canopy's own metadata, a fresh jti store)`."""
    from canopy_sdk.host import ClientKeyResolver, HostConfig
    from canopy_sdk.keys import generate_private_key
    from canopy_sdk.stores import MemoryJtiStore

    config = HostConfig(signing_key=generate_private_key("EdDSA"), resource=RESOURCE,
                        canopy_client_id=client_identity.client_id())
    docs = {client_identity.client_id(): client_identity.client_metadata(),
            client_identity.jwks_uri(): client_identity.published_jwks()}
    return config, ClientKeyResolver(fetch_json=docs.__getitem__), MemoryJtiStore()


def host_mcp(monkeypatch):
    h = HostMCP()
    monkeypatch.setattr(host_gateway, "_transport_override", httpx2.ASGITransport(app=h.app))
    return h


# --- canopy's side ----------------------------------------------------------------


def world():
    owner = User.objects.create_user("op", "op@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="ace", name="ACE", workspace=ws, owner=owner)
    declare(agent, IFACE["capabilities"])
    let_visitors_in(agent)
    app = AppCredential.create_credential(name="connect-labs", created_by=owner, workspace=ws)
    app.host_issuer = "https://host.test"
    app.host_mcp_resource = RESOURCE
    app.save()
    AppCredentialAgent.objects.create(app=app, agent=agent)
    # The visitor is a canopy USER arriving as themselves — a viewer of the workspace,
    # so the interface confines them. Only a user holds an act-as-you permission (a
    # contact has no passkey to confirm one with); the contact row is kept for the
    # tests that need one.
    visitor = User.objects.create_user("gillian", "gillian@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=visitor, workspace=ws, role=WorkspaceMembership.VIEWER)
    contact = Contact.objects.create(workspace=ws, app=app, external_id="u-42",
                                     display_name="Gillian", source=Contact.SOURCE_EMBED)
    session = Session.objects.create(workspace=ws, agent=agent, created_by=visitor,
                                     metadata={"embed_app": "connect-labs"},
                                     page_state={"resource": "labs-marketplace://orgs",
                                                 "backing_tool": "marketplace_orgs_get"})
    turn = Turn.objects.create(chat_session=session, prompt="which orgs?",
                               initiator_user=visitor, initiator_kind="user",
                               capability="connect")
    return {"owner": owner, "ws": ws, "agent": agent, "app": app, "contact": contact,
            "visitor": visitor, "session": session, "turn": turn}


def grant(w, *, acted=True, **over):
    """A grant for the world's visitor, confirmed with their passkey unless
    `confirmed_at=None` says it is still waiting."""
    now = timezone.now()
    fields = {"app": w["app"], "subject": "u-42", "user": w["visitor"],
              "access_token_enc": encrypt_secret(HOST_TOKEN), "scope": "marketplace:read",
              "resource": RESOURCE, "dpop_jkt": client_identity.dpop_jkt(),
              "expires_at": now + timedelta(minutes=10), "confirmed_at": now}
    fields.update(over)
    row = HostGrant.objects.create(**fields)
    return acted_with(row) if acted else row


def acted_with(grant):
    """The person's page acted, holding `grant`, in every conversation there is (as a
    send or a page-state declaration does: `note_host_grant`) — a conversation reads
    only through the grant of the page that last acted in it as that person."""
    from apps.canopy_sessions.models import Session
    from apps.canopy_sessions.services import note_host_grant

    for session in Session.objects.all():
        note_host_grant(session, grant.pk, user=grant.user if grant.contact_id is None else None,
                        contact=grant.contact)
    return grant


@contextlib.contextmanager
def as_token(raw):
    access = async_to_sync(CanopyPATVerifier().verify_token)(raw)
    assert access is not None
    tok = auth_context_var.set(AuthenticatedUser(access))
    try:
        yield access
    finally:
        auth_context_var.reset(tok)


def call(host, name, args):
    async def main():
        async with host.lifespan():
            try:
                return True, await mcp.call_tool(name, args)
            except Exception as exc:  # noqa: BLE001 - re-raised outside the task group
                return False, exc
    ok, out = async_to_sync(main)()
    if not ok:
        raise out
    return out


def visitor(w):
    return as_token(caller_tokens.mint(w["turn"]))


def through(host, fn):
    """What the sync `fn` returned, run while `host` is up."""
    async def main():
        async with host.lifespan():
            return await sync_to_async(fn, thread_sensitive=True)()
    return async_to_sync(main)()
