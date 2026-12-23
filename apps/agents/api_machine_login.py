"""`POST /api/agents/{slug}/machine-login` — the agent's stored login, signed for by a machine.

Trades the stored login plus an approved device key's proof for a short-lived login as the
agent (`apps/harness/machine_logins.py`).
"""
from __future__ import annotations

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import TYPE_AUTH, ProblemError
from apps.api.route_gates import gate
from apps.harness import machine_logins
from apps.tokens import stored_login

from .credentials.credential_resolve import device_key_from_proof
from .models import Agent
from .schemas.stored_login import MachineLoginOut

router = Router(auth=session_auth, tags=["agents"])


@router.post("/{slug}/machine-login", response={201: MachineLoginOut},
             summary="Trade an agent's stored login and this machine's signature for a short-lived login")
# the agent's own stored token AND an active device key of a machine that may hold the agent
@gate("agent-login", "device-proof", kind="ephemeral-credential", step_up="needs the machine's device key")
def create_machine_login(request: HttpRequest, slug: str):
    """A login as the agent for the machine that signed this request, valid for 12 hours.
    Send the agent's stored canopy login as the bearer and a device proof for this URL
    (`DPoP`, or `X-Canopy-Aws-Proof` on an EC2 box). 404 unless the bearer is this agent's
    stored login: a person's token, or a login issued for a turn, gets none. 401 without a
    proof from an approved key of a machine that may hold the agent. It ends early when
    that key is revoked."""
    cred = getattr(request, "auth_credential", None) or {}
    agent = Agent.objects.select_related("user", "workspace").filter(slug=slug).first()
    if agent is None or not stored_login.is_pat(cred) or stored_login.agent_for_token(cred.get("id")) != agent.pk:
        raise HttpError(404, "agent not found")
    key, refused, _ = device_key_from_proof(request, agent)
    if key is None:
        raise ProblemError(401, "Device proof required", type_=TYPE_AUTH,
                           detail=f"device_proof_required: {refused}")
    raw, token = machine_logins.issue(agent, key)
    return 201, MachineLoginOut(token=raw, expires_at=token.expires_at, agent_slug=agent.slug,
                                machine=key.runner.name)
