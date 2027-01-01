"""`who_is_asking` — the caller envelope, re-readable mid-turn.

The runner writes the envelope beside the turn when it claims it (see
`apps/harness/caller_context.py`). This is the same document on demand, for an
agent that wants to check again rather than trust a file it read an hour ago —
a contact's notes may have been corrected, or the person blocked, since.

Gated exactly like `GET /api/harness/turns/{id}/caller-context`: the caller
must be a member of the turn's tenant who may read the turn's content
(`turn_access.can_read_caller_context`: the content gate, or an agent's own login on the turn it is running; never for a sensitive turn), and a turn
they cannot see is "not found", never "forbidden", so a guessed id confirms
nothing.
"""
from __future__ import annotations

import uuid

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model

from apps.mcp.audit import current_user_id, write_audit
from apps.mcp.server import mcp

User = get_user_model()


class TurnNotFound(LookupError):
    pass


def _tenant_of(turn) -> str | None:
    if turn.agent_id:
        return turn.agent.workspace_id
    if turn.chat_session_id:
        return turn.chat_session.workspace_id
    return turn.workspace_id


def _asker(turn) -> tuple:
    """Who asked: an account or a contact, and whom an agent's login asked or reads for."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    carried = [ref.get(key) for key in ("on_behalf_of", "reads_for")]
    return (turn.initiator_user_id, turn.initiator_contact_id,
            *(str(c.get("user_id") or "") if isinstance(c, dict) else str(c or "") for c in carried))


def _may_tell(turn, claims: dict) -> bool:
    """Whether a session is told who asked for `turn`, a turn of its token's conversation. A confined one hears of the
    turn its token was made for, of others the same person asked for, and, since a session is reused, of the one being
    worked or the newest handed over, on its own machine and in its own profile: never of somebody else's in the same
    thread. A full-profile one reads the conversation."""
    from apps.harness.models import CallerToken, Turn  # noqa: PLC0415 — as its neighbours: tools load before apps

    if claims.get("all_tools"):
        return True
    token = CallerToken.objects.select_related("turn").filter(pk=claims.get("token_id")).first()
    if token is None:
        return False
    own, asker = token.turn, _asker(token.turn)
    if turn.pk == own.pk or (any(asker) and asker == _asker(turn)):
        return True
    at_work = turn.status in Turn.NON_TERMINAL or str(turn.pk) == str(claims.get("turn_id") or "")
    return bool(turn.status != Turn.QUEUED and at_work and turn.claimed_by_id
                and (turn.claimed_by_id, turn.capability) == (own.claimed_by_id, own.capability))


def _envelope_for_caller_token(turn_id: str, claims: dict) -> dict:
    """The middleware has already pinned `turn_id` to the token's conversation."""
    from apps.harness import drills
    from apps.harness.caller_context import build
    from apps.harness.models import Turn

    turn = (Turn.objects.select_related("agent", "chat_session", "initiator_user",
                                        "initiator_contact").filter(pk=turn_id).first())
    if turn is None or not _may_tell(turn, claims):
        raise TurnNotFound("turn not found")
    # The turn's own box, re-reading what its claim handed it.
    # Somebody else's turn in the same session: what it says of the agent's other work is for who asked for it.
    # The token works as whoever asked for the turn it serves now, not the one it was made on.
    serves = (turn if str(turn.pk) == str(claims.get("turn_id") or "")
              else Turn.objects.filter(pk=claims.get("turn_id") or None).first())
    env = build(turn, other_work=serves is not None and _asker(serves) == _asker(turn))
    if drills.is_sample(turn):
        # Served HERE and nowhere else: a right answer means the agent came through this door.
        env["readiness_check"] = drills.sample(turn)
    return env


def _envelope_sync(user_id, turn_id: str, credential: dict | None = None) -> dict:
    from apps.harness import turn_access  # noqa: PLC0415 — as its neighbours: tools load before apps
    from apps.harness.caller_context import build
    from apps.harness.models import Turn
    from apps.workspaces import services as wsvc

    try:
        pk = uuid.UUID(str(turn_id))
    except ValueError:
        raise TurnNotFound("turn not found") from None
    turn = (Turn.objects.select_related("agent", "chat_session", "initiator_user",
                                        "initiator_contact")
            .filter(pk=pk).first())
    user = User.objects.filter(pk=user_id).first() if user_id is not None else None
    if user is not None and credential:
        # The agent's per-turn login, as the REST route notes it (`turn_asker.remember`).
        from apps.harness import turn_asker  # noqa: PLC0415 — as its neighbours: tools load before apps

        turn_asker.remember(user, credential)
    # Fail CLOSED on a tenant-less turn: no tenant must never read as "ungated".
    slug = _tenant_of(turn) if turn is not None else None
    if turn is None or user is None or not slug or not wsvc.is_member(user, slug):
        raise TurnNotFound("turn not found")
    # ...and the REST twin's content gate (`turn_content_or_404`): a turn's envelope
    # is its content, and a sensitive turn's is no one's to read through a tool.
    if not turn_access.can_read_caller_context(user, turn):
        raise TurnNotFound("turn not found")
    return build(turn, reader_user=user)


def _credential() -> dict | None:
    from apps.mcp.api_tools import _principal  # noqa: PLC0415 — as its neighbours: tools load before apps

    try:
        return _principal()["credential"]
    except Exception:  # noqa: BLE001 — no credential just means no own-turn read
        return None


@mcp.tool(annotations={"readOnlyHint": True})
async def who_is_asking(turn_id: str) -> dict:
    """Who asked for this turn, how sure canopy is, and what it knows about them.

    Read this before acting on a request. `verified` is about THIS message: an
    address that once passed DMARC is not proof that today's message is not a
    forgery. `relationship` is what the asker is to the agent — owner, admin,
    member, caller (anyone outside, e.g. an email contact) or system. `contact`
    holds the workspace's notes and attributes for an outside person.
    """
    from apps.mcp.turn_scope import _turn_claims

    user_id = current_user_id()
    try:
        if (claims := _turn_claims()) is not None:
            env = await sync_to_async(_envelope_for_caller_token, thread_sensitive=True)(turn_id, claims)
        else:
            env = await sync_to_async(_envelope_sync, thread_sensitive=True)(user_id, turn_id, _credential())
    except Exception as exc:  # noqa: BLE001
        await write_audit(user_id=user_id, tool="who_is_asking",
                          args_summary=f"turn={turn_id}", ok=False, error=str(exc))
        raise
    await write_audit(user_id=user_id, tool="who_is_asking",
                      args_summary=f"turn={turn_id} -> {env['who'].get('kind')}", ok=True)
    return env
