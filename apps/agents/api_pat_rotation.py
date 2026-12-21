"""/api/agents/{slug}/pat-rotation — renewal of the agent's own canopy login.
"""
from __future__ import annotations

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import ProblemError
from apps.api.route_gates import gate
from apps.events import audit
from apps.passkeys import stepup
from apps.tokens import kinds as token_kinds

from .credentials import (
    agent_mints,
    pat_rotation,
)
from .gates import (
    agent_for_admin,
    agent_for_read,
)
from .schemas import (
    OwnPatRotateIn,
    OwnPatRotateOut,
    PatRotationIn,
    PatRotationOut,
)

router = Router(auth=session_auth, tags=["agents"])

# The credential rotated is `pat_rotation.CANOPY_PAT_REF`, the agent's canopy login.
@router.get("/{slug}/pat-rotation", response=PatRotationOut,
            summary="This agent's canopy login rotation: setting, next due, history")
@gate("agent-admin")
def get_pat_rotation(request: HttpRequest, slug: str) -> PatRotationOut:
    """Never a token. The agent's owner or an admin."""

    agent = agent_for_admin(request, slug)
    return PatRotationOut(**pat_rotation.status(agent, viewer=request.user))


@router.patch("/{slug}/pat-rotation", response=PatRotationOut,
              summary="Turn automatic canopy login rotation on or off")
@gate("agent-admin", setting=True)  # turning it on also asks mint_agent_canopy_token's guard
def set_pat_rotation(request: HttpRequest, slug: str, payload: PatRotationIn) -> PatRotationOut:
    """`{enabled, period_days}` (default 30, 1-365). This route only records the
    setting: while it is on, canopy-web mints a new token for the agent's own
    canopy login every `period_days` (counted from the last rotation, else from
    when the credential was last written) and files it for approval (`waiting`);
    once someone who manages the vault approves it, it is the agent's
    `CANOPY_WEB_PAT` (a runner picks it up at its next `canopy cred sync`), and
    the old token stays valid for 24 h and is then revoked.
    The agent's token expires after the PAT default lifetime, so `period_days`
    is silently lowered to 14 days short of that and the token is always
    replaced first. Turning it on is refused (nothing is saved) with 409 when
    nobody holds a key that could read a new token (no approved device or
    member vault key), 422 when the agent has no canopy login of its own or no
    stored `CANOPY_WEB_PAT`, and 403 when that login has ever signed in
    interactively (it may be a person's) unless the caller is a workspace
    owner. Turning it off needs only the gate. The agent's owner or an admin."""

    agent = agent_for_admin(request, slug)
    before = (agent.pat_rotation_enabled, agent.pat_rotation_days)
    if payload.enabled:
        refusal = pat_rotation.enable_refusal(agent, request.user)
        if refusal:
            raise HttpError(refusal.status, str(refusal))
        if not agent.pat_rotation_enabled:
            agent.pat_rotation_enabled_by = request.user
    agent.pat_rotation_enabled = payload.enabled
    agent.pat_rotation_days = min(payload.period_days, pat_rotation.max_days())
    agent.save(update_fields=["pat_rotation_enabled", "pat_rotation_days",
                              "pat_rotation_enabled_by", "updated_at"])
    audit.note_change(scope=f"agent:{agent.slug}/pat-rotation",
                      before=f"{'on' if before[0] else 'off'}/{before[1]}d",
                      after=f"{'on' if payload.enabled else 'off'}/{payload.period_days}d")
    return PatRotationOut(**pat_rotation.status(agent, viewer=request.user))


@router.post("/{slug}/pat-rotation/rotate", response=PatRotationOut,
             summary="Rotate this agent's canopy login now")
@gate("agent-admin", setting=True, step_up=True)  # browser: + passkey step-up; token allowed
def rotate_pat_now(request: HttpRequest, slug: str) -> PatRotationOut:
    """The same rotation the schedule does, now, whether or not rotation is on:
    a new token is minted and filed for approval (`waiting`: the approval's page,
    and whether you may approve it). Once approved it is the canopy login and the
    old one stays valid for 24 h, then is revoked; until then the old one keeps
    working. While one waits, calling again returns it. It changes a secret, so
    from a browser it needs a fresh passkey step-up (403 `step_up_required`); a
    token may call it. The owner or an admin."""

    agent = agent_for_admin(request, slug)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    try:
        pat_rotation.rotate(agent, trigger="manual", actor=request.user)
    except pat_rotation.RotationRefused as exc:
        raise HttpError(exc.status, str(exc)) from exc
    agent.refresh_from_db()
    return PatRotationOut(**pat_rotation.status(agent, viewer=request.user))


@router.post("/{slug}/pat-rotation/own", response=OwnPatRotateOut,
             summary="An agent rotates its OWN canopy token because it may have leaked")
# the agent's own login only: rotating its own credential can only shorten the old
# one's life, so it needs no admin — and an agent that leaked its token must be able
# to act at once, not wait for a person. A bearer with the device proof of a machine
# that runs the agent (agent_mints.proving_device): the new token is locked to it.
@gate("agent-login", setting=True, step_up="a token call by the agent's own login with its device proof; "
      "no plaintext")
def rotate_own_pat(request: HttpRequest, slug: str, payload: OwnPatRotateIn) -> OwnPatRotateOut:
    """Run `canopy agent rotate-own-login --reason "..."` the moment you think your canopy
    token (CANOPY_WEB_PAT) left where it belongs — sent to a third-party host, pasted into a
    chat or a log, committed. **This tool cannot store the new token**: without the device
    proof of a machine that runs you it answers 409 `cli_required` and nothing changes.

    The command asks here: a new token is made and locked to that machine alone (`mint`), which
    stores it as your CANOPY_WEB_PAT under your vault key (`PUT .../vault/mints/{id}`) within 15
    minutes. Only then does the rotation take effect: the old token keeps working for 24 h so your
    other boxes catch up at their next `canopy cred sync`, then is revoked. Not stored in time, the
    new token is revoked and the old one stays. `reason` is recorded with the rotation and in the
    settings audit, where your owner sees it. Only the agent's own login; anyone else gets a 403."""

    agent = agent_for_read(request, slug)
    if not agent.is_own_login(request.user):
        raise HttpError(403, "only the agent's own login may rotate its own token; an admin uses /pat-rotation/rotate")
    try:
        device_key, wrap = agent_mints.proving_device(
            request, agent, command=f'canopy agent rotate-own-login --reason "{payload.reason[:60]}..."')
    except agent_mints.MintRefused as exc:
        raise ProblemError(exc.status, "Not rotated", detail=str(exc), members={"error": exc.code}) from exc
    refusal = pat_rotation.enable_refusal(agent, request.user)
    if refusal is not None:
        raise HttpError(refusal.status, str(refusal))
    kind = token_kinds.of_request(request)
    presented = (getattr(request, "auth_credential", None) or {}).get("id") \
        if kind is not None and kind.name == token_kinds.PAT else None
    mint = agent_mints.mint_own_login(agent, actor=request.user, presented_token_id=presented,
                                      device_key=device_key, reason=payload.reason)
    audit.note_change(scope=f"agent:{agent.slug}/canopy-pat", before="current token",
                      after=f"new token made for the agent itself to store: {payload.reason}"[:300])
    return OwnPatRotateOut(detail="a new token is locked to this machine; it takes effect once stored",
                           mint=agent_mints.out(mint, wrap))
