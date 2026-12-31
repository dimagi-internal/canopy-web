"""A project's Updates show the newest draft only (`findings.current`): the older open ones are replaced, never deleted,
and nothing anybody took up, posted or let go is touched."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.agents.models import Agent, AgentProject
from apps.brain import associate, cascade, context, emit, findings, runs, scorecard, sources
from apps.brain.models import BrainOutput, BrainRun
from apps.canopy_sessions.models import Message, Session
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.brain_world import agree, aim, brain_world, capability, member, read_page, user

pytestmark = pytest.mark.django_db
NOW = timezone.now()


def _project(w, handle):
    return AgentProject.objects.create(workspace=w["ws"], name=handle, handle=handle, status=AgentProject.ACTIVE,
                                       owner_user=w["owner"])


@pytest.fixture()
def w():
    out = brain_world()
    out["project"] = _project(out, "supply")
    op = Agent.objects.create(slug="eva", name="Eva", owner=out["owner"], workspace=out["ws"], user=user("eva_login"))
    member(op.user, out["ws"])
    out["proj"].operators.set([op])
    out["proj"].registered_by, out["proj"].output_kinds = out["owner"], ["update_draft", "task"]
    out["proj"].save()
    return out


def _draft(w, title, days, *, seen=None, **kw):
    """A draft made `days` ago (and last refreshed `seen` days ago)."""
    at = NOW - dt.timedelta(days=days)
    out = BrainOutput.objects.create(**({
        "capability": w["proj"], "kind": "update_draft", "workspace": w["ws"], "subject_type": "project",
        "subject": str(w["project"].pk), "title": title, "key": title, "body": {"summary": title}} | kw))
    BrainOutput.objects.filter(pk=out.pk).update(
        created_at=at, last_seen_at=at if seen is None else NOW - dt.timedelta(days=seen))
    out.refresh_from_db()
    return out


def _set(w, out, status, who="owner"):
    r = _as(w[who]).post(f"/api/w/acme/brain/outputs/{out.pk}/status", {"status": status}, content_type="application/json")
    assert r.status_code == 200, r.text
    return r.json()


def _shown(w, who="alice", **query):
    r = _as(w[who]).get("/api/w/acme/brain/outputs/", {"project": "acme/supply", "status": "live"} | query)
    assert r.status_code == 200, r.text
    return sorted(o["title"] for o in r.json())


def test_of_many_open_drafts_only_the_newest_is_listed_and_the_rest_stay_readable(w):
    old = [_draft(w, f"week {n}", days=20 - n) for n in range(11)]
    assert _shown(w) == _shown(w, status="open") == _shown(w, status="") == ["week 10"]
    for o in old:
        got = _as(w["alice"]).get(f"/api/w/acme/brain/outputs/{o.pk}").json()
        assert (got["title"], got["status"], got["body"]["summary"]) == (o.title, "open", o.title)
    assert BrainOutput.objects.filter(status="open", state="active", merged_into=None).count() == 11


def test_the_list_of_what_to_look_at_again_has_the_newest_only(w):
    _draft(w, "old", days=40)
    _draft(w, "new", days=35)
    assert _shown(w, status="recheck") == ["new"]                    # due for another look: only the one shown


def test_the_graph_and_the_levels_have_the_newest_only(w):
    aim(w["proj"], w["ws"], w["project"])
    _draft(w, "old", days=4)
    _draft(w, "new", days=2)
    graph = _as(w["owner"]).get("/api/workspaces/acme/graph").json()
    assert "new" in str(graph) and "'old'" not in str(graph)
    levels = _as(w["owner"]).get("/api/w/acme/brain/levels").json()
    assert "'update_draft': 1" in str(levels) and "'update_draft': 2" not in str(levels)


def test_the_scorecard_neither_counts_a_replaced_draft_nor_holds_it_against_its_learner(w):
    target = aim(w["proj"], w["ws"], w["project"])
    run = BrainRun.objects.create(capability=w["proj"], subject_type="project", subject=str(w["project"].pk),
                                       purpose="learn", target=target)
    for n in (3, 2, 1):
        _draft(w, f"d{n}", days=n, run=run)
    _set(w, _draft(w, "posted", days=5, run=run), "done")
    [row] = scorecard.scorecard(w["owner"], "acme", {"acme"}, as_person=True)["targets"]
    assert (row["open"], row["open_now"], row["faded_now"], row["dismissed"]) == (1, 1, 0, 0)
    assert row["precision"] in (None, 1.0)


@pytest.mark.parametrize("status", ["accepted", "done", "dismissed"])
def test_an_older_one_somebody_decided_on_is_not_touched(w, status):
    decided = _draft(w, "decided", days=9)
    _set(w, decided, status)
    _draft(w, "new", days=1)
    if status == "accepted":
        assert _shown(w) == ["decided", "new"]
    else:
        assert _shown(w) == ["new"] and _shown(w, status="closed") == ["decided"]


@pytest.mark.parametrize(("status", "live"), [("dismissed", []), ("done", []), ("accepted", ["new"])])
def test_deciding_on_the_newest_does_not_bring_the_older_ones_back(w, status, live):
    _draft(w, "old", days=9)
    new = _draft(w, "new", days=1)
    _set(w, new, status)
    assert _shown(w) == live
    _set(w, new, "open")                                             # Undo
    assert _shown(w) == ["new"]


def test_a_draft_made_after_the_dismissed_one_is_shown(w):
    _set(w, _draft(w, "let go", days=5), "dismissed")
    _draft(w, "next", days=1)
    assert _shown(w) == ["next"]


def test_newest_is_by_what_it_covers_so_an_older_one_brought_up_to_date_is_the_newest(w):
    _draft(w, "kept up to date", days=9, seen=0)
    _draft(w, "made later", days=3)
    assert _shown(w) == ["kept up to date"]


def test_a_dismissed_one_seen_again_since_does_not_hide_the_draft_made_after_it(w):
    gone = _draft(w, "let go", days=9)
    BrainOutput.objects.filter(pk=gone.pk).update(
        status="dismissed", status_at=NOW - dt.timedelta(days=8), last_seen_at=NOW)
    _draft(w, "new", days=3)
    assert _shown(w) == ["new"]


def test_saying_an_old_draft_still_holds_does_not_put_it_before_the_newest(w):
    old = _draft(w, "old", days=300)
    _draft(w, "new", days=1)
    _set(w, old, "open")
    assert _shown(w) == ["new"]


def test_two_made_at_the_same_moment_are_one_shown(w):
    _draft(w, "a", days=1)
    _draft(w, "b", days=1)
    assert _shown(w) == ["b"]


def test_one_merged_into_an_older_draft_does_not_hide_it(w):
    keep, dup = _draft(w, "keep", days=5), _draft(w, "dup", days=1)
    findings.merge(keep, dup, by=w["owner"])
    assert _shown(w) == ["keep"]


def test_only_drafts_of_the_same_project_learner_and_kind_replace_one_another(w):
    other = _project(w, "other")
    _draft(w, "mine", days=9)
    _draft(w, "another project's", days=1, subject=str(other.pk))
    _draft(w, "another learner's", days=2, capability=capability("proj2", "project"))
    for n in (1, 2):
        _draft(w, f"task {n}", days=n, kind="task")
        _draft(w, f"page {n}", days=n, kind="contributor_page")      # one a person: each its own
    assert _shown(w) == ["another learner's", "mine", "page 1", "page 2", "task 1", "task 2"]
    assert _shown(w, project="acme/other") == ["another project's"]


def test_when_the_newest_is_taken_back_the_one_before_it_is_shown_again(w):
    _draft(w, "older", days=5)
    _draft(w, "before", days=3)
    new = _draft(w, "new", days=1)
    cascade.withdraw(BrainOutput.objects.filter(pk=new.pk))
    assert _shown(w) == ["before"]


def test_when_one_let_go_is_taken_back_the_older_ones_stay_away(w):
    _draft(w, "older", days=5)
    new = _draft(w, "new", days=1)
    _set(w, new, "dismissed")
    cascade.withdraw(BrainOutput.objects.filter(pk=new.pk))
    assert _shown(w) == []


def test_a_person_who_may_not_read_the_drafts_learns_of_none_and_a_reader_is_not_told_of_others(w):
    old, new = _draft(w, "old", days=5), _draft(w, "new", days=1)
    [row] = _as(w["alice"]).get("/api/w/acme/brain/outputs/", {"project": "acme/supply"}).json()
    assert row["id"] == new.pk and str(old.pk) not in (str(row["merged_into"]), str(row["recurs_of"]))
    assert (row["took_in"], row["looks_like"], row["seen"]) == ([], [], 1)
    AgentProject.objects.filter(pk=w["project"].pk).update(learning_people_only=True)
    assert _as(w["alice"]).get("/api/w/acme/brain/outputs/").json() == []
    assert {_as(w["alice"]).get(f"/api/w/acme/brain/outputs/{o.pk}").status_code for o in (old, new)} == {404}
    assert _shown(w, who="owner") == ["new"]


def test_a_new_draft_replaces_the_last_one_mixes_nothing_and_the_learner_is_told_of_one(w):
    out = []
    for n in (1, 2):
        s = Session.objects.create(workspace=w["ws"], created_by=w["alice"], origin=Session.ORIGIN_WEB)
        Message.objects.create(session=s, role=Message.USER, turn_index=0, plaintext=f"done {n}",
                               author={"user_id": w["alice"].pk})
        agree(w["alice"], "project")
        src = sources.for_session(s)
        associate.put(src, w["project"], how="signals", tier="core")
        run = runs.start(w["proj"], subject=str(w["project"].pk), purpose="learn")
        read_page(run)
        out.append(emit.emit(run, kind="update_draft", title=f"week {n}", key=f"week-{n}", source_ids=[src.pk],
                             body={"summary": f"done {n}"}))
        if n == 1:
            BrainRun.objects.filter(pk=run.pk).update(state=BrainRun.DONE)
    old, new = (BrainOutput.objects.get(pk=o.pk) for o in out)
    assert _shown(w) == ["week 2"]
    assert (old.status, old.merged_into_id, old.seen, new.seen) == ("open", None, 1, 1)
    told = context.block(run)
    assert [f["id"] for f in told["open_findings"]] == [new.pk] and told["open_findings_total"] == 1
    assert told["dismissed_findings"] == []
