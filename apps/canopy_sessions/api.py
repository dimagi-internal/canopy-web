"""Django Ninja router for /api/canopy-sessions — live chat sessions.

The one router and the request helpers every session route shares. The routes
live beside it by area, each registering on this router; they are imported at the
bottom, after the helpers they use.
"""
from __future__ import annotations

import dataclasses

import datetime as dt
import uuid

from typing import Literal

from django.db.models import Q
from django.http import Http404, HttpRequest
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from apps.agents import refusals
from apps.api.auth import session_auth
from apps.embedding import delegation
from apps.harness import sensitivity
from apps.harness.session_ownership import HANDOFF
from apps.workspaces import services as wsvc

from . import (
    access,
    services,
    staleness,
    transcript_read,
    transfer_requests,
)
from . import activity as session_activity
from .models import Session

#: Reserved, server-owned metadata key: the embedding app a session was created
#: through. Named once so the writer (create) and the reader (list filter)
#: cannot drift onto different spellings.
EMBED_APP_KEY = services.EMBED_APP_KEY

router = Router(auth=session_auth, tags=["chat"])

#: User-level views (`/api/me/…`), mounted at `/me`.
me_router = Router(auth=session_auth, tags=["chat"])


def _visible_slugs(request: HttpRequest, *, listing: bool = False, bulk_write: bool = False) -> set[str]:
    """The tenants a session read may reach. A by-id read (the default) takes
    every membership, or the pin; a LIST or search (`listing=True`) takes the
    read rule — a caller whose workspaces sit in more than one tenant tree must
    pin one, or gets a 422 rather than two organisations' sessions; a pinned list
    covers the caller's workspaces below the pin. A bulk reset (`bulk_write=True`)
    takes the WRITE scope: pinned, exactly that workspace, never the ones below."""
    if bulk_write:
        return wsvc.request_write_slugs(request)
    if listing:
        return wsvc.request_workspace_slugs(request)
    return wsvc.request_member_slugs(request)


def _site_scoped(request: HttpRequest, qs):
    """`site ∩ user`: when a host site is acting, only its own agents'
    sessions exist (apps/embedding/delegation.py). No-op for the person themself."""
    offered = delegation.offered_for(request)
    return qs if offered is None else qs.filter(agent_id__in=offered)


def readable_sessions(request: HttpRequest, *, brain: bool = False):
    """The sessions a by-id request may name: `access.readable_sessions` over the
    caller's tenants, narrowed to the acting site's agents. Every route that
    takes a session by id reads this — the Slack routes too (apps/slack/session_api.py).
    `brain=True` adds the brain's project leg, only for a route that serves the words
    scrubbed (`transcript_read.brain_redacted`) or none (`access.visible_session_q`)."""
    return _site_scoped(request, access.readable_sessions(request.user, workspace_slugs=_visible_slugs(request),
                                                          brain=brain))


def _session_or_404(request: HttpRequest, session_id: uuid.UUID, *, write: bool = False,
                    brain: bool = False) -> Session:
    # One authority (`access`): the tenant, then who within it — the same rule
    # the list, the chat socket and attachments apply. `write=True` also needs
    # an owner/editor role; a viewer gets 403, since they can already see it.
    session = (
        readable_sessions(request, brain=brain and not write)
        .select_related("agent", "created_by", "runner_binding", "runner_binding__runner",
                        "runner_binding__runner__owner", "runner_binding__runner__fleet",
                        "runner_binding__runner__fleet_tree")
        .annotate(_last_msg_at=transcript_read.last_message_at())
        .filter(pk=session_id)
        .first()
    )
    if session is None:
        # One answer for "no such session" and "not yours to see" (a private session's
        # existence must not leak), but it names both so a caller does not guess: an
        # admin reading a person's own private session is told how to ask for it.
        # Http404, not HttpError: callers catch it to fall back to a session_key lookup.
        raise Http404("session not found, or it is private to someone else "
                      "(an admin does not see a person's private session; "
                      "`act-as-you`, with that person present, can)")
    if write and access.is_content_deleted(session):
        raise HttpError(409, access.CONTENT_DELETED_REFUSAL)
    if write and not access.can_write(request.user, session):
        raise HttpError(403, refusals.cannot_write_message(session, request.user))
    return session


def _aware(value: dt.datetime | None) -> dt.datetime | None:
    """A query-string datetime, read as UTC when it names no zone."""
    if value is None or timezone.is_aware(value):
        return value
    return timezone.make_aware(value, dt.timezone.utc)


#: `?state=` on the session lists.
SessionState = Literal["active", "archived", "all"]


@dataclasses.dataclass(frozen=True)
class LineageFilter:
    """The list's lineage and ownership filters (`GET /api/canopy-sessions/`)."""

    parent_session: uuid.UUID | None = None
    parent_turn: uuid.UUID | None = None
    ownership: str = ""
    handoff_to: str = ""
    reap_state: str = ""
    orphaned: bool | None = None
    handoff_stale: bool | None = None

    @property
    def windows_decision(self) -> bool:
        """`since`/`until` read when the reaper or settle decided (`reaped_at`), not the
        last activity, while the list filters on a decision."""
        return bool(self.reap_state) and self.reap_state != "none"

    def apply(self, rows, user):
        from . import reaper  # noqa: PLC0415 — cycle: reaper -> control -> api's helpers

        if self.parent_session is not None:
            rows = rows.filter(parent_session_id=self.parent_session)
        if self.parent_turn is not None:
            rows = rows.filter(parent_turn_id=self.parent_turn)
        if self.ownership:
            rows = rows.filter(ownership="" if self.ownership == "none" else self.ownership)
        if self.handoff_to:
            who = self.handoff_to.strip()
            rows = (rows.filter(handoff_to=user) if who == "me"
                    else rows.filter(handoff_to__email__iexact=who))
            rows = rows.filter(ownership=HANDOFF)
        if self.reap_state:
            rows = rows.filter(reap_state="" if self.reap_state == "none" else self.reap_state)
        if self.orphaned is not None:
            lost = reaper.orphans(Session.objects.all()).values("pk")
            rows = rows.filter(pk__in=lost) if self.orphaned else rows.exclude(pk__in=lost)
        if self.handoff_stale is not None:
            stale = reaper.stale_handoffs(Session.objects.all()).values("pk")
            rows = rows.filter(pk__in=stale) if self.handoff_stale else rows.exclude(pk__in=stale)
        return rows


def _filtered_sessions(
    request: HttpRequest, *, state: str, source: str = "", opp_slug: str = "",
    opp_run_id: str = "", origin_key: str = "", embed_app: str = "",
    resource: str = "", page_path: str = "", session_key: str = "",
    q: str = "", repo: str = "", branch: str = "", pr: str = "",
    since: dt.datetime | None = None,
    until: dt.datetime | None = None, runner: str = "", of_user: int | None = None,
    slack_channel: str = "", lineage: LineageFilter | None = None, agent: str = "",
    ranked: bool = False,
):
    """Every session the caller may see, narrowed by the list filters, with
    `_last_msg_at`, `_activity` (= `last_activity_at`, computed in SQL) and
    `_opening` annotated. Unordered — each route orders it its own way. The
    list and the search route share it so a filter (and, above all, the
    delegated-app scoping) cannot exist on one and not the other.

    `ranked`: for a list that reads every row, ranks it in Python and shows a page
    (`api_read._ranked`). It leaves the three annotations out — each is a subquery per row
    of every organisation read — since `_ranked` reads the last message only for the rows
    whose runner reports no activity, and `transcript_read.prime_page` the opening only for
    the page. A `since` / `until` window still brings `_activity`."""
    if state not in ("active", "archived", "all"):
        raise HttpError(422, "state must be one of: active, archived, all")

    slugs = _visible_slugs(request, listing=True)
    rows = (
        # The same authority every other session surface reads — see
        # apps/canopy_sessions/access.py — narrowed to the acting site's agents.
        # The brain's project leg too: a row of one read only through it carries no words
        # (`session_row._brain_scrubbed`).
        _site_scoped(request, access.readable_sessions(
            request.user, workspace_slugs=slugs, brain=True,
            among=Q(status=Session.ACTIVE) if state == "active" else None))
        # The rule's own tenant gate again, beside the semi-join instead of only inside it. It drops
        # no row; without it Postgres judges `state` for every open session canopy holds and only
        # then keeps this organisation's.
        .filter(access.tenant_q(request.user, slugs))
        .select_related("agent", "created_by", "runner_binding", "runner_binding__runner",
                        "owner_agent", "handoff_to", "runner_binding__runner__owner", "runner_binding__runner__fleet",
                        "runner_binding__runner__fleet_tree")
    )
    # Embedder filters: an embedder (e.g. ace-web) narrows the shared
    # session list to the sessions it cares about, keyed on the opaque
    # `metadata` bag a session carries (never interpreted elsewhere in this
    # app). Empty string = no filter, so the default call is unaffected.
    #
    # `origin_key` is the generic one: an embedder whose own product is
    # multi-tenant stamps ITS tenant into metadata.origin_key at create time and
    # filters on it here, so two of its tenants sharing one canopy workspace do
    # not see each other's sessions in the list. Deliberately opaque — canopy
    # never parses it. (Note the residual: this scopes the LIST; canopy's own
    # tenancy still lets any member of the canopy workspace open a session by id.
    # An embedder that needs hard isolation maps its tenants onto separate canopy
    # workspaces instead.)
    rows = services.host_filters(rows, source=source, origin_key=origin_key, opp_slug=opp_slug,
                                 opp_run_id=opp_run_id, resource=resource, page_path=page_path)
    # Which embedding app created the session — stamped server-side from the
    # delegated token at create (see create_session), so unlike `origin_key`
    # this one cannot have been chosen by whoever wrote the row.
    #
    # For a DELEGATED caller it is FORCED, not a filter: a caller-supplied
    # `embed_app` would let a token issued to connect-labs pass
    # `embed_app=canopy-web` and enumerate that user's conversations from
    # another host — same user, but across the host boundary, titles included.
    # A host sees its own conversations HERE and never asks for someone else's
    # THERE (tests/test_embed_session_provenance.py).
    #
    # A browser/PAT caller is unchanged: it is the human themself, not an app
    # acting for them, so an unfiltered list stays unfiltered and canopy's own
    # UI does not quietly narrow.
    acting_app = getattr(request, "delegated_app", None)
    if acting_app is not None:
        rows = rows.filter(**{f"metadata__{EMBED_APP_KEY}": acting_app.name})
    elif embed_app:
        rows = rows.filter(**{f"metadata__{EMBED_APP_KEY}": embed_app})

    # The name an Open Sessions card shows for a runner session (an emdash task
    # name, or a cloud session's Claude UUID) — so it can be looked up by what
    # a person reads off the card, not only by the session id they never see.
    if session_key:
        rows = rows.filter(runner_binding__session_key=session_key)
    # The box it is on, by id or name — what to move off a runner (`/transfer-all`).
    if runner:
        box = transfer_requests.resolve_runner(runner)
        rows = rows.filter(runner_binding__runner=box) if box is not None else rows.none()
    # One person's own sessions (`access.sessions_of_q`) — what a coach an agent's
    # person let review them lists (`/api/people/session-reviewers/granted-to-me/`).
    # Only narrows what the caller may already read.
    if of_user is not None:
        rows = rows.filter(access.sessions_of_q([of_user]))
    # One agent's sessions, by slug — what its Overview lists as recent work. Only
    # narrows what the caller may already read.
    if agent:
        rows = rows.filter(agent__slug=agent)
    # The sessions that live in one Slack channel (its id), as the session's metadata names it.
    # Only narrows what the caller may already read — a channel's reviewer lists its sessions so.
    if slack_channel:
        rows = rows.filter(metadata__slack_channel=slack_channel)
    # Lineage and ownership (apps/canopy_sessions/ownership.py): only narrows.
    if lineage is not None:
        rows = lineage.apply(rows, request.user)
    # Free text over what a person reads off a card: the title, or the runner's
    # session_key (an emdash task name, or a cloud session's Claude UUID).
    # Never over a session read only through the brain's project leg: its title is served
    # scrubbed, and matching the unscrubbed one would answer what the scrub hid.
    if q:
        rows = rows.filter(Q(title__icontains=q) | Q(runner_binding__session_key__icontains=q)).filter(
            pk__in=Session.objects.filter(access.visible_session_q(request.user)).values("pk"))
    # The repo a session ran in — or worked on. An agentless repo chat names it
    # in `project`, a runner session's binding carries the emdash project its
    # worktree lives under (`RunnerBinding.emdash_project`), and Session.activity
    # (folded at ingest, activity.py) holds every repo the session cd'd into,
    # edited, pushed to or opened a PR on — so an agent session that built
    # connect-labs matches `repo=connect-labs` too. `repo` takes a bare name or
    # owner/name; `branch` any branch the transcript saw; `pr` a number,
    # owner/name#N or a PR URL.
    if repo:
        name = repo.strip().lower().removesuffix(".git").split("/")[-1]
        rows = rows.filter(Q(project__iexact=name) | Q(runner_binding__emdash_project__iexact=name)
                           | session_activity.filter_q(repo=repo))
    if branch or pr:
        try:
            rows = rows.filter(session_activity.filter_q(branch=branch, pr=pr))
        except ValueError as exc:
            raise HttpError(422, str(exc)) from exc
    # `_activity` is transcript_read.last_activity_at's rule in SQL, so a window and a
    # cursor can be applied to it.
    # No DISTINCT: the read rule is a semi-join (`access.readable_sessions`) and every
    # filter above is on the session or a single-valued relation, so a row is never repeated.
    if not ranked:
        rows = transcript_read.with_activity(transcript_read.with_opening(rows))
    elif since is not None or until is not None:
        rows = transcript_read.with_activity(rows)
    # While filtering on a reaper/settle decision, the window is when it was decided.
    at = "reaped_at" if lineage is not None and lineage.windows_decision else "_activity"
    if since is not None:
        rows = rows.filter(**{f"{at}__gte": _aware(since)})
    if until is not None:
        rows = rows.filter(**{f"{at}__lt": _aware(until)})
    if state == "active":
        # Asked about one box, a box that went quiet still answers with what was open on it.
        open_rule = staleness.open_on_box if runner else staleness.active
        rows = open_rule(rows, unseen=access.once("unseen_q", staleness.unseen_q))
    elif state == "archived":
        rows = rows.filter(Q(status=Session.ARCHIVED) | staleness.unseen_q())
    return rows


def _session_by_key_or_404(request: HttpRequest, key: uuid.UUID, *, brain: bool = False) -> Session:
    """The fallback for a UUID that is not a session id: the runner's
    `session_key` (a cloud session's key is a Claude session UUID, and it is
    what the Open Sessions card shows). Read through the SAME authority as the
    id lookup, so it finds nothing the caller could not already open by id."""
    matches = list(
        readable_sessions(request, brain=brain)
        .filter(runner_binding__session_key=str(key))
        .values_list("pk", flat=True)[:5]
    )
    if not matches:
        raise HttpError(
            404,
            "no session with this id or session_key is visible to you: it does not exist, "
            "or it is private to someone else (an admin does not see a person's private "
            "session; `act-as-you`, with that person present, can)",
        )
    if len(matches) > 1:
        raise HttpError(
            409,
            "this session_key names more than one session; open one by id: "
            + ", ".join(str(m) for m in matches),
        )
    return _session_or_404(request, matches[0], brain=brain)


def _in_it_or_403(request: HttpRequest, session) -> None:
    # Bringing someone into a sensitive conversation, or copying it whole (a fork),
    # hands its words on: only its own people may, on its own chat surfaces. Without
    # this an agent's admin — an owner of a visitor's thread who is not IN it — could
    # add themselves, or fork it, and read it back.
    if not sensitivity.reads_content(session, user=request.user,
                                     chat_surface=sensitivity.request_is_chat_surface(request)):
        raise HttpError(403, sensitivity.NOT_IN_IT)


# The routes, by area. Each registers on `router` above, so the order here is the
# order paths are matched in: every module declaring a one-segment path (`/reset`,
# `/my-keys`, `/transfer-all`, …) comes before `api_read`, whose `/{session_id}`
# would otherwise take that segment as a session id.
from . import (  # noqa: E402,F401
    api_lifecycle,
    api_people,
    api_transfer,
    api_handoffs,
    api_read,
    api_attachments,
    api_page,
    api_secrets,
)
