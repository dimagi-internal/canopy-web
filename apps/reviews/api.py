"""Django Ninja v2 router for the reviews surface.

Endpoints:
  GET    /api/reviews/            — list all review requests (DDD-plans dashboard)
  POST   /api/reviews/            — create a review_request (orchestrator → server)
  GET    /api/reviews/<id>/       — poll for status (orchestrator) / show to human
  POST   /api/reviews/<id>/submit/ — human submits decisions + narration edits
  DELETE /api/reviews/<id>/       — delete a review request (dashboard cleanup)

Auth strategy: the same PAT Bearer flow used everywhere else in canopy-web.
The canopy-side orchestrator mints a Personal Access Token (via manage.py
create_token) and sends `Authorization: Bearer <raw>` on every call.
BearerTokenAuthMiddleware resolves the token to a real Django user, so all
three endpoints see an authenticated request.user — no special allowlist
hacks needed. The human review page uses the same session_auth (already
logged in via Google OAuth) or, if visibility=="link", the review is readable
by anyone with the URL (no ?t= token required).
"""
from __future__ import annotations

import hmac
import logging
from uuid import UUID

from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Status

from apps.api.auth import session_auth
from apps.api.errors import (
    TYPE_CONFLICT,
    TYPE_FORBIDDEN,
    TYPE_NOT_FOUND,
    TYPE_RATE_LIMIT,
    TYPE_VALIDATION,
    ProblemError,
)
from apps.api.route_gates import gate
from apps.common.client_ip import client_ip
from apps.common.csrf import csrf_rejected
from apps.common.rate_limit import over
from apps.feedback import reactions
from apps.harness import artifact_origin
from apps.reviews.notify import notify_suggestion, review_path
from apps.reviews.titles import narrative_title
from apps.runs.ddd import (
    RUN_CHILD_GATES,
    is_run_child_gate,
    narrative_slug_from_run_id,
)
from apps.walkthroughs import pinned
from apps.walkthroughs.models import Walkthrough
from apps.workspaces import links as wslinks
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc

from .models import ReviewRequest
from .schemas import (
    ReviewCreateIn,
    ReviewCreateOut,
    ReviewDestinationOut,
    ReviewListItemOut,
    ReviewRequestOut,
    ReviewSubmitIn,
    ReviewSuggestIn,
    ReviewSuggestOut,
)

log = logging.getLogger(__name__)

#: A share-link guest's suggestions per hour from one address. A person sends a few; an
#: agent works as a member and is exempt.
GUEST_SUGGESTS_PER_HOUR = 60
#: Emails a guest's suggestions may trigger per hour, per review and per address.
GUEST_MAILS_PER_HOUR = 12
#: Suggestions one review keeps (they live in one JSON column).
MAX_SUGGESTIONS = 500

router = Router(auth=session_auth, tags=["reviews"])

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _narrative_slug_of(review: ReviewRequest) -> str | None:
    """The narrative this review belongs to, or None for a run-child gate.

    The stored column wins. Deriving from the run_id is a fallback for legacy
    narrative-gate rows written before the column existed — and it is NEVER applied
    to a run-child gate, whose NULL is a deliberate assertion by create_review that
    the review belongs to no narrative. Re-deriving there overrode that decision and
    conjured a phantom narrative into the DDD rail."""
    if is_run_child_gate(review.gate):
        return None
    return (review.narrative_slug or "").strip() or narrative_slug_from_run_id(review.run_id)


def _get_or_404(rid: UUID) -> ReviewRequest:
    r = ReviewRequest.objects.filter(pk=rid).first()
    if r is None:
        raise ProblemError(404, "Review request not found", type_=TYPE_NOT_FOUND)
    return r


def _is_owner(request: HttpRequest, review: ReviewRequest) -> bool:
    return (
        request.user.is_authenticated
        and review.owner_id is not None
        and review.owner_id == request.user.id
    )


def _in_caller_workspaces(request: HttpRequest, review: ReviewRequest) -> bool:
    """The hard tenant boundary: a review is reachable only by a member of its
    workspace. A null-workspace review is reachable by no member at all."""
    # There is no "any authenticated user" fallback for a NULL workspace (the
    # NULL-means-allow leg): `reviews/0007` homed every existing row and every create
    # assigns one, so the leg would guard nothing but the next unhomed row. A `link` review is still readable by anyone (`_can_read`);
    # that is a property of the review, not of its tenant.
    if review.workspace_id is None:
        return False
    return review.workspace_id in wsvc.request_member_slugs(request)


def _can_read(request: HttpRequest, review: ReviewRequest) -> bool:
    """A member of the review's workspace can read it; a public (link) review is
    readable by anyone with the URL. NOT every authenticated user — that was a
    cross-workspace read leak."""
    if review.visibility == ReviewRequest.VISIBILITY_LINK:
        return True
    return request.user.is_authenticated and _in_caller_workspaces(request, review)


def _can_write(request: HttpRequest, review: ReviewRequest) -> bool:
    """Submitting a decision resolves the gate — it approves a story for
    building, so it is the author tier (`editor`), not mere membership. A viewer
    reads the review; public-readable grants no write, and neither does a role in
    some OTHER workspace."""
    return (
        request.user.is_authenticated
        and _in_caller_workspaces(request, review)
        and perms.can(request.user, review.workspace_id, perms.CONTENT_WRITE)
    )


def _token_ok(request: HttpRequest, review: ReviewRequest) -> bool:
    """True when the request carries the review's share token (``?t=<token>``).

    This is the capability that lets an EXTERNAL (non-dimagi, unauthenticated)
    reviewer submit SUGGESTIONS — never a submit that resolves the gate. The token
    is unguessable and never ambient (not a cookie), so it is not CSRF-forgeable.
    Constant-time compare. A link-visibility review must exist AND carry a token."""
    if review.visibility != ReviewRequest.VISIBILITY_LINK:
        return False
    provided = (request.GET.get("t") or "").strip()
    stored = (review.share_token or "").strip()
    if not provided or not stored:
        return False
    return hmac.compare_digest(provided, stored)


def _pinned_video(w: Walkthrough, member_slugs: set[str]) -> dict:
    """A video pinned to this review's version, as the reader may play it.

    A member of the video's workspace streams it on their session; anyone else —
    the guest holding the review link — gets the video's own share-token URL when
    it is public (visibility=link), and no URL when it is private. The review's
    link never widens a private video: it only says the cut exists."""
    url = viewer = None
    page = wslinks.scoped_path_or_none(w.workspace_id, f"/walkthrough/{w.id}")
    if page is None:
        pass  # no workspace, no address
    elif w.workspace_id in member_slugs:
        url, viewer = f"{page}/content", page
    elif w.visibility == Walkthrough.VISIBILITY_LINK and w.share_token:
        url = f"{page}/content?t={w.share_token}"
        viewer = f"{page}?t={w.share_token}"
    return {
        "cut_id": w.cut_id,
        "title": pinned.cut_title(w) if w.cut_id else w.title,
        "scene_ids": list(w.cut_scene_ids or []),
        "walkthrough_id": w.id,
        "video_url": url,
        "video_viewer_url": viewer,
        "duration_sec": w.duration_sec,
        # The product screens the cut films: plain URLs, safe for any reader.
        "app_links": pinned.app_links(w),
    }


def _pinned_videos(request: HttpRequest, review: ReviewRequest) -> dict:
    """The hero + per-cut videos pinned to THIS version.

    Read from the same resolver as the narrative page, so the review link and
    the narrative cannot disagree about which video is which cut. Only videos in
    the review's own workspace count: the version stamp is not proof of
    anything (an upload may name any review id), the tenant is."""
    if review.workspace_id is None:
        return {"version_video": None, "cut_videos": []}
    rows = pinned.pinned_video_rows(
        [review.id], Walkthrough.objects.filter(workspace_id=review.workspace_id)
    ).get(str(review.id), [])
    if not rows:
        return {"version_video": None, "cut_videos": []}
    pv = pinned.resolve(rows, (review.request_json or {}).get("narration"))
    slugs = wsvc.request_member_slugs(request)
    return {
        "version_video": _pinned_video(pv.hero, slugs) if pv.hero else None,
        "cut_videos": [_pinned_video(w, slugs) for w in pv.cuts],
    }


def _view_target(review: ReviewRequest) -> tuple[str, str]:
    """Where a view of this review is recorded: its NARRATIVE (a person reading
    any version of a story has looked at that story), or the review itself for a
    run-child gate that belongs to no narrative."""
    slug = _narrative_slug_of(review)
    return (reactions.NARRATIVE, slug) if slug else ("review", str(review.id))


def _signals(reviews) -> dict[str, dict]:
    """Origin + reaction fields for a batch of reviews (board task hal/T76).

    Comments are Feedback on this narrative VERSION plus the review's own
    external suggestions; views are views of its narrative. Constant queries."""
    reviews = list(reviews)
    targets = []
    for r in reviews:
        slug = _narrative_slug_of(r)
        targets.append(reactions.Target(
            key=str(r.id),
            feedback=[(reactions.NARRATIVE, slug, r.version)] if slug else [],
            views=[_view_target(r)],
            creator_id=r.owner_id,
            extra_commenters=[reactions.suggestion_identity(e) for e in (r.suggestions_json or [])],
        ))
    summary = reactions.summarize(targets)
    return {
        str(r.id): {
            "project_slug": r.project_slug,
            "session_id": r.source_session_id,
            "turn_id": r.source_turn_id,
            "agent_project": artifact_origin.project_out(r.agent_project),
            **summary[str(r.id)],
        }
        for r in reviews
    }


def _detail_payload(
    review: ReviewRequest, *, is_owner: bool, can_write: bool = False, can_decide: bool = False,
    videos: dict | None = None,
) -> dict:
    return {
        **_signals([review])[str(review.id)],
        "id": review.id,
        "run_id": review.run_id,
        "gate": review.gate,
        "status": review.status,
        "visibility": review.visibility,
        "narrative_slug": _narrative_slug_of(review),
        "request_json": review.request_json,
        "response_json": review.response_json,
        # External suggestions are shown only to a writer (owner / workspace member),
        # never to an anonymous link reader — so one external reviewer can't read
        # another's suggested wording.
        "suggestions": (review.suggestions_json or []) if can_write else [],
        "is_owner": is_owner,
        "workspace": review.workspace_id,
        "can_decide": can_decide,
        "title": _list_title(review.request_json or {}, _narrative_slug_of(review)),
        "created_at": review.created_at,
        "resolved_at": review.resolved_at,
        **(videos or {}),
    }


def _list_title(request_json: dict, narrative_slug: str | None = None) -> str | None:
    """A short human label — the narrative's name (see apps.reviews.titles)."""
    # Run-child product-findings reviews have no narrative — label by cluster count.
    if request_json.get("gate") == "product_findings":
        clusters = request_json.get("clusters") or []
        iteration = request_json.get("iteration")
        n = len(clusters) if isinstance(clusters, list) else 0
        label = f"Findings review — {n} finding{'s' if n != 1 else ''}"
        return f"{label} (iter {iteration})" if iteration is not None else label
    return narrative_title(request_json, narrative_slug)


def _list_item_payload(request: HttpRequest, review: ReviewRequest, signals: dict) -> dict:
    rj = review.request_json if isinstance(review.request_json, dict) else {}
    narration = rj.get("narration") or []
    is_own = _is_owner(request, review)
    if review.gate == "product_findings":
        clusters = rj.get("clusters") or []
        item_count = len(clusters) if isinstance(clusters, list) else 0
    else:
        item_count = len(narration) if isinstance(narration, list) else 0
    return {
        **signals,
        "id": review.id,
        "run_id": review.run_id,
        "gate": review.gate,
        "status": review.status,
        "visibility": review.visibility,
        "narrative_slug": _narrative_slug_of(review),
        "title": _list_title(rj, review.narrative_slug),
        "scene_count": item_count,
        "created_at": review.created_at,
        "resolved_at": review.resolved_at,
        "last_activity_at": review.resolved_at or review.created_at,
        "is_owner": is_own,
    }


# ---------------------------------------------------------------------------
# List (DDD-plans dashboard)
# ---------------------------------------------------------------------------


@router.get(
    "/",
    response=list[ReviewListItemOut],
    summary="List review requests (DDD-plans dashboard)",
)
@gate("member")
def list_reviews(
    request: HttpRequest,
    q: str = "",
    status: str = "",
    order: str = "-last_activity",
    project: str = "",
    session: str = "",
    turn: str = "",
    agent_project: str = "",
) -> list[ReviewListItemOut]:
    """
    List every review request for the DDD-plans dashboard.

    Members see the reviews of their workspaces (session or PAT) — the same
    read rule as GET /<id>/. Supports a free-text `q` (matches narrative_slug,
    run_id, gate, or title), an optional `status` filter (pending|resolved),
    and `order` ∈ {-last_activity, last_activity, -created, created, narrative_slug}.
    Default sort is most-recently-edited first.
    """
    # Workspace scoping: honor the /w/{ws} prefix when present (already
    # membership-checked by WorkspaceResolveMiddleware); on the flat mount,
    # scope to every workspace the caller belongs to. A null-workspace review
    # is in nobody's scope (see `_in_caller_workspaces`).
    qs = ReviewRequest.objects.filter(workspace_id__in=wsvc.request_workspace_slugs(request))
    if status in (ReviewRequest.STATUS_PENDING, ReviewRequest.STATUS_RESOLVED):
        qs = qs.filter(status=status)
    # Origin filters (T76): `project` = the repo project_slug; `agent_project` =
    # the board project (`hal/P5`, `hal:P5` or an id); `session` / `turn` = the
    # canopy session / turn the review was opened from.
    if project:
        qs = qs.filter(project_slug=project)
    for field, value in (("source_session_id", session), ("source_turn_id", turn)):
        if value:
            try:
                qs = qs.filter(**{field: UUID(value.strip())})
            except ValueError:
                qs = qs.none()
    project_filter = artifact_origin.parse_project_filter(agent_project)
    if project_filter:
        qs = qs.filter(**project_filter)

    # Build derived rows once, then filter/sort in Python — the review set is
    # team-internal and small, and narrative_slug/title live inside the JSON payload.
    rows = list(qs.select_related("agent_project__agent"))
    signals = _signals(rows)
    items = [_list_item_payload(request, r, signals[str(r.id)]) for r in rows]

    needle = q.strip().lower()
    if needle:
        items = [
            it
            for it in items
            if needle in (it["narrative_slug"] or "").lower()
            or needle in it["run_id"].lower()
            or needle in it["gate"].lower()
            or needle in (it["title"] or "").lower()
        ]

    sort_keys = {
        "-last_activity": (lambda it: it["last_activity_at"], True),
        "last_activity": (lambda it: it["last_activity_at"], False),
        "-created": (lambda it: it["created_at"], True),
        "created": (lambda it: it["created_at"], False),
        # Run-child reviews have no slug; sort them together at the end rather than
        # crashing the whole list on a None.
        "narrative_slug": (lambda it: ((it["narrative_slug"] or "~").lower()), False),
    }
    key_fn, reverse = sort_keys.get(order, sort_keys["-last_activity"])
    items.sort(key=key_fn, reverse=reverse)

    return [ReviewListItemOut.model_validate(it) for it in items]


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@router.post(
    "/",
    response={201: ReviewCreateOut},
    summary="Create a review request (orchestrator)",
)
@gate("content.write", kind="content")  # creation_workspace + CONTENT_WRITE
def create_review(request: HttpRequest, payload: ReviewCreateIn) -> Status:
    """
    Called by the canopy orchestrator when it hits a pause gate.

    The orchestrator authenticates via a Personal Access Token (PAT).
    Returns the review's UUID and the share URL the human will visit.
    """
    request_json = payload.request_json
    run_id = str(request_json.get("run_id", ""))
    gate = str(request_json.get("gate", ""))

    # Narrative identity + version. `narrative_slug` (narrative_id) is explicit when the
    # plugin sends it, else derived from the run_id slug. A narrative-agreement
    # review (gate concept_change) opens a NEW version; other narrative gates attach to
    # the current version so version numbers stay clean (1, 2, 3, …).
    #
    # RUN-CHILD gates (product_findings) are NOT narrative versions — they hang off the
    # run, not the narrative timeline. Carrying a narrative_slug here is what made the
    # findings review surface as a bogus "v3" row, so run-child gates get
    # narrative_slug=None and version=0 (the sentinel for "not a narrative version").
    is_narrative_gate = gate in ("concept_change", "narrative-agreement")
    if gate in RUN_CHILD_GATES:
        narrative_slug = None
        version = 0
    else:
        narrative_slug = (request_json.get("narrative_slug") or narrative_slug_from_run_id(run_id)) or None
        version = None  # numbered below, within the workspace it is created in

    # Guard the free-string request_json values against their column limits before
    # the write. They come from an unbounded dict, so an over-length value is a
    # Postgres-only "value too long" 500 (SQLite dev/test doesn't enforce varchar
    # length, so it slips through CI). Bound off the model so this can't drift.
    for field, value in (("run_id", run_id), ("gate", gate), ("narrative_slug", narrative_slug or "")):
        limit = ReviewRequest._meta.get_field(field).max_length
        if limit and len(value) > limit:
            raise ProblemError(
                422, f"{field} exceeds the {limit}-character limit", type_=TYPE_VALIDATION
            )

    # Assign the owning workspace — one the caller is ALREADY in. They are never
    # `ensure_member`ed into the org default (that would make a review create a way
    # to gain EDITOR of it); see wsvc.creation_workspace.
    ws = wsvc.creation_workspace(request)
    if ws is None:
        raise ProblemError(
            422,
            "No workspace to create this review in",
            type_=TYPE_VALIDATION,
            detail=wsvc.creation_refusal(request),
        )
    if not perms.can(request.user, ws, perms.CONTENT_WRITE):
        raise ProblemError(
            403,
            "Editor role required",
            type_=TYPE_FORBIDDEN,
            detail=f"opening a review requires the editor role in {ws.slug!r}",
        )
    if version is None:
        # Numbered within this workspace: counting every tenant's reviews by the
        # same (free-text) slug told the caller another workspace has it.
        latest = ReviewRequest.next_version(narrative_slug, workspace=ws.slug)
        version = latest if is_narrative_gate else max(latest - 1, 1)

    # What made it (T76) — see apps/harness/artifact_origin.py. Never refuses.
    origin = artifact_origin.resolve(
        request, session=payload.session_id or "", turn=payload.turn_id or "",
        agent_project=payload.agent_project or "", run_id=run_id,
    )
    project_slug = (payload.project_slug or str(request_json.get("project_slug") or "")).strip()[:200]

    review = ReviewRequest.objects.create(
        **origin,
        project_slug=project_slug or None,
        run_id=run_id,
        narrative_slug=narrative_slug,
        version=version,
        gate=gate,
        status=ReviewRequest.STATUS_PENDING,
        request_json=request_json,
        response_json=None,
        visibility=payload.visibility,
        owner=request.user if request.user.is_authenticated else None,
        workspace=ws,
    )

    # Every narrative review is read and decided on a storyboard: give it one
    # (an existing board carrying the narrative, else a one-narrative board) and
    # put its gate decision there as a row. Never refuses the create.
    if _narrative_slug_of(review):
        from apps.storyboards import review_gate

        review_gate.ensure_for_review(review)

    # Build the hosted-review URL, under the review's workspace. The page
    # forwards to the review's storyboard (apps.reviews.views.review_page).
    url = review_path(review)

    # For a shareable (link) review, mint a per-review share token so an EXTERNAL
    # (non-dimagi) reviewer can submit SUGGESTIONS via ?t=<token> without a login.
    token = (
        review.ensure_share_token()
        if review.visibility == ReviewRequest.VISIBILITY_LINK
        else None
    )

    return Status(
        201,
        ReviewCreateOut(
            id=review.id,
            url=url,
            share_token=token,
            share_url=wslinks.scoped_url(ws, f"/review/{review.pk}/" + (f"?t={token}" if token else "")),
            workspace=review.workspace_id,
        ),
    )


# ---------------------------------------------------------------------------
# Detail / Poll
# ---------------------------------------------------------------------------


@router.get(
    "/{rid}/",
    response=ReviewRequestOut,
    auth=None,  # Public (visibility=link) reviews are readable without a session.
    summary="Get review request detail or poll for resolution",
)
@gate("token-link")  # auth=None; link review readable TOKENLESS by anyone, else member
def get_review(request: HttpRequest, rid: UUID, ws: str = "") -> ReviewRequestOut:
    """
    Returns the full review request + current status.

    Access rules:
    - A member of the review's workspace can read it.
    - Anyone may read if visibility=="link" (no token required).
    - Otherwise → 404 (don't leak existence).

    `ws` is the workspace the page's URL names (`/w/<ws>/review/<id>`): a review
    that lives in another workspace is not at that address (404).
    """
    review = _get_or_404(rid)

    if not _can_read(request, review):
        raise ProblemError(404, "Review request not found", type_=TYPE_NOT_FOUND)
    if ws and ws != review.workspace_id:
        raise ProblemError(404, "Review request not found", type_=TYPE_NOT_FOUND)

    is_own = _is_owner(request, review)
    reactions.record_view(request, *_view_target(review))

    # Suggestions are internal reading — any member of the review's workspace
    # sees them, a viewer included; only an anonymous link reader does not.
    return ReviewRequestOut.model_validate(
        _detail_payload(
            review, is_owner=is_own,
            can_write=request.user.is_authenticated and _in_caller_workspaces(request, review),
            can_decide=_can_write(request, review),
            videos=_pinned_videos(request, review),
        )
    )


# ---------------------------------------------------------------------------
# Destination — where the retired review page now lives
# ---------------------------------------------------------------------------


def destination_for(request: HttpRequest, review: ReviewRequest) -> tuple[str, str | None]:
    """(verdict, url) for opening a review's old page.

    ``verdict`` is ``"go"`` (url is the storyboard, app-relative), ``"page"``
    (no narrative: a findings review keeps its own page), ``"login"`` (signed
    out, no valid token) or ``"missing"`` (404). The board's share token rides
    along ONLY for a caller holding the review's own valid token — a member
    reads the board on their session, and nobody else is handed a board token."""
    from apps.storyboards import review_gate

    if review_gate.narrative_of(review) is None:
        return ("page", None) if _can_read(request, review) else ("missing", None)
    token_ok = _token_ok(request, review)
    member = request.user.is_authenticated and _in_caller_workspaces(request, review)
    if not token_ok and not member:
        return ("missing", None) if request.user.is_authenticated else ("login", None)
    url = review_gate.destination(review, token_ok=token_ok)
    return ("go", url) if url else ("missing", None)


@router.get(
    "/{rid}/destination",
    response=ReviewDestinationOut,
    auth=None,  # a valid ?t= review token, or a member of the review's workspace
    summary="Where a review's page now lives (its narrative on a storyboard)",
)
# auth=None; ?t= review token (board token handed on) or a member; may create the review's board
@gate("token-link", "member")
def get_review_destination(request: HttpRequest, rid: UUID, ws: str = "") -> ReviewDestinationOut:
    """The review page is retired: a narrative review is read and decided on a
    storyboard. Returns that board's address at the narrative's entry — with the
    board's share token only when the caller presented the review's own valid
    token — or ``url: null`` for a review with no narrative (a findings review),
    whose page stays. 404 when the caller may not open the review."""
    review = _get_or_404(rid)
    if ws and ws != review.workspace_id:
        raise ProblemError(404, "Review request not found", type_=TYPE_NOT_FOUND)
    verdict, url = destination_for(request, review)
    if verdict in ("missing", "login"):
        raise ProblemError(404, "Review request not found", type_=TYPE_NOT_FOUND)
    return ReviewDestinationOut(url=url)


# ---------------------------------------------------------------------------
# Submit
# ---------------------------------------------------------------------------


@router.post(
    "/{rid}/submit/",
    response=ReviewRequestOut,
    auth=None,  # handler enforces _can_write (auth required) + CSRF; 403 not 401 for readable-but-anonymous
    summary="Submit decisions + narration edits (human → server)",
)
@gate("content.write", kind="content")  # auth=None but handler requires editor + CSRF
def submit_review(request: HttpRequest, rid: UUID, payload: ReviewSubmitIn) -> ReviewRequestOut:
    """
    Human submits their decisions and any narration edits.

    Flips status to "resolved" and stamps resolved_at.  Can only be submitted
    once; re-submission on an already-resolved review → 403.
    """
    review = _get_or_404(rid)

    # Give a 404 (not 403) when the caller can't even read the review, so we don't
    # leak existence.  When they CAN read but lack write permission (e.g. anonymous
    # caller on a public review), return 403.
    if not _can_read(request, review):
        raise ProblemError(404, "Review request not found", type_=TYPE_NOT_FOUND)
    if not _can_write(request, review):
        raise ProblemError(
            403, "Submitting a review requires the editor role in its workspace",
            type_=TYPE_FORBIDDEN,
        )

    # auth=None means Ninja never runs a CSRF check for session-cookie writers;
    # re-run Django's. PAT callers skip it (BearerTokenAuthMiddleware sets
    # _dont_enforce_csrf_checks).
    if csrf_rejected(request):
        raise ProblemError(403, "CSRF verification failed", type_=TYPE_FORBIDDEN)

    if review.status == ReviewRequest.STATUS_RESOLVED:
        raise ProblemError(
            403,
            "Review already resolved",
            type_=TYPE_FORBIDDEN,
            detail="This review has already been submitted and cannot be re-submitted.",
        )

    review.response_json = payload.response_json
    review.status = ReviewRequest.STATUS_RESOLVED
    review.resolved_at = timezone.now()
    review.save(update_fields=["response_json", "status", "resolved_at"])
    # The board's gate rows follow, so the storyboard no longer asks.
    from apps.storyboards import review_gate

    review_gate.mirror_submission(review, by_user=request.user)

    is_own = _is_owner(request, review)
    return ReviewRequestOut.model_validate(
        _detail_payload(
            review, is_owner=is_own, can_write=True, can_decide=True,
            videos=_pinned_videos(request, review),
        )
    )


# ---------------------------------------------------------------------------
# Suggest (external, share-token authed) — does NOT resolve the gate
# ---------------------------------------------------------------------------


@router.post(
    "/{rid}/suggest/",
    response=ReviewSuggestOut,
    auth=None,  # share token OR a workspace member's session — checked below.
    summary="Submit a SUGGESTION (share-token reviewer, or a member saving edits)",
)
@gate("token-link", kind="content")  # auth=None; ?t= share token on a link review; never resolves the gate
def suggest_review(request: HttpRequest, rid: UUID, payload: ReviewSuggestIn) -> ReviewSuggestOut:
    """Suggested edits that NEVER resolve the gate — appended to the review's
    suggestions for its owner to review and accept, and the owner is told.

    Two callers:
    - an external reviewer holding the share token (``?t=<token>``). The token is
      unguessable and never ambient (not a cookie), so no CSRF check is needed;
    - a member of the review's workspace saving wording edits WITHOUT deciding.
      Before this, a member's only way to keep an edit was "Submit — approve &
      build", which locks the narrative as the build plan. A
      session is ambient, so this path is CSRF-checked like /submit/."""
    review = _get_or_404(rid)

    # 404 (not 403) when unreadable, so we don't leak existence.
    if not _can_read(request, review):
        raise ProblemError(404, "Review request not found", type_=TYPE_NOT_FOUND)
    via_token = _token_ok(request, review)
    as_member = request.user.is_authenticated and _in_caller_workspaces(request, review)
    if not via_token and not as_member:
        raise ProblemError(
            403, "A valid share token is required to suggest", type_=TYPE_FORBIDDEN
        )
    if not via_token and csrf_rejected(request):
        raise ProblemError(403, "CSRF verification failed", type_=TYPE_FORBIDDEN)

    if review.status == ReviewRequest.STATUS_RESOLVED:
        raise ProblemError(
            403,
            "Review already resolved",
            type_=TYPE_FORBIDDEN,
            detail="This review has been resolved; suggestions are closed.",
        )

    # A share-link guest is anonymous: it gets limits a person never meets. A member is
    # exempt from the rate limits; everyone shares the cap on stored suggestions.
    guest = via_token and not as_member
    ip = client_ip(request) or "unknown"
    if guest and over(f"review-suggest:ip:{ip}", GUEST_SUGGESTS_PER_HOUR, 3600):
        raise ProblemError(429, "Too many requests", type_=TYPE_RATE_LIMIT,
                           detail="Too many suggestions from this address. Try again later.")
    if len(review.suggestions_json or []) >= MAX_SUGGESTIONS:
        raise ProblemError(409, "This review holds as many suggestions as it can", type_=TYPE_CONFLICT,
                           detail="Ask the review's owner to read the ones already sent.")
    # Past the mail limits a guest's suggestion is still kept, but nobody is emailed
    # (no notification, no cc): the share link must not be a way to send mail.
    # Both counters are bumped, hence `|`, not `or`.
    mail_ok = not guest or not (
        over(f"review-suggest-mail:review:{review.pk}", GUEST_MAILS_PER_HOUR, 3600)
        | over(f"review-suggest-mail:ip:{ip}", GUEST_MAILS_PER_HOUR, 3600)
    )

    name = payload.name
    if not (name or "").strip() and request.user.is_authenticated:
        name = request.user.email or None
    # The submitter is cc'd on the notification. A signed-in caller's address is
    # known; a share-link guest may give one. A malformed address is dropped, not
    # refused — it must never cost the reviewer their suggestion.
    email = (request.user.email if request.user.is_authenticated else None) or _valid_email(payload.email)
    count = review.add_suggestion(payload.response_json, name, email)
    # One place a narrative's feedback lives (spec C): the suggestion also lands in
    # the Feedback pool, in a storyboard round when one is open. Late import: both
    # are product apps and storyboards must not load at reviews import time.
    from apps.storyboards import rounds as board_rounds

    board_rounds.ingest_review_suggestion(
        review, name=name, email=email, response_json=payload.response_json, count=count,
        by_user=request.user if request.user.is_authenticated else None,
    )
    if mail_ok:
        notify_suggestion(review, name, count, submitter_email=email)
    else:
        log.info("review %s: guest suggestion kept, notification skipped (mail limit)", review.pk)
    return ReviewSuggestOut(ok=True, suggestion_count=count)


def _valid_email(value: str | None) -> str | None:
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    value = (value or "").strip()
    if not value:
        return None
    try:
        validate_email(value)
    except ValidationError:
        return None
    return value


# ---------------------------------------------------------------------------
# Delete (dashboard cleanup)
# ---------------------------------------------------------------------------


@router.delete(
    "/{rid}/",
    response={204: None},
    summary="Delete a review request (dashboard cleanup)",
)
@gate("content.write", kind="content")
def delete_review(request: HttpRequest, rid: UUID):
    """
    Delete a review request.

    Workspace-internal cleanup: any EDITOR of the review's workspace (session or
    PAT) may delete — reviews are owned by whichever identity posted them (often the
    orchestrator's PAT, not the human browsing), so restricting to the poster would
    make the human unable to tidy up. A viewer gets 403; a non-member gets 404, not
    the ability to delete another workspace's review.
    """
    review = _get_or_404(rid)
    if not _in_caller_workspaces(request, review):
        raise ProblemError(404, "Review request not found", type_=TYPE_NOT_FOUND)
    if not perms.can(request.user, review.workspace_id, perms.CONTENT_WRITE):
        raise ProblemError(
            403, "Deleting a review requires the editor role in its workspace",
            type_=TYPE_FORBIDDEN,
        )
    review.delete()
    return Status(204, None)
