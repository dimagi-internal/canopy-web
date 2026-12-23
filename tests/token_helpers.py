"""Bearer credentials for tests: mint a personal token and call the API with it.

One home for the `_pat` / `_bearer` helpers test modules share. Pick the
shape the call site needs:

    pat_token(user)            -> the raw token string
    bearer_headers(token)      -> {"HTTP_AUTHORIZATION": "Bearer <token>"}, for `client.get(url, **headers)`
    bearer_client(token)       -> a Client that sends that header on every request
    pat_headers(user)          -> mint, then `bearer_headers`
    pat_client(user, **extra)  -> mint, then `bearer_client` (extra kwargs become request defaults)
    agent_client(agent)        -> `agent`'s own login as canopy issues it to a running chat turn, in one
                                  conversation per agent (or `session`), unlike its stored login (`pat_client`)
    delegated_headers(app, user, bound=None) -> a host-minted embed token as headers
"""
from __future__ import annotations

from django.test import Client

from apps.tokens.models import DelegatedToken, PersonalToken


def pat_token(user, label: str = "test") -> str:
    """A fresh personal access token for `user`; returns the raw secret."""
    raw, _row = PersonalToken.create_for_user(user=user, label=label)
    return raw


def bearer_headers(token: str) -> dict:
    return {"HTTP_AUTHORIZATION": f"Bearer {token}"}


def bearer_client(token: str, **extra) -> Client:
    return Client(**bearer_headers(token), **extra)


def pat_headers(user, label: str = "test") -> dict:
    return bearer_headers(pat_token(user, label))


def pat_client(user, label: str = "test", **extra) -> Client:
    return bearer_client(pat_token(user, label), **extra)


def agent_client(agent, session=None) -> Client:
    """A Client signed in as `agent` inside a running turn of a conversation: `session`, else the agent's one test
    conversation, so every call by the same agent is the same conversation's."""
    import uuid  # noqa: PLC0415 — only a turn's login needs any of these

    from apps.canopy_sessions.models import Session  # noqa: PLC0415 — as above
    from apps.harness.models import Runner, Turn, TurnAgentToken  # noqa: PLC0415 — as above

    if session is None:
        session, _ = Session.objects.get_or_create(agent=agent, workspace=agent.workspace, title="agent_client")
    box, _ = Runner.objects.get_or_create(name=f"agent-client-{agent.slug}", kind=Runner.CLOUD, owner=agent.owner,
                                          workspace=agent.workspace)
    turn = Turn.objects.filter(chat_session=session, status=Turn.RUNNING).first() or Turn.objects.create(
        chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="x", idempotency_key=uuid.uuid4().hex,
        status=Turn.RUNNING, claimed_by=box, initiator_kind="user", initiator_via="chat",
        initiator_assurance="session", initiator_user=agent.owner)
    raw, token = PersonalToken.create_for_user(user=agent.user, label="turn")
    TurnAgentToken.objects.create(turn=turn, token=token, runner=box)
    return bearer_client(raw)


def delegated_headers(app, user, bound=None, ttl_seconds: int = 3600) -> dict:
    """Headers carrying an embed token the host `app` minted for `user` (optionally bound to an agent)."""
    kwargs = {"bound_agent": bound} if bound is not None else {}
    raw, _row = DelegatedToken.issue(app=app, user=user, ttl_seconds=ttl_seconds, **kwargs)
    return bearer_headers(raw)
