"""A question whose passkey wait ran out is kept, and asked again when the person approves.

A turn that needs the page's permission waits for the person's passkey for a while
(`host_gateway.GRANT_WAIT_SECONDS`), then answers that approval was not given. Their
question used to be lost there. `keep` marks the turn as that happens; `ask_again` runs
when the person confirms, and sends the same words into the same conversation as them.

The approval is exactly as strict. Nothing here confirms, widens or prolongs a grant, and
a question is asked again only when all of this holds:

* the person who confirmed is the one who asked (`Turn.initiator_user`);
* the conversation's own page grant is now confirmed (`host_grants.lookup`, what the gateway
  itself asks: another page's, a stopped or an expired one is not it);
* they may still write in the conversation, and the wait ran out in the last `KEPT_FOR`;
* they have not sent the same words there since.

Each is asked again at most once. A sensitive conversation keeps no words, so nothing is
kept there and the person is told to ask again.
"""
from __future__ import annotations

import datetime as dt
import logging

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

KEPT_FOR = dt.timedelta(hours=1)
#: The most questions one approval asks again.
MOST = 5
#: `Turn.origin_ref` key: when the wait ran out (a unix time), removed when it is asked again.
KEPT_KEY = "kept_for_approval"


def keep(turn_id: str) -> bool:
    """Keep the question of a turn whose wait ran out. False when there is none to keep."""
    from apps.harness import initiator as who  # noqa: PLC0415 — harness imports the gateway, which calls this
    from apps.harness import sensitivity  # noqa: PLC0415 — as above
    from apps.harness.models import Turn  # noqa: PLC0415 — as above

    with transaction.atomic():
        turn = Turn.objects.select_for_update().filter(pk=turn_id).first()
        if (turn is None or not turn.chat_session_id or not turn.initiator_user_id
                or turn.initiator_kind != who.USER or not (turn.prompt or "").strip()
                or sensitivity.is_sensitive(turn)):
            return False
        ref = turn.origin_ref or {}
        if KEPT_KEY not in ref:
            turn.origin_ref = {**ref, KEPT_KEY: timezone.now().timestamp()}
            turn.save(update_fields=["origin_ref"])
    return True


def ask_again_soon(grant) -> None:
    """`ask_again` once the confirmation is stored. It never fails the confirmation."""
    def run():
        try:
            ask_again(grant)
        except Exception:  # noqa: BLE001 — the approval stands whatever becomes of an old question
            logger.exception("could not ask a kept question again")

    transaction.on_commit(run)


def ask_again(grant) -> int:
    """Send the questions kept for `grant`'s person, oldest first. Returns how many."""
    from apps.harness.models import Turn  # noqa: PLC0415 — as above

    if grant.user_id is None:
        return 0
    since = timezone.now() - KEPT_FOR
    ids = list(Turn.objects.filter(
        initiator_user_id=grant.user_id, chat_session__isnull=False,
        **{f"origin_ref__{KEPT_KEY}__gte": since.timestamp()})
        .order_by("created_at").values_list("pk", flat=True)[:MOST])
    return sum(_ask_one(pk, grant) for pk in ids)


def _ask_one(turn_id, grant) -> int:
    from apps.canopy_sessions import access, send_paths  # noqa: PLC0415 — sessions import the harness
    from apps.harness import repeat  # noqa: PLC0415 — as above
    from apps.harness.models import Turn  # noqa: PLC0415 — as above

    from . import host_grants  # noqa: PLC0415 — as above

    with transaction.atomic():
        turn = Turn.objects.select_for_update(of=("self",)).select_related(
            "chat_session", "chat_session__agent", "initiator_user").get(pk=turn_id)
        ref = dict(turn.origin_ref or {})
        if ref.pop(KEPT_KEY, None) is None:
            return 0   # another confirmation has just asked it
        session, person = turn.chat_session, turn.initiator_user
        if person.pk != grant.user_id:
            return 0
        now = host_grants.lookup(grant.app, agent=turn.acting_agent, user=person, session=session)
        if now.grant is None or not access.can_write(person, session):
            return 0
        turn.origin_ref = ref
        turn.save(update_fields=["origin_ref"])
        if Turn.objects.filter(chat_session=session, initiator_user=person, prompt=turn.prompt,
                               created_at__gt=turn.created_at).exists():
            return 0   # they asked it themselves
    # An agent's report that waited here is asked again as that agent's words, and as reviewed as it was.
    initiator, held = repeat.again(turn)
    if ref.get("attachments"):
        held["attachments"] = ref["attachments"]
    send_paths.send_from(
        "approved", session=session, text=turn.prompt, user=person, client_id=f"approved-{turn.pk}",
        # The first send put its site's floor on the conversation, which nothing lifts.
        runner_requirements=(), chat_surface=False, origin=turn.origin,
        initiator=initiator, origin_ref=held or None)
    return 1
