"""Direct use of an agent — a person's private runner and the direct turns opened on it.

`/api/private-runners/` is the person's own (like their tokens): register a machine
once with your own canopy token (`canopy private-runner register`), list yours.
`/api/harness/local-turns/` is what the canopy plugin's SessionStart hook calls when
a session there starts using an agent: it opens (or re-opens) that session's turn
and hands back the caller envelope a runner would have received at claim.
Finishing it and uploading its transcript use the ordinary turn routes
(`/api/harness/turns/{id}/finish`, `/transcript`), which accept a direct turn's own
initiator. Rules: `apps/harness/local_turns.py`.
"""
from __future__ import annotations

import uuid

from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Status
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.workspaces import links as wslinks
from apps.workspaces import services as wsvc

from . import local_turns, sole_holdings
from .models import PrivateRunner, Runner, Turn
from .schemas import (
    LocalTurnIn,
    LocalTurnOut,
    LocalTurnRenewOut,
    PrivateRunnerIn,
    PrivateRunnerOut,
    PrivateRunnerUseOut,
)

private_runners_router = Router(auth=session_auth, tags=["harness"])
local_turns_router = Router(auth=session_auth, tags=["harness"])


@private_runners_router.post("/", response={200: PrivateRunnerOut, 201: PrivateRunnerOut, **refusals(422)},
                          summary="Register this machine as one of your private runners")
@gate("self", setting=True)  # your own machines (direct use)
def register_private_runner(request: HttpRequest, payload: PrivateRunnerIn):
    """Idempotent per (you, name): registering the same machine again returns it
    (and brings back a retired one). A private runner is yours, not an agent's or a
    workspace's — one serves every agent you use directly. It never claims turns.

    `runner_id` is the runner that holds this machine's device keys: the runner app
    you link (`runner`), else a `computer` runner made for it — enrol a key on it
    (`POST /api/runner-device-keys/`) to read a zero-knowledge agent's vault here.
    A `runner` that is not a live runner of yours is a 422."""
    runner = None
    if payload.runner is not None:
        runner = Runner.objects.filter(pk=payload.runner, owner=request.user).exclude(
            status=Runner.RETIRED).exclude(kind=Runner.COMPUTER).first()
        if runner is None:
            raise HttpError(422, "no live runner of yours with that id")
    try:
        ws, created = local_turns.register_private_runner(request.user, name=payload.name, host=payload.host,
                                                    runner=runner)
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    return Status(201 if created else 200, ws)


@private_runners_router.get("/", response=list[PrivateRunnerOut], summary="Your private runners")
@gate("self")
def list_private_runners(request: HttpRequest):
    return list(PrivateRunner.objects.filter(owner=request.user, retired_at__isnull=True))


@private_runners_router.get("/used", response=list[PrivateRunnerUseOut],
                         summary="Private runners people use this workspace's agents from")
@gate("member")  # those direct turns on the workspace's agents ran on
def list_workspace_private_runners(request: HttpRequest, workspace: str):
    """Every private runner a direct turn on one of `workspace`'s agents ran on: whose
    it is, which agents, how many direct turns, and when it was last seen. Shown
    beside the runners ("<machine> — private runner, <owner>"); a private runner never
    claims work, so it has no status. Members of the workspace (else 404)."""
    from django.db.models import Count, Max

    if not wsvc.is_member(request.user, workspace):
        raise HttpError(404, "workspace not found")
    rows = (Turn.objects.filter(origin=Turn.ORIGIN_LOCAL, agent__workspace_id=workspace)
            .exclude(private_runner=None)
            .values("private_runner_id", "private_runner__name", "private_runner__owner__email",
                    "private_runner__owner__first_name", "private_runner__owner__last_name",
                    "private_runner__last_seen_at", "private_runner__retired_at")
            .annotate(turns=Count("id"), last_turn=Max("created_at")))
    agents: dict = {}
    for wid, slug in (Turn.objects.filter(origin=Turn.ORIGIN_LOCAL, agent__workspace_id=workspace)
                      .exclude(private_runner=None).values_list("private_runner_id", "agent__slug").distinct()):
        agents.setdefault(wid, set()).add(slug)
    out = []
    for r in rows:
        name = " ".join(p for p in (r["private_runner__owner__first_name"],
                                    r["private_runner__owner__last_name"]) if p)
        out.append({
            "id": r["private_runner_id"], "name": r["private_runner__name"],
            "owner_email": r["private_runner__owner__email"],
            "owner_name": name or r["private_runner__owner__email"],
            "agents": sorted(agents.get(r["private_runner_id"], ())), "local_turns": r["turns"],
            "last_seen_at": r["private_runner__last_seen_at"] or r["last_turn"],
            "retired": r["private_runner__retired_at"] is not None,
        })
    return sorted(out, key=lambda w: w["last_seen_at"], reverse=True)


@private_runners_router.post("/{private_runner_id}/retire", response=PrivateRunnerOut,
                          summary="Retire one of your private runners")
@gate("self", setting=True)  # your own machines (direct use)
def retire_private_runner(request: HttpRequest, private_runner_id: uuid.UUID, accept_loss: bool = False):
    """Its direct sessions stop opening, a runner app linked to it goes back to
    being shared, and the runner that held its keys when it has no runner app
    retires with it. 409 `sole_holder`, changing nothing, while that runner alone can
    open a vault value or a lent token; `accept_loss=true` retires it anyway."""
    # Unlinked and shared rather than left private: a private runner with no live
    # registration still takes no fleet work, and its token opens nothing.
    from apps.events import audit

    ws = local_turns.private_runner_of(request.user, private_runner_id)
    if ws is None:
        raise HttpError(404, "private runner not found")
    going = ws.runner if ws.runner is not None and ws.runner.kind == Runner.COMPUTER else None
    lost = sole_holdings.refuse_loss(request.user, going.name, [going], accept_loss=accept_loss) if going else []
    with transaction.atomic():
        ws.retired_at = timezone.now()
        box, ws.runner = ws.runner, None
        ws.save(update_fields=["retired_at", "runner"])
        if box is not None and box.kind == Runner.COMPUTER:
            # The computer's own key holder goes with it: its keys and tokens stop.
            local_turns.retire_computer_runner(box)
        elif box is not None and box.private:
            box.private = False
            box.save(update_fields=["private"])
            audit.note_change(scope=f"runner-private:{box.name}", before={"private": True},
                              after={"private": False}, workspace=box.workspace)
    if lost:
        sole_holdings.record(lost, going.name, by=request.user.email)
    return ws


def _local_turn_or_404(request: HttpRequest, turn_id: uuid.UUID) -> Turn:
    turn = (Turn.objects.filter(pk=turn_id, origin=Turn.ORIGIN_LOCAL)
            .select_related("agent", "private_runner").first())
    if turn is None or not local_turns.may_report(turn, request):
        raise HttpError(404, "turn not found")
    return turn


@local_turns_router.post("/", response={200: LocalTurnOut, 201: LocalTurnOut},
                         summary="Open the direct turn for a Claude Code session on your private runner")
# member of the agent's workspace (else 404), AND turn_context.resolve_turn_context must give the
# WHOLE agent (owner/admin, or an editor line on its access list) — else 403
@gate(
    "member",
    kind="turn",
    viewer_write=(
        "records the caller's OWN session on their own private runner; turn_context.resolve_turn_context must give them the whole agent "
        "(403 otherwise), so a viewer is refused in the route"
    ),
)
def open_local_turn(request: HttpRequest, payload: LocalTurnIn):
    """A session on your private runner is using `agent`: record it as a turn.

    Allowed when `turn_context.resolve_turn_context` gives you the WHOLE agent (its owner or an admin,
    or an editor line on its access list); anyone else gets 403 with what to ask for — they use the agent through canopy, in
    read mode. The turn runs `manual` unless you are an agent admin
    and ask for `auto`. Idempotent per Claude session: a resumed session re-opens
    its live turn. The response carries the caller envelope."""
    from apps.agents.services import get_agent

    from .caller_context import build

    agent = get_agent(payload.agent)
    # A non-member gets the same 404 as a missing agent (no existence leak).
    if agent is None or not wsvc.is_member(request.user, agent.workspace_id):
        raise HttpError(404, f"agent '{payload.agent}' not found")
    ws = local_turns.private_runner_of(request.user, payload.private_runner)
    if ws is None:
        raise HttpError(404, "private runner not found — register it with `canopy private-runner register`")
    rtok = getattr(request, "runner_token", None)
    if rtok is not None and (not rtok.runner.private or ws.runner_id != rtok.runner_id):
        # A box's key opens only ITS OWN owner's sessions, and only while it is private.
        raise HttpError(403, "a runner signs in a direct session only as its own private runner")
    try:
        turn, created = local_turns.open_turn(
            request, agent, private_runner=ws, claude_session_id=payload.claude_session_id,
            cwd=payload.cwd, requested_mode=payload.turn_mode, acts_as=payload.acts_as)
    except local_turns.LocalRefusedError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    return Status(201 if created else 200, {
        "turn_id": turn.pk, "created": created, "agent": agent.slug,
        "workspace": agent.workspace_id, "turn_mode": turn.turn_mode,
        "turn_mode_basis": turn.turn_mode_basis, "lease_expires_at": turn.lease_expires_at,
        "url": wslinks.scoped_url(agent.workspace, f"/agents/{agent.slug}/turns?turn={turn.pk}"),
        "envelope": build(turn, reader_user=request.user),
    })


@local_turns_router.post("/{turn_id}/renew", response=LocalTurnRenewOut,
                         summary="Keep your direct turn's lease alive")
@gate("self", kind="turn")  # the direct turn's own initiator
def renew_local_turn(request: HttpRequest, turn_id: uuid.UUID):
    turn = local_turns.renew(_local_turn_or_404(request, turn_id))
    return {"turn_id": turn.pk, "status": turn.status, "lease_expires_at": turn.lease_expires_at}
