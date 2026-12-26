"""An agent login for one MACHINE: the agent's stored login plus the machine's signature.

The stored login (the vault's `CANOPY_WEB_PAT`) is a bearer token: a copy works anywhere.
A script, cron job or MCP connection outside a turn trades it here for a short-lived one,
by proving an approved device key of a machine that may hold the agent's secrets (the same
question `/credentials/resolve` asks). Neither half is enough alone. With
`CANOPY_STORED_LOGIN_NEEDS_MACHINE` on for an agent, this trade is all its stored login
opens (`apps/tokens/stored_login.py`). The route is `apps/agents/api_machine_login.py`.

A login ends within a minute of its machine losing that standing (`revoke_stale`), and at
once when its key is revoked or its runner retired.

The login answers to nobody's turn: like the stored one, it acts as the agent and for no
person (`turn_asker` finds no turn behind it).
"""
from __future__ import annotations

import datetime as dt
import logging

from django.db import transaction
from django.utils import timezone

from apps.tokens.models import PersonalToken

from . import device_keys
from .models import MachineAgentToken, RunnerDeviceKey

logger = logging.getLogger(__name__)

#: How long one lasts. As long as a turn's login: an MCP connection keeps the headers it
#: opened with.
TTL = dt.timedelta(hours=12)
#: The `AgentCredentialRead.name` an issue is logged under.
READ_NAME = "machine-agent-token"


def issue(agent, key: RunnerDeviceKey) -> tuple[str, PersonalToken]:
    """`(raw, token)`: a login as `agent` for the machine `key` belongs to. The caller has
    verified the key's proof and that its machine serves `agent`."""
    with transaction.atomic():
        raw, token = PersonalToken.create_for_user(
            user=agent.user, ttl=TTL, label=f"{key.runner.name} (signed by its device key)"[:200])
        MachineAgentToken.objects.create(agent=agent, runner=key.runner, device_key=key, token=token)
        RunnerDeviceKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now())
    _audit(agent, key)
    return raw, token


def _audit(agent, key: RunnerDeviceKey) -> None:
    """A row in the agent's read history. A hiccup must not deny the login (as for a turn's)."""
    try:
        from apps.agents.services import record_credential_reads  # noqa: PLC0415 — agents imports harness

        with transaction.atomic():
            record_credential_reads(agent, [READ_NAME], user=agent.user, runner=key.runner, via="machine")
    except Exception:  # noqa: BLE001
        logger.exception("machine login: could not log the read for %s", agent.slug)


def _revoke(qs) -> int:
    ids = list(qs.filter(token__revoked_at__isnull=True).values_list("token_id", flat=True))
    return PersonalToken.objects.filter(pk__in=ids).update(revoked_at=timezone.now()) if ids else 0


def revoke_stale() -> int:
    """End every live login whose machine would not be given one now: its device key is not an
    approved one, or its runner no longer serves the agent (`device_keys.runner_serves_agent`,
    what the issue asked). On the off-request clock, so no request pays for the question."""
    live = list(MachineAgentToken.objects.filter(token__revoked_at__isnull=True, token__expires_at__gt=timezone.now())
                .select_related("agent", "device_key", "runner__owner"))
    if not live:
        return 0
    facts = device_keys.serving_facts(list({row.agent_id: row.agent for row in live}.values()))
    served = {r.pk: r for r in facts.runners}
    ended = [row.pk for row in live
             if row.device_key.status != RunnerDeviceKey.ACTIVE or row.runner_id not in served
             or not device_keys.runner_serves_agent(served[row.runner_id], row.agent, facts)]
    return _revoke(MachineAgentToken.objects.filter(pk__in=ended)) if ended else 0


def revoke_for_key(key: RunnerDeviceKey) -> int:
    """End every login this device key signed for: the machine is no longer trusted."""
    return _revoke(MachineAgentToken.objects.filter(device_key=key))


def revoke_for_runners(runner_ids=None) -> int:
    """End the logins of these runners, or (None) of every retired one."""
    from .models import Runner  # noqa: PLC0415 — only a retirement asks

    qs = MachineAgentToken.objects
    return _revoke(qs.filter(runner__status=Runner.RETIRED) if runner_ids is None
                   else qs.filter(runner_id__in=list(runner_ids)))
