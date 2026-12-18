"""/api/storyboards — the token gate is the part that matters."""
from __future__ import annotations

import json

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.feedback.models import Feedback
from apps.storyboards.models import Act, Entry, Storyboard
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


@pytest.fixture()
def owner():
    return User.objects.create_user("jj", "jj@dimagi.com", "pw")


@pytest.fixture()
def outsider():
    return User.objects.create_user("nope", "nope@example.org", "pw")


@pytest.fixture()
def ws(owner):
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role="owner")
    return ws


@pytest.fixture()
def board(ws):
    b = Storyboard.objects.create(
        slug="ecf-supply", title="What the money bought", workspace=ws
    )
    act = Act.objects.create(storyboard=b, title="Act one", position=0)
    Entry.objects.create(act=act, narrative_slug="verified-monitoring", position=0)
    return b


@pytest.fixture()
def member(owner):
    c = Client()
    c.force_login(owner)
    return c


def _post(client, url, payload):
    return client.post(url, json.dumps(payload), content_type="application/json")


COMMENT = {"body": "This act is the one that matters.", "author_name": "Ellyn"}
SUGGESTION = {
    "kind": "suggestion",
    "narrative_slug": "verified-monitoring",
    "suggested_text": "…a re-visit by a QC enumerator.",
    "author_name": "Sophie",
}


# ------------------------------------------------------------------- read gate


def test_anonymous_without_a_token_404s(board):
    assert Client().get(f"/api/storyboards/{board.slug}").status_code == 404


def test_anonymous_with_a_wrong_token_404s_not_403(board):
    """404, never 403 — a 403 would confirm the board exists."""
    board.ensure_share_token()
    r = Client().get(f"/api/storyboards/{board.slug}?t=nope")
    assert r.status_code == 404


def test_a_nonexistent_board_and_a_wrong_token_are_indistinguishable(board):
    board.ensure_share_token()
    missing = Client().get("/api/storyboards/no-such-board")
    wrong = Client().get(f"/api/storyboards/{board.slug}?t=nope")
    assert missing.status_code == wrong.status_code == 404


def test_anonymous_with_the_right_token_reads(board):
    t = board.ensure_share_token()
    r = Client().get(f"/api/storyboards/{board.slug}?t={t}")
    assert r.status_code == 200
    assert r.json()["title"] == "What the money bought"


def test_rotating_the_token_kills_the_old_link(board):
    old = board.ensure_share_token()
    board.rotate_share_token()
    assert Client().get(f"/api/storyboards/{board.slug}?t={old}").status_code == 404


def test_a_member_reads_without_any_token(member, board):
    assert member.get(f"/api/storyboards/{board.slug}").status_code == 200


def test_a_non_member_cannot_read_another_tenants_board(outsider, board):
    c = Client()
    c.force_login(outsider)
    assert c.get(f"/api/storyboards/{board.slug}").status_code == 404


# --------------------------------------------------------------- capabilities


def test_a_read_only_link_cannot_comment(board):
    t = board.ensure_share_token()  # capability defaults to read
    r = _post(Client(), f"/api/storyboards/{board.slug}/feedback?t={t}", COMMENT)
    assert r.status_code == 403
    assert Feedback.objects.count() == 0


def test_a_comment_link_can_comment_but_not_suggest(board):
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    t = board.ensure_share_token()

    assert _post(Client(), f"/api/storyboards/{board.slug}/feedback?t={t}", COMMENT).status_code == 200
    assert _post(Client(), f"/api/storyboards/{board.slug}/feedback?t={t}", SUGGESTION).status_code == 403
    assert Feedback.objects.count() == 1


def test_a_suggest_link_can_do_both(board):
    board.capability = Storyboard.CAP_SUGGEST
    board.save()
    t = board.ensure_share_token()

    assert _post(Client(), f"/api/storyboards/{board.slug}/feedback?t={t}", COMMENT).status_code == 200
    assert _post(Client(), f"/api/storyboards/{board.slug}/feedback?t={t}", SUGGESTION).status_code == 200
    assert Feedback.objects.count() == 2


def test_a_guest_link_is_rate_limited_but_a_member_is_not(board, member, monkeypatch):
    from apps.storyboards import api as board_api

    monkeypatch.setattr(board_api, "GUEST_NOTES_PER_HOUR", 2)
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    t = board.ensure_share_token()
    url = f"/api/storyboards/{board.slug}/feedback?t={t}"
    assert [_post(Client(), url, COMMENT).status_code for _ in range(3)] == [200, 200, 429]
    assert _post(member, f"/api/storyboards/{board.slug}/feedback", COMMENT).status_code == 200
    assert Feedback.objects.count() == 3


def test_feedback_without_a_token_404s_before_it_can_403(board):
    """No token means no read access, so the board is invisible — you must not
    learn its capability by probing."""
    assert _post(Client(), f"/api/storyboards/{board.slug}/feedback", COMMENT).status_code == 404


# ------------------------------------------------------------- what gets stored


def test_an_anonymous_comment_records_no_submitted_by(board):
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    t = board.ensure_share_token()
    _post(Client(), f"/api/storyboards/{board.slug}/feedback?t={t}", COMMENT)

    fb = Feedback.objects.get()
    assert fb.author_name == "Ellyn"
    assert fb.submitted_by is None, "the external author has no account to borrow"
    assert fb.channel == "web"


def test_whole_board_feedback_targets_the_storyboard(board):
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    t = board.ensure_share_token()
    _post(Client(), f"/api/storyboards/{board.slug}/feedback?t={t}", COMMENT)

    fb = Feedback.objects.get()
    assert (fb.target_kind, fb.target_ref) == ("storyboard", board.slug)


def test_an_act_note_says_which_act(board):
    """Act-level notes all target the board, so without an anchor a reader's
    most structural feedback ("act II doesn't follow from act I") arrives
    indistinguishable from a note on any other act."""
    two = Act.objects.create(storyboard=board, title="Act two", position=1)
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    t = board.ensure_share_token()

    read = Client().get(f"/api/storyboards/{board.slug}?t={t}").json()
    anchors = [a["anchor_id"] for a in read["acts"]]
    assert len(set(anchors)) == 2, "two acts, two anchors"

    for anchor in anchors:
        _post(
            Client(),
            f"/api/storyboards/{board.slug}/feedback?t={t}",
            {**COMMENT, "anchor_id": anchor},
        )

    assert set(Feedback.objects.values_list("anchor_id", flat=True)) == set(anchors)
    # And the anchor resolves back to an act — feedback holds a pointer, never a
    # copy of the act.
    assert anchors[1] == f"act:{two.key}"


def test_an_act_anchor_survives_the_board_being_re_imported(member, board, ws):
    """The guarantee that matters, because BOTH write paths replace acts
    wholesale (`board.acts.all().delete()` then recreate). Anchoring to the row
    id would orphan every act note the first time the file was pushed again —
    which is the normal way this board is edited."""
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    t = board.ensure_share_token()
    before = Client().get(f"/api/storyboards/{board.slug}?t={t}").json()["acts"][0]["anchor_id"]
    old_pk = board.acts.get().pk

    body = {
        "title": board.title,
        "acts": [
            {
                "title": "Act one",
                "prose": "Now with connective tissue.",
                "entries": [{"narrative_slug": "verified-monitoring"}],
            }
        ],
    }
    r = member.patch(
        f"/api/storyboards/{board.slug}", json.dumps(body), content_type="application/json"
    )
    assert r.status_code == 200, r.content

    after = Client().get(f"/api/storyboards/{board.slug}?t={t}").json()["acts"][0]["anchor_id"]
    assert after == before
    assert board.acts.get().pk != old_pk, (
        "the row was replaced, as this write path always does — which is exactly "
        "why the anchor cannot be the row id"
    )


def test_a_declared_key_keeps_act_notes_attached_through_a_retitle(member, board):
    """Identity is stated, never guessed: without a declared key a retitle is
    indistinguishable from replacing the act, and re-pointing a stranger's note
    at different words is worse than dropping it."""
    t = board.ensure_share_token()

    def _put(title, key):
        return member.patch(
            f"/api/storyboards/{board.slug}",
            json.dumps({"acts": [{"key": key, "title": title, "entries": []}]}),
            content_type="application/json",
        )

    assert _put("Six weeks to a supply base", "supply-base").status_code == 200
    before = Client().get(f"/api/storyboards/{board.slug}?t={t}").json()["acts"][0]["anchor_id"]
    assert _put("What six weeks of procurement bought", "supply-base").status_code == 200
    after = Client().get(f"/api/storyboards/{board.slug}?t={t}").json()["acts"][0]["anchor_id"]

    assert before == after == "act:supply-base"


def test_two_acts_with_the_same_title_still_get_distinct_anchors(member, board):
    assert (
        member.patch(
            f"/api/storyboards/{board.slug}",
            json.dumps({"acts": [{"title": "Act", "entries": []}, {"title": "Act", "entries": []}]}),
            content_type="application/json",
        ).status_code
        == 200
    )
    keys = list(board.acts.values_list("key", flat=True))
    assert keys == ["act", "act-2"]


def test_the_version_it_was_left_against_is_recorded(board):
    """The page FOLLOWS the current release, so without this a comment loses its
    anchor the moment the narrative moves."""
    board.capability = Storyboard.CAP_SUGGEST
    board.save()
    t = board.ensure_share_token()
    _post(
        Client(),
        f"/api/storyboards/{board.slug}/feedback?t={t}",
        {**SUGGESTION, "target_version": 17, "anchor_id": "the-goal"},
    )

    fb = Feedback.objects.get()
    assert (fb.target_kind, fb.target_ref) == ("narrative", "verified-monitoring")
    assert (fb.target_version, fb.anchor_id) == (17, "the-goal")


def test_feedback_against_a_narrative_not_on_this_board_404s(board):
    """An outsider holding one board's link must not be able to file against a
    narrative that board does not contain."""
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    t = board.ensure_share_token()
    r = _post(
        Client(),
        f"/api/storyboards/{board.slug}/feedback?t={t}",
        {**COMMENT, "narrative_slug": "somebody-elses-narrative"},
    )
    assert r.status_code == 404
    assert Feedback.objects.count() == 0


def test_the_caller_cannot_forge_its_channel(board):
    """`channel` is server-set. StrictModel rejects the extra key outright."""
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    t = board.ensure_share_token()
    r = _post(
        Client(),
        f"/api/storyboards/{board.slug}/feedback?t={t}",
        {**COMMENT, "channel": "email"},
    )
    assert r.status_code == 422


# ----------------------------------------------------------------- member ops


def test_create_list_and_share(member, ws):
    created = _post(
        member,
        "/api/storyboards/",
        {
            "slug": "supply",
            "title": "Supply",
            "acts": [{"title": "One", "entries": [{"narrative_slug": "verified-monitoring"}]}],
        },
    )
    assert created.status_code == 200, created.content
    assert created.json()["acts"][0]["entries"][0]["narrative_slug"] == "verified-monitoring"

    listed = member.get("/api/storyboards/").json()["items"]
    assert {b["slug"] for b in listed} == {"supply"}
    assert listed[0]["share_url"] is None, "no token minted until you ask"

    share = member.post("/api/storyboards/supply/share").json()
    assert "?t=" in share["share_url"]


def test_patch_replaces_the_acts_wholesale(member, board):
    r = member.patch(
        f"/api/storyboards/{board.slug}",
        json.dumps({"title": "Renamed", "acts": [{"title": "Only act", "entries": []}]}),
        content_type="application/json",
    )
    assert r.status_code == 200
    body = r.json()
    assert body["title"] == "Renamed"
    assert [a["title"] for a in body["acts"]] == ["Only act"]


def test_an_outsider_cannot_edit(outsider, board):
    c = Client()
    c.force_login(outsider)
    r = c.patch(
        f"/api/storyboards/{board.slug}",
        json.dumps({"title": "Mine now"}),
        content_type="application/json",
    )
    assert r.status_code == 404


# --------------------------------------------------- the reviewer surface read


def test_reading_a_narrative_uses_the_same_token_gate(board):
    t = board.ensure_share_token()
    url = f"/api/storyboards/{board.slug}/narratives/verified-monitoring"
    assert Client().get(url).status_code == 404
    assert Client().get(f"{url}?t=nope").status_code == 404
    # right token, but nothing published yet for that slug
    assert Client().get(f"{url}?t={t}").status_code == 404


def test_a_narrative_not_on_this_board_404s(board, ws):
    """One board's link must not be a read handle for every narrative in the
    workspace."""
    from apps.reviews.models import ReviewRequest

    ReviewRequest.objects.create(
        run_id="somebody-elses-2026-07-26-001",
        request_json={
            "gate": "concept_change",
            "narrative_slug": "somebody-elses",
            "narration": [{"id": "x", "title": "X", "text": "Secret."}],
        },
        gate="concept_change",
        visibility="link",
        workspace_id=ws.slug,
        version=1,
    )
    t = board.ensure_share_token()
    r = Client().get(f"/api/storyboards/{board.slug}/narratives/somebody-elses?t={t}")
    assert r.status_code == 404


def test_the_reader_gets_current_and_previous_narration(board, ws):
    from apps.reviews.models import ReviewRequest

    for version, text in ((1, "The old line."), (2, "The new line.")):
        ReviewRequest.objects.create(
            run_id=f"verified-monitoring-2026-07-26-00{version}",
            request_json={
                "gate": "concept_change",
                "narrative_slug": "verified-monitoring",
                "narration": [{"id": "the-goal", "title": "The goal", "text": text}],
            },
            gate="concept_change",
            visibility="link",
            workspace_id=ws.slug,
            version=version,
        )

    t = board.ensure_share_token()
    r = Client().get(f"/api/storyboards/{board.slug}/narratives/verified-monitoring?t={t}")
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["version"] == 2
    assert body["previous_version"] == 1
    assert body["narration"][0]["text"] == "The new line."
    assert body["previous_narration"][0]["text"] == "The old line."
    assert body["capability"] == "read"


def test_the_share_url_is_on_the_public_base_url(member, board, settings):
    """The link is built on CANOPY_PUBLIC_BASE_URL, prefix and all — never the
    request's host, which an in-process MCP call reports as localhost.
    Under a path prefix the
    link must keep the prefix, or it 404s; the base URL carries it."""
    settings.CANOPY_PUBLIC_BASE_URL = "https://labs.example.org/canopy"
    url = member.post(f"/api/storyboards/{board.slug}/share").json()["share_url"]
    # Under the board's workspace like every artifact.
    assert url.startswith(f"https://labs.example.org/canopy/w/{board.workspace_id}/storyboard/"), url
    assert "?t=" in url


def test_the_share_url_has_no_prefix_when_served_at_root(member, board):
    from django.urls import set_script_prefix

    set_script_prefix("/")
    url = member.post(f"/api/storyboards/{board.slug}/share").json()["share_url"]
    assert f"/w/{board.workspace_id}/storyboard/" in url and "/canopy/" not in url, url


def test_the_reviewer_surface_heading_is_not_a_copy_of_its_own_body(board, ws):
    """The stored title is derived from the story's opening, so using it verbatim
    made the <h1> a truncated copy of the paragraph beneath it — and the story
    itself is the whole narration concatenated, printed above a scene-by-scene
    breakdown of the same text. Observed on the live rf-surveys arc."""
    from apps.reviews.models import ReviewRequest

    long_story = (
        "Since the independent survey is what verifies the program, Maya can also "
        "inspect the quality of the survey itself — the focus shifts from reviewing "
        "program performance to reviewing the surveyors. Maya opens the dashboard."
    )
    ReviewRequest.objects.create(
        run_id="verified-monitoring-2026-07-26-001",
        request_json={
            "gate": "concept_change",
            "narrative_slug": "verified-monitoring",
            "narrative": long_story,
            "narration": [{"id": "the-goal", "title": "The goal", "text": long_story}],
        },
        gate="concept_change",
        visibility="link",
        workspace_id=ws.slug,
        version=1,
    )

    t = board.ensure_share_token()
    body = Client().get(
        f"/api/storyboards/{board.slug}/narratives/verified-monitoring?t={t}"
    ).json()

    assert body["title"] == "Verified Monitoring"
    assert not body["story"].startswith(body["title"])
    # One sentence, not the whole narration — the scenes below carry the rest.
    assert body["story"].endswith(".")
    assert len(body["story"]) < len(long_story)


def test_an_empty_note_is_refused_rather_than_silently_stored(board):
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    t_ = board.ensure_share_token()
    r = _post(Client(), f"/api/storyboards/{board.slug}/feedback?t={t_}",
              {"body": "   ", "author_name": "Ellyn"})
    assert r.status_code == 422
    assert Feedback.objects.count() == 0


# ---------------------------------------------------------------- reading back


def _leave(board, **over):
    t = board.share_token or board.ensure_share_token()
    return _post(Client(), f"/api/storyboards/{board.slug}/feedback?t={t}", {**COMMENT, **over})


def test_a_member_reads_the_notes_left_on_the_board(member, board):
    """The closing half of the loop. Without it a reviewer could leave notes and
    the people who sent them the link had no way to read them short of curl."""
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    _leave(board, body="Act one runs long.", anchor_id=board.acts.get().anchor_id)
    _leave(board, body="This scene is the one.", narrative_slug="verified-monitoring")

    r = member.get(f"/api/storyboards/{board.slug}/notes")
    assert r.status_code == 200, r.content
    items = r.json()["items"]
    assert {i["body"] for i in items} == {"Act one runs long.", "This scene is the one."}
    assert {i["target_kind"] for i in items} == {"storyboard", "narrative"}


def test_a_token_holder_cannot_read_the_notes(board):
    """A reviewer reading the other reviewers' notes is exactly the bias you were
    trying to avoid by asking them separately — and the rows carry names given
    to us, not to each other. The read token grants the board, never this."""
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    t = board.ensure_share_token()
    _leave(board, body="Something private.")

    r = Client().get(f"/api/storyboards/{board.slug}/notes?t={t}")
    assert r.status_code in (401, 404)
    assert b"Something private." not in r.content
    # And it answers a real board exactly as it answers a fictional one, so the
    # refusal cannot be used to probe which boards exist.
    assert r.status_code == Client().get("/api/storyboards/no-such-board/notes").status_code


def test_a_non_member_cannot_read_the_notes(outsider, board):
    c = Client()
    c.force_login(outsider)
    assert c.get(f"/api/storyboards/{board.slug}/notes").status_code == 404


def test_the_notes_view_does_not_hand_out_author_emails(member, board):
    board.capability = Storyboard.CAP_COMMENT
    board.save()
    _leave(board, author_email="sophie@example.org", body="Reachable elsewhere.")
    item = member.get(f"/api/storyboards/{board.slug}/notes").json()["items"][0]
    assert "author_email" not in item


def test_notes_from_another_board_do_not_appear(member, board, ws):
    other = Storyboard.objects.create(slug="other", title="Other", workspace=ws)
    other.capability = Storyboard.CAP_COMMENT
    other.save()
    act = Act.objects.create(storyboard=other, title="Only act", position=0)
    Entry.objects.create(act=act, narrative_slug="somewhere-else", position=0)
    _leave(other, body="Belongs to the other board.")

    bodies = [i["body"] for i in member.get(f"/api/storyboards/{board.slug}/notes").json()["items"]]
    assert "Belongs to the other board." not in bodies


def test_the_board_read_tells_a_member_it_is_theirs(member, board):
    assert member.get(f"/api/storyboards/{board.slug}").json()["is_member"] is True


def test_the_board_read_does_not_tell_a_token_holder_that(board):
    t = board.ensure_share_token()
    assert Client().get(f"/api/storyboards/{board.slug}?t={t}").json()["is_member"] is False


def test_a_wordless_row_is_not_shown_as_a_note(member, board):
    """Ingest refuses to create one, but rows that predate that guard
    may exist and would render as an empty card attributed to
    "Anonymous" — a reviewer who appears to have said nothing."""
    from apps.feedback.models import Feedback

    Feedback.objects.create(target_kind="storyboard", target_ref=board.slug, workspace=board.workspace, body="")
    Feedback.objects.create(target_kind="storyboard", target_ref=board.slug, workspace=board.workspace, body="Real words.")

    items = member.get(f"/api/storyboards/{board.slug}/notes").json()["items"]
    assert [i["body"] for i in items] == ["Real words."]


# ---------------------------------------------------------------------- layout


def test_a_board_is_a_review_board_unless_it_says_otherwise(member, board):
    r = member.get("/api/storyboards/ecf-supply")
    assert r.status_code == 200
    assert r.json()["layout"] == "review"


def test_the_layout_can_be_switched_without_touching_the_arc(member, board):
    """Turning a review board into a reel must not be a re-import: the acts and
    entries are the same work, and re-sending them risks losing an override."""
    r = member.patch(
        "/api/storyboards/ecf-supply",
        json.dumps({"layout": "reel"}),
        content_type="application/json",
    )
    assert r.status_code == 200, r.content
    assert r.json()["layout"] == "reel"
    assert Entry.objects.filter(act__storyboard=board).count() == 1


def test_entry_overrides_round_trip_through_the_api(member, board):
    r = member.patch(
        "/api/storyboards/ecf-supply",
        json.dumps(
            {
                "acts": [
                    {
                        "title": "Watch in order",
                        "entries": [
                            {
                                "narrative_slug": "verified-monitoring",
                                "title": "Survey quality review",
                                "blurb": "Six rounds; one surveyor flagged.",
                            }
                        ],
                    }
                ]
            }
        ),
        content_type="application/json",
    )
    assert r.status_code == 200, r.content
    entry = Entry.objects.get(act__storyboard=board)
    assert (entry.title, entry.blurb) == (
        "Survey quality review",
        "Six rounds; one surveyor flagged.",
    )
    card = r.json()["acts"][0]["entries"][0]
    assert card["title"] == "Survey quality review"
    assert card["lede"] == "Six rounds; one surveyor flagged."


def test_an_anonymous_reader_is_told_which_layout_to_render(board):
    board.layout = Storyboard.LAYOUT_REEL
    board.save()
    token = board.ensure_share_token()
    r = Client().get(f"/api/storyboards/ecf-supply?t={token}")
    assert r.status_code == 200
    assert r.json()["layout"] == "reel"


def test_notes_never_include_another_tenants_feedback_on_the_same_slug(member, board):
    """Narrative slugs are not unique across workspaces, so the board's notes
    matched another tenant's feedback whose target_ref happened to collide."""
    from apps.feedback.models import Feedback
    from apps.workspaces.testing import a_workspace

    other = a_workspace("notes-other-ws")
    Feedback.objects.create(target_kind="storyboard", target_ref=board.slug,
                            workspace=other, body="Someone else's note.")
    Feedback.objects.create(target_kind="storyboard", target_ref=board.slug,
                            workspace=board.workspace, body="Ours.")
    items = member.get(f"/api/storyboards/{board.slug}/notes").json()["items"]
    assert [i["body"] for i in items] == ["Ours."]


def test_a_board_is_read_at_its_own_workspace_only(member, board, ws):
    """The page is `/w/<ws>/storyboard/<slug>` and passes `ws`:
    a board in another workspace is not at that address. Slugs are unique per
    workspace, so `ws` also picks WHICH board a shared slug means."""
    assert member.get(f"/api/storyboards/{board.slug}?ws={ws.slug}").status_code == 200
    assert member.get(f"/api/storyboards/{board.slug}?ws=elsewhere").status_code == 404
    narrative = f"/api/storyboards/{board.slug}/narratives/verified-monitoring"
    assert member.get(f"{narrative}?ws=elsewhere").status_code == 404
