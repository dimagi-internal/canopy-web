"""The review page is retired: every narrative review lives on a storyboard.

Covers the auto-board on create, the old page's redirect (with and without the
review's token), a gate row ruling resolving the review with the response_json
the DDD reader expects, the round close doing the same, and the backfill's
idempotency."""
from __future__ import annotations

import io
import json

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client

from apps.agents.models import Agent, AgentProject
from apps.feedback.models import Feedback
from apps.reviews.models import ReviewRequest
from apps.storyboards import decisions as decision_rows
from apps.storyboards import review_gate, rounds, services
from apps.storyboards.models import Act, Entry, Storyboard, StoryboardDecision
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

NARRATION = [
    {"scene": 1, "id": "open-the-ledger", "title": "Open the ledger", "text": "Amina opens the ledger.",
     "features": [{"id": "f1", "description": "Ledger list", "verify": "rows show"}]},
    {"scene": 2, "id": "send-the-order", "title": "Send the order", "text": "She sends the order.",
     "features": []},
]


def _request_json(slug="supply-phones-every-adult", run_id="supply-phones-every-adult-2026-10-15-001"):
    return {
        "run_id": run_id,
        "narrative_slug": slug,
        "gate": "concept_change",
        "narration": NARRATION,
        "build_order": ["send-the-order", "open-the-ledger"],
        "decisions": [{
            "id": "narrative-verdict",
            "prompt": "Approve this narrative as the build plan, or send it back to re-draft?",
            "options": ["approve", "redraft"],
            "recommended": "approve",
            "class": "concept_change",
        }],
    }


@built_once
def world():
    jj = User.objects.create_user("jj", "jj@dimagi.com", "pw", first_name="Jonathan")
    viewer = User.objects.create_user("lily", "lily@dimagi.com", "pw", first_name="Lily")
    outsider = User.objects.create_user("out", "out@example.org", "pw")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj)
    other = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=outsider)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=viewer, role=WorkspaceMembership.VIEWER)
    WorkspaceMembership.objects.create(workspace=other, user=outsider, role=WorkspaceMembership.OWNER)
    clients = {}
    for name, u in (("owner", jj), ("viewer", viewer), ("outsider", outsider)):
        c = Client()
        c.force_login(u)
        clients[name] = c
    return {"ws": ws, "jj": jj, **clients}


def _create(world, **kw):
    resp = world["owner"].post(
        "/api/w/connect/reviews/", {"request_json": _request_json(**kw), "visibility": "link"},
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content
    return ReviewRequest.objects.get(pk=resp.json()["id"])


# ------------------------------------------------------------- auto-board


def test_create_makes_a_one_narrative_board_with_the_gate_row(world):
    review = _create(world)
    board = Storyboard.objects.get(workspace_id="connect")
    assert board.slug == "supply-phones-every-adult"
    assert board.capability == Storyboard.CAP_COMMENT
    assert board.title == "Supply Phones Every Adult"
    assert list(Entry.objects.filter(act__storyboard=board).values_list("narrative_slug", flat=True)) == [
        "supply-phones-every-adult"]
    row = board.decisions.get()
    assert row.review_id == review.pk
    assert row.options == ["approve", "redraft"] and row.recommended == "approve"
    assert row.question.startswith("Approve this narrative")
    assert row.scope == "supply-phones-every-adult"


def test_create_reuses_a_board_that_already_carries_the_narrative(world):
    board = Storyboard.objects.create(slug="connect-supply-rutf", title="RUTF", workspace=world["ws"])
    act = Act.objects.create(storyboard=board, title="A", position=0)
    Entry.objects.create(act=act, narrative_slug="supply-rutf-stock-at-scale", position=0)
    _create(world, slug="supply-rutf-stock-at-scale", run_id="supply-rutf-stock-at-scale-2026-10-14-001")
    assert Storyboard.objects.count() == 1
    assert board.decisions.filter(review__isnull=False).count() == 1


def test_a_new_version_replaces_the_unruled_gate_row(world):
    first = _create(world)
    second = _create(world)
    board = Storyboard.objects.get()
    assert list(board.decisions.values_list("review_id", flat=True)) == [second.pk]
    assert first.pk != second.pk


def _gap_gate(world, run_id="supply-phones-every-adult-2026-10-15-001"):
    rj = _request_json(run_id=run_id)
    rj["decisions"] = [{"id": "gap-ledger-export", "prompt": "Build the ledger export now, or defer it?",
                        "options": ["build", "defer"], "recommended": "build"}]
    resp = world["owner"].post("/api/w/connect/reviews/", {"request_json": rj, "visibility": "link"},
                               content_type="application/json")
    assert resp.status_code == 201, resp.content
    return ReviewRequest.objects.get(pk=resp.json()["id"])


def test_a_gap_gate_in_the_same_run_keeps_the_open_narrative_review_row(world):
    # The gap gate must not hide the narrative review's question.
    narrative = _create(world)
    gaps = _gap_gate(world)
    board = Storyboard.objects.get()
    assert set(board.decisions.values_list("review_id", flat=True)) == {narrative.pk, gaps.pk}
    # Ruling the narrative row still resolves the narrative review, and the gap row stays.
    row = board.decisions.get(review=narrative)
    resp = world["owner"].post(f"/api/w/connect/storyboards/{board.slug}/decisions/{row.key}/edit",
                               {"action": "confirm"}, content_type="application/json")
    assert resp.status_code == 200, resp.content
    narrative.refresh_from_db()
    gaps.refresh_from_db()
    assert (narrative.status, gaps.status) == ("resolved", "pending")
    assert board.decisions.filter(review=gaps).exists()


def test_a_gap_gate_from_another_run_still_replaces_an_abandoned_review(world):
    _create(world, run_id="supply-phones-every-adult-2026-10-14-001")
    gaps = _gap_gate(world)
    board = Storyboard.objects.get()
    assert list(board.decisions.values_list("review_id", flat=True)) == [gaps.pk]


def test_findings_review_gets_no_board(world):
    resp = world["owner"].post(
        "/api/w/connect/reviews/",
        {"request_json": {"run_id": "x-2026-10-01-001", "gate": "product_findings", "clusters": []},
         "visibility": "link"},
        content_type="application/json",
    )
    assert resp.status_code == 201
    assert not Storyboard.objects.exists()


def test_a_publish_neither_drops_nor_trips_on_a_gate_row(world):
    _create(world)
    board = Storyboard.objects.get()
    row = board.decisions.get()
    world["owner"].post(f"/api/w/connect/storyboards/{board.slug}/decisions/{row.key}/edit",
                        {"action": "pick", "value": "redraft"}, content_type="application/json")
    resp = world["owner"].patch(
        f"/api/w/connect/storyboards/{board.slug}",
        {"decisions": [{"id": "who-is-it-for", "question": "Who?", "options": ["funders"],
                        "recommended": "funders"}]},
        content_type="application/json",
    )
    assert resp.status_code == 200, resp.content
    assert board.decisions.filter(key=row.key).exists()
    assert board.decisions.filter(key="who-is-it-for").exists()


# ------------------------------------------------------------- the old link


def test_old_link_with_the_review_token_lands_on_the_board_with_its_token(world):
    review = _create(world)
    resp = Client().get(f"/w/connect/review/{review.pk}/?t={review.share_token}")
    assert resp.status_code == 302
    board = Storyboard.objects.get()
    assert board.share_token
    assert resp["Location"] == (
        f"/w/connect/storyboard/{board.slug}?t={board.share_token}#entry-supply-phones-every-adult")
    # …and that token really opens the board to a signed-out reader.
    assert Client().get(f"/api/storyboards/{board.slug}?ws=connect&t={board.share_token}").status_code == 200


def test_old_link_with_a_wrong_token_hands_out_no_board_token(world):
    review = _create(world)
    resp = Client().get(f"/w/connect/review/{review.pk}/?t=not-the-token")
    assert resp.status_code == 302
    assert resp["Location"].startswith("/accounts/")
    assert "storyboard" not in resp["Location"].split("next=")[0]
    resp = world["outsider"].get(f"/w/connect/review/{review.pk}/?t=not-the-token")
    assert resp.status_code == 404


def test_old_link_without_a_token_takes_a_member_to_the_board_tokenless(world):
    review = _create(world)
    resp = world["viewer"].get(f"/w/connect/review/{review.pk}/")
    assert resp.status_code == 302
    assert resp["Location"] == "/w/connect/storyboard/supply-phones-every-adult#entry-supply-phones-every-adult"
    assert "t=" not in resp["Location"]


def test_old_link_without_a_token_sends_a_stranger_to_sign_in(world):
    review = _create(world)
    resp = Client().get(f"/w/connect/review/{review.pk}")
    assert resp.status_code == 302 and resp["Location"].startswith("/accounts/login/")
    assert world["outsider"].get(f"/w/connect/review/{review.pk}/").status_code == 404


def test_old_link_in_the_wrong_workspace_404s(world):
    review = _create(world)
    assert Client().get(f"/w/elsewhere/review/{review.pk}/?t={review.share_token}").status_code == 404


def test_old_link_makes_the_board_when_the_review_predates_it(world):
    review = ReviewRequest.objects.create(
        run_id="supply-test-kits-2026-09-24-001", narrative_slug="supply-test-kits", gate="concept_change",
        request_json=_request_json("supply-test-kits"), visibility="link", workspace=world["ws"],
    )
    token = review.ensure_share_token()
    resp = Client().get(f"/w/connect/review/{review.pk}/?t={token}")
    assert resp.status_code == 302 and "/storyboard/supply-test-kits?t=" in resp["Location"]


def test_destination_api_matches_the_redirect(world):
    review = _create(world)
    body = Client().get(f"/api/reviews/{review.pk}/destination?t={review.share_token}").json()
    board = Storyboard.objects.get()
    assert body["url"] == f"/w/connect/storyboard/{board.slug}?t={board.share_token}#entry-supply-phones-every-adult"
    assert Client().get(f"/api/reviews/{review.pk}/destination").status_code == 404
    assert world["viewer"].get(f"/api/reviews/{review.pk}/destination").json()["url"].endswith(
        "storyboard/supply-phones-every-adult#entry-supply-phones-every-adult")


# ------------------------------------------------------------- ruling resolves


def _expected_response(value, note=""):
    return {
        "decisions": {"narrative-verdict": value},
        "edited_scenes": [
            {"id": "open-the-ledger", "title": "Open the ledger", "narration": "Amina opens the ledger.",
             "deleted": False, "features": [{"id": "f1", "description": "Ledger list", "verify": "rows show",
                                             "feedback": ""}], "feedback": ""},
            {"id": "send-the-order", "title": "Send the order", "narration": "She sends the order.",
             "deleted": False, "features": [], "feedback": ""},
        ],
        "overall_feedback": note,
        "build_order": ["send-the-order", "open-the-ledger"],
    }


def test_a_member_ruling_the_gate_row_resolves_the_review(world):
    review = _create(world)
    board = Storyboard.objects.get()
    row = board.decisions.get()
    resp = world["owner"].post(f"/api/w/connect/storyboards/{board.slug}/decisions/{row.key}/edit",
                               {"action": "confirm"}, content_type="application/json")
    assert resp.status_code == 200, resp.content
    review.refresh_from_db()
    assert review.status == "resolved" and review.resolved_at is not None
    rj = review.response_json
    via = rj.pop("resolved_via")
    assert via == {"storyboard": board.slug, "decided_by": ["Jonathan"]}
    assert rj == _expected_response("approve")
    # What the DDD poller reads: status resolved, then response_json.decisions.
    polled = world["owner"].get(f"/api/reviews/{review.pk}/").json()
    assert polled["status"] == "resolved"
    assert polled["response_json"]["decisions"] == {"narrative-verdict": "approve"}


def test_redraft_with_reasoning_carries_it_as_overall_feedback(world):
    review = _create(world)
    board = Storyboard.objects.get()
    row = board.decisions.get()
    world["owner"].post(f"/api/w/connect/storyboards/{board.slug}/decisions/{row.key}/edit",
                        {"action": "pick", "value": "redraft", "reasoning": "Scene two is thin."},
                        content_type="application/json")
    review.refresh_from_db()
    review.response_json.pop("resolved_via")
    assert review.response_json == _expected_response("redraft", "Scene two is thin.")


def test_a_viewer_cannot_rule_a_gate_row(world):
    review = _create(world)
    board = Storyboard.objects.get()
    row = board.decisions.get()
    resp = world["viewer"].post(f"/api/w/connect/storyboards/{board.slug}/decisions/{row.key}/edit",
                                {"action": "confirm"}, content_type="application/json")
    assert resp.status_code == 403
    review.refresh_from_db()
    assert review.status == "pending"


def test_a_round_close_with_the_gate_ruled_resolves_the_review(world):
    review = _create(world)
    agent = Agent.objects.create(slug="ace", name="ACE", workspace=world["ws"], owner=world["jj"],
                                 user=world["jj"])
    board = Storyboard.objects.get()
    board.agent_project = AgentProject.objects.create(agent=agent, ext_id="P1", name="Phones")
    board.capability = Storyboard.CAP_SUGGEST
    board.save()
    row = board.decisions.get()
    assert world["owner"].post(f"/api/w/connect/storyboards/{board.slug}/rounds").status_code == 200
    staged = world["owner"].post(f"/api/w/connect/storyboards/{board.slug}/decisions/{row.key}/edit",
                                 {"action": "pick", "value": "redraft"}, content_type="application/json")
    assert staged.status_code == 200
    review.refresh_from_db()
    assert review.status == "pending"  # staged, not applied
    closed = world["owner"].post(f"/api/w/connect/storyboards/{board.slug}/rounds/1/close",
                                 {"close_note": ""}, content_type="application/json")
    assert closed.status_code == 200, closed.content
    review.refresh_from_db()
    assert review.status == "resolved"
    assert review.response_json["decisions"] == {"narrative-verdict": "redraft"}


def test_submitting_through_the_api_rules_the_gate_row(world):
    review = _create(world)
    resp = world["owner"].post(f"/api/reviews/{review.pk}/submit/",
                               {"response_json": {"decisions": {"narrative-verdict": "approve"}}},
                               content_type="application/json")
    assert resp.status_code == 200
    row = StoryboardDecision.objects.get(review=review)
    assert row.status == "human-decided" and row.confirmed


def test_suggestion_still_lands_in_the_board_pool(world):
    review = _create(world)
    resp = Client().post(
        f"/api/reviews/{review.pk}/suggest/?t={review.share_token}",
        {"response_json": {"overall_feedback": "Name the phone model."}, "name": "Beth"},
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert Feedback.objects.filter(target_ref="supply-phones-every-adult", body="Name the phone model.").exists()


# ------------------------------------------------------------- backfill


def test_backfill_is_idempotent_and_skips_boarded_narratives(world):
    rutf = Storyboard.objects.create(slug="connect-supply-rutf", title="RUTF", workspace=world["ws"])
    act = Act.objects.create(storyboard=rutf, title="A", position=0)
    Entry.objects.create(act=act, narrative_slug="supply-rutf-stock-at-scale", position=0)
    for slug, version in (("supply-phones-every-adult", 1), ("supply-phones-every-adult", 2),
                          ("supply-rutf-stock-at-scale", 1)):
        ReviewRequest.objects.create(
            run_id=f"{slug}-2026-10-15-00{version}", narrative_slug=slug, version=version,
            gate="concept_change", request_json=_request_json(slug), visibility="link", workspace=world["ws"],
        )
    ReviewRequest.objects.create(run_id="done-2026-10-01-001", narrative_slug="done", gate="concept_change",
                                 status="resolved", request_json=_request_json("done"), workspace=world["ws"])

    call_command("backfill_review_storyboards", "--workspace", "connect", stdout=io.StringIO())
    assert set(Storyboard.objects.values_list("slug", flat=True)) == {
        "connect-supply-rutf", "supply-phones-every-adult"}
    phones = Storyboard.objects.get(slug="supply-phones-every-adult")
    newest = ReviewRequest.objects.get(narrative_slug="supply-phones-every-adult", version=2)
    assert list(phones.decisions.values_list("review_id", flat=True)) == [newest.pk]
    assert rutf.decisions.count() == 1
    before = list(StoryboardDecision.objects.order_by("pk").values_list("pk", "key"))

    out = io.StringIO()
    call_command("backfill_review_storyboards", "--workspace", "connect", stdout=out)
    assert Storyboard.objects.count() == 2
    assert list(StoryboardDecision.objects.order_by("pk").values_list("pk", "key")) == before
    assert "0 created" in out.getvalue()
    assert ReviewRequest.objects.filter(status="pending").count() == 3


def test_gate_key_is_a_valid_row_id():
    review = ReviewRequest(run_id="r", gate="concept_change", request_json={})
    key = review_gate.gate_key(review, "narrative_verdict")
    assert key.startswith("gate-") and "_" not in key


# ------------------------------------------------- the review's open questions


def _ask(world, **stored):
    """A story review stored with ``stored`` beside the story; its board's decisions as the owner reads them."""
    rj = {**_request_json(), "narrative": "Amina orders supplies.", **stored}
    resp = world["owner"].post("/api/w/connect/reviews/", {"request_json": rj, "visibility": "link"},
                               content_type="application/json")
    assert resp.status_code == 201, resp.content
    return _decisions(world["owner"])


def _decisions(client, token=""):
    resp = client.get(f"/api/storyboards/supply-phones-every-adult{token}", {"ws": "connect"} if not token else {})
    assert resp.status_code == 200, resp.content
    return resp.json()["decisions"]


def _above_the_gate(rows):
    at = next(i for i, d in enumerate(rows) if d["question"].startswith("Approve this narrative"))
    return [(d["plain_question"], d["value"]) for d in rows[:at]]


GAPS = {"why_brief": {"problem": "Ordering is slow.", "spine": [], "gaps": [
    {"id": "G1", "type": "DECISION", "detail": "Should the ledger carry the partner's name?",
     "proposed_action": "Keep the neutral name until the partner agrees to be named on screen in this story."},
    {"id": "G2", "type": "RESEARCH", "detail": "Nobody has confirmed the wording.", "proposed_action": ""},
    {"id": "G3", "detail": "Settled last week.", "proposed_action": "None.", "resolved": "2026-10-01"},
]}}


def test_the_questions_sent_with_a_story_stand_above_its_approve_button(world):
    rows = _ask(world, **GAPS, open_questions=["Which cut first?"])
    assert _above_the_gate(rows) == [
        ("Which cut first?", ""),
        ("Should the ledger carry the partner's name?",
         "Keep the neutral name until the partner agrees to be named on screen in this story."),
        ("Nobody has confirmed the wording.", ""),
    ]
    # They ask, so they sit in the same open group as the gate; they are not rows a person rules.
    assert all(d["review_ask"] and not d["editable"] for d in rows[:3])
    assert len(rows) == 4


SHAPES = [
    ("Which cut first?", [("Which cut first?", "")]),
    ({"question": "Which cut first?", "recommended": "The long one"}, [("Which cut first?", "The long one")]),
    ([{"prompt": "Which cut first?", "recommendation": "The long one"}], [("Which cut first?", "The long one")]),
    ([{"id": "q1", "text": "Which?", "options": ["Long", "Short"], "default": "Long"}],
     [("Which? Options: Long; Short.", "Long")]),
    ({"q1": {"question": "Which cut first?"}, "q2": {"question": "Who films?", "proposed_action": "Us"}},
     [("Which cut first?", ""), ("Who films?", "Us")]),
    ({"now": ["Which cut first?"], "later": []}, [("Which cut first?", "")]),
    # Plain sentences by id may as well be one question's fields: together, and nothing lost.
    ({"q1": "Which cut first?", "q2": "Who films?"}, [("q1: Which cut first?; q2: Who films?", "")]),
    # Words of a field nobody told the page about stay beside their question.
    ([{"question": "Which cut?", "my_recommendation": "Long"}], [("Which cut? (my recommendation: Long)", "")]),
    ([{"question": "Which cut?", "suggested_answer": {"cut": "Long", "why": ["new", "clear"]}}],
     [("Which cut? (suggested answer: cut: Long; why: new; clear)", "")]),
    ({"q": "Which cut?", "suggestion": "Long"}, [("Which cut? (suggestion: Long)", "")]),
    ([{"title": "Cuts", "question": "Which cut?", "default": "Short", "recommended": "Long", "blocking": False}],
     [("Which cut? (blocking: no; default: Short; title: Cuts)", "Long")]),
    # A recommendation in any shape.
    ([{"question": "Which cut?", "recommended": ["Long", "Short"]}], [("Which cut?", "Long; Short")]),
    ([{"question": "Which cut?", "recommended": {"value": "Long"}}], [("Which cut?", "value: Long")]),
    ([{"question": "Film it?", "recommended": True}], [("Film it?", "yes")]),
    ({"question": ["Which cut?"], "recommended": ["Long"]}, [("Which cut?", "Long")]),
    ([{"recommended": "Long"}], [("recommended: Long", "")]),
    ([{"question": "Which?", "options": [{"label": "Long"}, {"label": "Short"}]}],
     [("Which? Options: label: Long; label: Short.", "")]),
    # The same words with another recommendation are not a repeat.
    ([{"question": "Same?", "recommended": "a"}, {"question": "Same?", "recommended": "b"}],
     [("Same?", "a"), ("Same?", "b")]),
    ([{"topic": "Cuts", "note": "Two are old"}], [("note: Two are old; topic: Cuts", "")]),
    ([["Which cut first?"], 7, None, "", {}, True], [("Which cut first?", ""), ("7", "")]),
    (["Same?", "Same?"], [("Same?", "")]),
    ([f"Two questions that begin with the very same sixty characters and then differ: {x}?" for x in "ab"],
     [(f"Two questions that begin with the very same sixty characters and then differ: {x}?", "") for x in "ab"]),
    (json.loads("[" * 400 + '"deep?"' + "]" * 400), []),
    (None, []),
]


@pytest.mark.parametrize(("stored", "shown"), SHAPES)
def test_every_shape_of_stored_question_is_shown(world, stored, shown):
    assert _above_the_gate(_ask(world, open_questions=stored)) == shown


@pytest.mark.parametrize(("resolved", "open_"), [
    ("no", True), ("No", True), ("not yet", True), ("false", True), (False, True), ("", True), (None, True),
    (True, False), ("yes", False), ("2026-10-01", False), ("Kept the neutral name.", False),
    ("Nothing left to do: the partner agreed.", False)])
def test_a_gap_is_left_out_only_when_it_says_it_is_closed(world, resolved, open_):
    gap = {"id": "G1", "type": "DECISION", "claim_ref": "c1", "detail": "Which name?", "resolved": resolved}
    shown = _above_the_gate(_ask(world, why_brief={"gaps": [gap]}))
    assert [q.startswith("Which name?") for q, _ in shown] == ([True] if open_ else [])
    assert not any("DECISION" in q or "c1" in q for q, _ in shown)     # the loop's own labels


def test_one_question_asked_by_two_reviews_keeps_both_recommendations(world):
    _ask(world, open_questions=[{"question": "Which cut?", "recommended": "Long"}])
    rj = {**_request_json(), "open_questions": [{"question": "Which cut?", "recommended": "Short"}], "decisions": [
        {"id": "gap-export", "prompt": "Build the export now?", "options": ["build", "defer"], "recommended": "build"}]}
    world["owner"].post("/api/w/connect/reviews/", {"request_json": rj, "visibility": "link"},
                        content_type="application/json")
    assert {("Which cut?", "Long"), ("Which cut?", "Short")} <= set(_above_the_gate(_decisions(world["owner"])))


@pytest.mark.parametrize("why_brief", [
    None, [], "text", "[1]", "[" * 99999, {"gaps": None}, {"gaps": "one"}, {"gaps": [None, 3, {}]},
])
def test_a_malformed_why_brief_never_breaks_the_page(world, why_brief):
    assert len(_ask(world, why_brief=why_brief)) in (1, 2)


def test_a_decision_the_gate_cannot_carry_is_shown_as_a_question(world):
    gate = _request_json()["decisions"]
    long = {"id": "name", "prompt": "Which name?", "recommended": "Neutral",
            "options": ["Neutral", "The partner's own name on every single screen we film"]}
    rows = _ask(world, decisions=[*gate, long, {"prompt": "No id here?"}])
    assert [q.split(" Options")[0] for q, _ in _above_the_gate(rows)] == ["Which name?", "No id here?"]


def _decisions_before(board, **_):
    """`services.board_decisions` as it was before members were shown a review's open questions: what a link shows."""
    pending = rounds.pending_by_key(rounds.current(board))
    stored = [decision_rows.serialize(d, pending=pending.get(d.key)) for d in board.decisions.all()]
    taken, read_only = {d["id"] for d in stored}, []
    for raw in services._narrative_caveat_rows(board):
        if raw["id"] not in taken:
            taken.add(raw["id"])
            clean = decision_rows.validate(raw, stored=False)
            read_only.append(decision_rows.serialize(
                StoryboardDecision(storyboard=board, key=clean.pop("id"), **clean), editable=False))
    return stored + read_only


_SAME = "Two questions that begin with the very same sixty characters and then differ: "


@pytest.mark.parametrize("stored", [
    *({"open_questions": questions} for questions, _ in SHAPES),
    {**GAPS, "open_questions": ["Which cut first?"]},
    {"open_questions": [{"question": "Which cut?", "recommended": "SECRET", "internal_note": "SECRET"}, "Who films?"]},
    {"open_questions": [_SAME + "a?", _SAME + "b?"], "assumptions": ["Which cut first?"]},
    {"decisions": [*_request_json()["decisions"],
                   {"prompt": "No id?", "recommended": "SECRET", "reasoning": "SECRET"}]},
    {"why_brief": {"open_questions": ["SECRET?"]}},
    {"why_brief": json.dumps({"gaps": [{"detail": "SECRET?"}]})},
    {"narration": [{**NARRATION[0], "open_questions": ["SECRET?"]}]},
])
@pytest.mark.parametrize("approved", [False, True])
def test_someone_with_only_the_link_gets_the_very_answer_they_got_before(world, monkeypatch, stored, approved):
    _ask(world, **stored)
    board = Storyboard.objects.get()
    if approved:
        ReviewRequest.objects.update(status=ReviewRequest.STATUS_RESOLVED)
    url = f"/api/storyboards/{board.slug}?t={board.ensure_share_token()}"
    now = [client.get(url).json() for client in (Client(), world["outsider"])]
    monkeypatch.setattr(services, "board_decisions", _decisions_before)
    assert now == [client.get(url).json() for client in (Client(), world["outsider"])]
    assert "SECRET" not in json.dumps(now)


def test_every_member_sees_them(world):
    _ask(world, **GAPS, open_questions=["Which cut first?"])
    assert len(_decisions(world["viewer"])) == 4


@pytest.mark.parametrize("where", ["open_questions", "gaps", "decisions"])
@pytest.mark.parametrize(("says", "open_"), [
    ({"resolved": True}, False), ({"resolved": "yes"}, False), ({"resolved": "2026-10-01"}, False),
    ({"status": "closed"}, False), ({"status": "Resolved"}, False), ({"status": "done"}, False),
    ({"closed": True}, False), ({"resolved_at": "2026-10-01T09:00:00Z"}, False),
    ({"resolved_at": "2026-10-01", "resolved_by": "Lily"}, False),
    ({"resolved": False}, True), ({"closed": False}, True), ({"resolved_at": None}, True), ({"resolved_at": ""}, True),
    ({"status": "open"}, True), ({"status": "in progress"}, True), ({"status": "almost done"}, True),
    ({"status": ["done"]}, True), ({"resolved": True, "status": "reopened"}, True),
    ({"resolved": False, "status": "closed"}, True), ({}, True),
])
def test_a_point_that_says_it_is_closed_is_not_asked(world, where, says, open_):
    point = {"question": "Which cut?", **says}
    stored = {"open_questions": {"open_questions": [point]}, "gaps": {"why_brief": {"gaps": [point]}},
              "decisions": {"decisions": [*_request_json()["decisions"], point]}}[where]
    shown = [q.startswith("Which cut?") for q, _ in _above_the_gate(_ask(world, **stored))]
    assert shown == ([True] if open_ else [])


def test_a_question_whose_answer_is_unclear_stays_with_the_words(world):
    point = {"question": "Which cut?", "resolved": "Partly: the partner has not answered"}
    assert _above_the_gate(_ask(world, open_questions=[point])) == [
        ("Which cut? (resolved: Partly: the partner has not answered)", "")]


@pytest.mark.parametrize("stored", [
    {"why_brief": {"open_questions": ["Which cut?"]}},
    {"why_brief": json.dumps({"gaps": [{"detail": "Which cut?"}]})},
    {"narration": [{**NARRATION[0], "open_questions": [{"question": "Which cut?"}]}, NARRATION[1]]},
])
def test_questions_kept_in_the_brief_or_in_a_scene_are_asked_too(world, stored):
    assert _above_the_gate(_ask(world, **stored)) == [("Which cut?", "")]


def test_each_waiting_review_brings_its_own_questions(world):
    _ask(world, **GAPS)
    rj = _request_json()
    rj["decisions"] = [{"id": "gap-export", "prompt": "Build the export now?", "options": ["build", "defer"],
                        "recommended": "build"}]
    rj["open_questions"] = ["Who pays for it?"]
    resp = world["owner"].post("/api/w/connect/reviews/", {"request_json": rj, "visibility": "link"},
                               content_type="application/json")
    assert resp.status_code == 201, resp.content
    asked = [q for q, _ in _above_the_gate(_decisions(world["owner"]))]
    assert "Who pays for it?" in asked and "Nobody has confirmed the wording." in asked


def test_the_questions_stay_readable_once_the_story_is_approved(world):
    rows = _ask(world, **GAPS)
    resp = world["owner"].post(f"/api/w/connect/storyboards/supply-phones-every-adult/decisions/{rows[-1]['id']}/edit",
                               {"action": "confirm"}, content_type="application/json")
    assert resp.status_code == 200, resp.content
    assert ReviewRequest.objects.get().status == "resolved"
    after = _decisions(world["owner"])
    assert [d["question"] for d in after if d["review_ask"]] == [rows[-1]["question"]]  # nothing asks any more
    assert len(after) == 3


def test_a_question_that_begins_like_another_reviews_is_not_lost(world):
    same = "Two questions that begin with the very same sixty characters and then differ: "
    _ask(world, open_questions=[same + "a?"])
    rj = {**_request_json(), "open_questions": [same + "b?"], "decisions": [
        {"id": "gap-export", "prompt": "Build the export now?", "options": ["build", "defer"], "recommended": "build"}]}
    world["owner"].post("/api/w/connect/reviews/", {"request_json": rj, "visibility": "link"},
                        content_type="application/json")
    asked = [q for q, _ in _above_the_gate(_decisions(world["owner"]))]
    assert {same + "a?", same + "b?"} <= set(asked)
