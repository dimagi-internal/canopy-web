"""Project learning: runs started by a project target's schedule and only for what is new, and the judge
that rules on weakly tied sessions (layer 3 of `associate`)."""
from __future__ import annotations

import contextlib
import datetime as dt

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone
from mcp.server.auth.middleware.auth_context import AuthenticatedUser, auth_context_var

from apps.agents.models import Agent, AgentProject, AgentTask
from apps.brain import associate, consent, emit, reading, registry, runs, sources, targets
from apps.brain.models import BrainCapability, BrainRun, BrainTarget, LearningConsent, SourceLink
from apps.canopy_sessions.models import Message, Session
from apps.harness import turn_agent_tokens
from apps.harness.models import AgentSchedule, Runner, Turn
from apps.harness.turn_close import close_turn
from apps.mcp.auth import CanopyPATVerifier
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.brain_world import aim, brain_world, fire, member, read_page, reads, user
from tests.fixtures.mcp_calls import call_tool as _call

pytestmark = pytest.mark.django_db


def _chat(w, who, title, *lines):
    s = Session.objects.create(workspace=w["ws"], created_by=who, origin=Session.ORIGIN_WEB, title=title)
    for i, text in enumerate(lines):
        Message.objects.create(session=s, role=Message.USER, turn_index=i, plaintext=text, author={"user_id": who.pk})
    sources.for_session(s)
    return s


@pytest.fixture()
def w(settings):
    settings.MCP_WRITE_LIMIT = 10_000
    out = brain_world()
    out.pop("session").delete()
    root = user("root")
    root.is_superuser = True
    root.save()
    member(root, out["ws"])
    op = Agent.objects.create(slug="eva", name="Eva", owner=out["owner"], workspace=out["ws"], user=user("eva_login"))
    member(op.user, out["ws"])
    out.update(root=root, operator=op)
    out["box"] = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, owner=out["owner"], workspace=out["ws"],
                                       last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    out["project"] = AgentProject.objects.create(agent=op, ext_id="P1", name="Supply", handle="supply",
                                                 status=AgentProject.ACTIVE, outcome="Tenders run end to end")
    registry.update(out["proj"], operators=[op], output_kinds=["idea"], entry="/canopy:brain-learn", enabled=True,
                    by=root)
    out["target"] = aim(out["proj"], out["ws"], out["project"])
    for u in (out["alice"], out["bob"]):
        LearningConsent.objects.create(user=u, classes=["project"])
    return out


def _link(w, s, project=None, tier="core"):
    associate.put(sources.for_session(s), project or w["project"], how="signals", tier=tier)


def _end(run, status=Turn.DONE):
    turn = Turn.objects.get(chat_session=run.session)
    close_turn(turn, status, from_states=Turn.NON_TERMINAL, chat_hooks=False)   # every terminal path
    run.refresh_from_db()
    return run


# ---- a target's schedule ----------------------------------------------------------------------------

def _titles(run):
    return [x["title"] for x in read_page(run)["sources"]]


def test_a_target_s_fire_starts_a_run_only_when_there_is_something_new(w):
    assert fire(w["target"]) == []                                        # nothing linked yet
    s = _chat(w, w["alice"], "tenders", "build the tender view")
    _link(w, s)
    [run] = fire(w["target"])
    assert (run.capability, run.subject, run.floor, run.purpose) == (w["proj"], str(w["project"].pk), 0, "learn")
    assert run.target == w["target"] and run.scope == w["ws"].slug
    assert fire(w["target"]) == []                                        # one is open
    read_page(run)
    _end(run)
    assert run.state == BrainRun.DONE
    assert fire(w["target"]) == []                                        # nothing new
    s2 = _chat(w, w["alice"], "more tenders", "add a filter")
    _link(w, s2)
    [again] = fire(w["target"])
    assert _titles(again) == ["more tenders"]                              # only what no clean run read


def test_a_session_linked_or_agreed_to_late_is_still_read(w):
    early = _chat(w, w["alice"], "early", "x")
    late = _chat(w, w["carol"], "late", "y")                            # carol has not agreed yet: not eligible
    _link(w, early)
    _link(w, late)
    newest = _chat(w, w["alice"], "newest", "z")
    _link(w, newest)
    [run] = fire(w["target"])
    assert _titles(run) == ["newest", "early"]                           # most recently active first
    _end(run)
    LearningConsent.objects.create(user=w["carol"], classes=["project"])  # late consent, an OLDER source id
    [again] = fire(w["target"])
    assert _titles(again) == ["late"]                                     # a max-id cursor would have skipped it


def test_a_project_run_reads_only_sessions_active_in_its_window(w):
    old, new = _chat(w, w["alice"], "old", "x"), _chat(w, w["alice"], "new", "y")
    _link(w, old)
    _link(w, new)

    stale = timezone.now() - dt.timedelta(days=45)                     # past a project target's 30 days
    Session.objects.filter(pk=old.pk).update(created_at=stale)
    Message.objects.filter(session=old).update(created_at=stale)
    [run] = fire(w["target"])
    assert _titles(run) == ["new"]


def test_a_failed_run_counts_nothing_and_is_tried_again(w):
    s = _chat(w, w["alice"], "tenders", "build the tender view")
    _link(w, s)
    [run] = fire(w["target"])
    reading.read_next(run, limit=5)
    _end(run, Turn.FAILED)
    assert run.state == BrainRun.FAILED
    [again] = fire(w["target"])
    assert _titles(again) == ["tenders"]


def test_a_run_whose_turn_never_ends_is_abandoned_and_does_not_hold_the_project(w, settings):
    settings.BRAIN_RUN_TIMEOUT_SECONDS = 3600
    _link(w, _chat(w, w["alice"], "tenders", "build the tender view"))
    [stuck] = fire(w["target"])
    reading.read_next(stuck, limit=5)
    assert fire(w["target"]) == []                                        # open, not yet stale
    BrainRun.objects.filter(pk=stuck.pk).update(created_at=timezone.now() - dt.timedelta(hours=2))
    [again] = fire(w["target"])
    stuck.refresh_from_db()
    assert stuck.state == BrainRun.FAILED and _titles(again) == ["tenders"]
    with pytest.raises(reading.NotReadingError):
        reading.read_next(stuck)                                          # the abandoned run reads no more


def test_two_workers_cannot_open_the_same_run(w):
    _link(w, _chat(w, w["alice"], "tenders", "build the tender view"))
    runs.start(w["proj"], subject=w["project"])
    with pytest.raises(runs.StartRefusedError, match="already open"):
        runs.start(w["proj"], subject=w["project"])
    assert BrainRun.objects.filter(state=BrainRun.OPEN).count() == 1


def test_a_stale_output_s_remaining_sources_are_read_again_and_its_request_closed(w):
    from apps.brain import cascade
    from apps.brain.models import RederiveRequest

    a, b = _chat(w, w["alice"], "one", "we keep re-keying"), _chat(w, w["alice"], "two", "again the re-keying")
    _link(w, a)
    _link(w, b)
    [run] = fire(w["target"])
    ids = [x["source"] for x in reading.read_next(run, limit=5)["sources"]]
    both = emit.emit(run, kind="idea", title="Stop re-keying", body={"why": "y"}, source_ids=ids)
    _end(run)
    consent.exclude(w["alice"], sources.for_session(a))
    cascade.sweep()
    ask = RederiveRequest.objects.get(output=both, done_at__isnull=True)
    [again] = fire(w["target"])
    page = reading.read_next(again, limit=5)
    assert [x["title"] for x in page["sources"]] == ["two"] and page["revoked"] == [sources.for_session(a).pk]
    assert reading.read_next(again, after=page["next_after"])["revoked"] == []           # told once
    _end(again)
    ask.refresh_from_db()
    assert ask.done_at is not None


@pytest.mark.parametrize("change", ["paused", "personal", "no_operator", "disabled", "no_target", "gate_off"])
def test_what_is_not_due_is_not_started(w, change, settings):
    _link(w, _chat(w, w["alice"], "tenders", "build the tender view"))
    if change == "paused":
        AgentProject.objects.filter(pk=w["project"].pk).update(status=AgentProject.PAUSED)
    elif change == "personal":
        AgentProject.objects.filter(pk=w["project"].pk).update(visibility=AgentProject.PERSONAL, owner_user=w["alice"])
    elif change == "no_operator":
        w["proj"].operators.clear()
    elif change == "disabled":
        registry.update(w["proj"], enabled=False)
    elif change == "no_target":
        targets.remove(w["target"])
        assert not BrainTarget.objects.exists() and not AgentSchedule.objects.exists()   # its schedule went with it
        return
    else:
        reads(w["ws"], False)
    assert fire(w["target"]) == []
    assert not BrainRun.objects.exists()


def test_two_project_targets_each_get_their_own_run_and_a_sessions_people_must_have_agreed(w):
    other = AgentProject.objects.create(agent=w["operator"], ext_id="P2", name="Other", handle="other",
                                        status=AgentProject.ACTIVE)
    other_target = aim(w["proj"], w["ws"], other)
    a, b = _chat(w, w["alice"], "a", "x"), _chat(w, w["alice"], "b", "y")
    _link(w, a)
    _link(w, b, other)
    unagreed = _chat(w, w["carol"], "carol's", "z")                       # carol never agreed
    _link(w, unagreed)
    runs_ = fire(w["target"], other_target)
    assert {r.subject for r in runs_} == {str(w["project"].pk), str(other.pk)}
    page = reading.read_next(next(r for r in runs_ if r.subject == str(w["project"].pk)), limit=5)
    assert [s["title"] for s in page["sources"]] == ["a"]


# ---- the judge -----------------------------------------------------------------------------------

@contextlib.contextmanager
def as_token(raw):
    token = async_to_sync(CanopyPATVerifier().verify_token)(raw)
    ctx = auth_context_var.set(AuthenticatedUser(token))
    try:
        yield
    finally:
        auth_context_var.reset(ctx)


def _judge(w):
    judge = registry.ensure_learners()["project-link-judge"]
    registry.update(judge, operators=[w["operator"]], enabled=True, by=w["root"])
    run = runs.start(BrainCapability.objects.get(pk=judge.pk), subject=w["project"])
    turn = Turn.objects.get(chat_session=run.session)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w["box"])
    turn.refresh_from_db()
    return run, turn_agent_tokens.issue(turn, w["box"])["token"]     # a full turn reaches canopy with its login


def test_the_judge_reads_only_weak_candidates_short_with_the_projects_own_words(w):
    AgentTask.objects.create(agent=w["operator"], ext_id="T1", title="Fix the tender export", project=w["project"],
                             status="todo")
    weak = _chat(w, w["alice"], "supply thing", *[f"line {i} " + "word " * 200 for i in range(9)])
    core = _chat(w, w["alice"], "settled", "x")
    _link(w, weak, tier="candidate")
    _link(w, core, tier="core")
    run, raw = _judge(w)
    with as_token(raw):
        page = _call("brain_read", {"limit": 5})
    assert [s["title"] for s in page["sources"]] == ["supply thing"]          # not the settled one
    lines = page["sources"][0]["messages"]
    assert len(lines) == reading.JUDGE_LINES and all(len(m["text"]) <= reading.JUDGE_LINE_CHARS for m in lines)
    assert page["project"]["handle"] == "supply" and page["project"]["outcome"] == "Tenders run end to end"
    assert page["project"]["open_tasks"] == ["Fix the tender export"]


def test_the_judge_reads_a_dispatched_sessions_brief_when_no_person_typed_in_it(w):
    """An agent's dispatched task has no typed line, so the opening view is empty: the judge reads the brief the
    program sent instead, cut as an opening line, and never the agent's replies."""
    brief = "Task: KMC scale-photo AI review, coverage and what the gateway can return | Read-only " + "x " * 600
    s = Session.objects.create(workspace=w["ws"], created_by=w["alice"], origin=Session.ORIGIN_WEB, title="Task: KMC")
    Turn.objects.create(origin=Turn.ORIGIN_API, prompt=brief, chat_session=s,
                        idempotency_key="dispatch-1")
    Message.objects.create(session=s, role=Message.USER, turn_index=0, plaintext=brief)
    Message.objects.create(session=s, role=Message.ASSISTANT, turn_index=1, plaintext="the agent's own reply")
    sources.for_session(s)
    _link(w, s, tier="candidate")
    run, raw = _judge(w)
    with as_token(raw):
        page = _call("brain_read", {"limit": 5})
    lines = page["sources"][0]["messages"]
    assert [m["index"] for m in lines] == [0]
    assert lines[0]["text"].startswith("Task: KMC scale-photo") and len(lines[0]["text"]) <= reading.JUDGE_LINE_CHARS


def test_a_judges_ruling_is_a_link_with_a_confidence_and_a_model_and_never_beats_a_person(w):
    weak = _chat(w, w["alice"], "supply thing", "tender view")
    refused = _chat(w, w["alice"], "supply-ish", "something else")
    _link(w, weak, tier="candidate")
    _link(w, refused, tier="candidate")
    associate.declare(sources.for_session(refused), w["project"], tier="rejected", by=w["alice"])
    run, raw = _judge(w)
    with as_token(raw):
        page = _call("brain_read", {"limit": 5})
        src = sources.for_session(weak).pk
        out = _call("brain_emit", {"kind": "link", "sources": [src], "body": {
            "tier": "core", "confidence": 0.82, "model": "haiku-5", "evidence": ["asks about the tender view"]}})
    link = SourceLink.objects.get(pk=out["id"])
    assert (link.tier, link.how, link.confidence, link.model) == ("core", "judged", 0.82, "haiku-5")
    assert link.evidence == ["asks about the tender view"]
    assert [s["title"] for s in page["sources"]] == ["supply thing"]            # a rejected one is not offered
    # the ruling is only for what was read, with the right shape
    from fastmcp.exceptions import ToolError

    for bad in ({"tier": "maybe", "confidence": 0.5, "model": "m"}, {"tier": "core", "confidence": 2, "model": "m"},
                {"tier": "core", "confidence": 0.5, "model": ""}, {"tier": "core", "confidence": True, "model": "m"}):
        with as_token(raw), pytest.raises(ToolError):
            _call("brain_emit", {"kind": "link", "sources": [src], "body": bad})
    with as_token(raw), pytest.raises(ToolError, match="did not read"):
        _call("brain_emit", {"kind": "link", "sources": [sources.for_session(refused).pk],
                             "body": {"tier": "core", "confidence": 0.9, "model": "m"}})
    assert SourceLink.objects.get(source=sources.for_session(refused)).tier == "rejected"


def test_the_judge_agrees_with_a_hand_list_through_the_pipeline(w):
    """The plumbing, with a rule standing in for the model: weak candidates in, rulings out, and `compare` measures
    them against a hand-checked list. The real figure (the Supply hand list, a model judge) is measured with
    `manage.py brain_validate_links` once a runner runs it."""
    belongs, elsewhere = [], []
    for i in range(10):
        s = _chat(w, w["alice"], f"supply item {i}", "work on the tender view" if i < 7 else "unrelated invoice")
        (belongs if i < 7 else elsewhere).append(s)
        _link(w, s, tier="candidate")
    run, raw = _judge(w)
    with as_token(raw):
        after = 0
        while True:
            page = _call("brain_read", {"limit": 5, "after": after})
            for src in page["sources"]:
                tier = "core" if any("tender" in m["text"] for m in src["messages"]) else "rejected"
                _call("brain_emit", {"kind": "link", "sources": [src["source"]],
                                     "body": {"tier": tier, "confidence": 0.9, "model": "rule"}})
            after = page["next_after"]
            if page["done"]:
                break
    out = associate.compare(w["project"], [s.pk for s in belongs], how="judged")
    assert out["precision"] >= 0.9 and out["recall"] >= 0.8, out
    assert sum(1 for s in elsewhere if SourceLink.objects.get(source=sources.for_session(s)).tier == "rejected") == 3


def test_an_idea_a_project_run_emits_carries_its_lineage(w):
    s = _chat(w, w["alice"], "tenders", "we keep re-keying the tender prices")
    _link(w, s)
    [run] = fire(w["target"])
    page = reading.read_next(run, limit=5)
    out = emit.emit(run, kind="idea", title="Import tender prices", body={"why": "re-keying"},
                    source_ids=[x["source"] for x in page["sources"]])
    assert out.subject == str(w["project"].pk)
    from apps.brain.models import OutputLineage

    assert OutputLineage.objects.get(output_id=str(out.pk)).source_id == sources.for_session(s).pk


# ---- which sessions a project is made of ---------------------------------------------------------

def _list(c, tiers=None):
    url = "/api/brain/workspaces/acme/projects/supply/sessions/" + (f"?tiers={tiers}" if tiers else "")
    return c.get(url)


def test_the_project_s_sessions_are_listed_only_as_far_as_the_caller_may_read_them(w, settings):
    mine = _chat(w, w["alice"], "tenders", "build it")
    weak = _chat(w, w["alice"], "maybe", "hm")
    theirs = _chat(w, w["carol"], "carol's", "z")
    _link(w, mine)
    _link(w, weak, tier="candidate")
    _link(w, theirs)
    got = _list(_client(w["alice"])).json()
    assert [r["session_id"] for r in got] == [str(mine.pk)]                     # candidates are not in the default
    assert got[0]["tier"] == "core" and got[0]["how"] == "signals"
    assert {r["session_id"] for r in _list(_client(w["alice"]), "core,candidate").json()} == {str(mine.pk), str(weak.pk)}
    # carol reads alice's session through the project leg, once everyone in it agreed (alice did); never the gate off
    assert {r["session_id"] for r in _list(_client(w["carol"])).json()} == {str(theirs.pk), str(mine.pk)}
    reads(w["ws"], False)
    assert [r["session_id"] for r in _list(_client(w["carol"])).json()] == [str(theirs.pk)]
    # nothing but ids, titles, the way the tie was made and whether the caller was in it
    assert set(got[0]) == {"session_id", "title", "workspace", "tier", "how", "confidence", "started_at", "yours"}


def test_a_project_the_caller_may_not_read_is_not_found(w):
    AgentProject.objects.filter(pk=w["project"].pk).update(visibility=AgentProject.PERSONAL, owner_user=w["alice"])
    assert _list(_client(w["bob"])).status_code == 404
    assert _list(_client(w["alice"])).status_code == 200
    assert _client(w["bob"]).get("/api/brain/workspaces/acme/projects/nope/sessions/").status_code == 404


# ---- a removal reaches what a project run learned -------------------------------------------------

def test_an_idea_withdraws_with_its_only_source_and_goes_stale_with_one_of_several(w):
    from apps.brain import cascade
    from apps.brain.models import BrainOutput

    a, b = _chat(w, w["alice"], "one", "we keep re-keying"), _chat(w, w["alice"], "two", "again the re-keying")
    _link(w, a)
    _link(w, b)
    [run] = fire(w["target"])
    first = reading.read_next(run, limit=1)
    # Written when the run had read only the first source: derived from it alone.
    only = emit.emit(run, kind="idea", title="Import prices", body={"why": "x"},
                     source_ids=[first["sources"][0]["source"]])
    second = reading.read_next(run, after=first["next_after"], limit=1)
    ids = [first["sources"][0]["source"], second["sources"][0]["source"]]
    both = emit.emit(run, kind="idea", title="Stop re-keying", body={"why": "y"}, source_ids=ids)
    read_first = sources.for_session(a) if ids[0] == sources.for_session(a).pk else sources.for_session(b)
    consent.exclude(w["alice"], read_first)
    cascade.sweep()
    only.refresh_from_db()
    both.refresh_from_db()
    assert only.state == BrainOutput.WITHDRAWN and only.body == {} and only.title == ""
    assert both.state == BrainOutput.STALE and both.body == {}                     # words gone, re-derivation queued
    from apps.brain.models import RederiveRequest

    assert RederiveRequest.objects.filter(output=both, done_at__isnull=True).exists()
    cascade.sweep()                                                                # idempotent
    consent.include(w["alice"], sources.for_session(a))
    cascade.sweep()
    only.refresh_from_db()
    assert only.state == BrainOutput.WITHDRAWN                                    # letting the session back in revives nothing


def test_a_re_derivation_does_not_wait_for_a_session_with_no_rows(w):
    from apps.brain import cascade
    from apps.brain.models import RederiveRequest

    chats = [_chat(w, w["alice"], t, "we keep re-keying") for t in ("one", "two", "emptied")]
    for s in chats:
        _link(w, s)
    [run] = fire(w["target"])
    ids = [x["source"] for x in reading.read_next(run, limit=5)["sources"]]
    both = emit.emit(run, kind="idea", title="Stop re-keying", body={"why": "y"}, source_ids=ids)
    _end(run)
    consent.exclude(w["alice"], sources.for_session(chats[0]))
    cascade.sweep()
    chats[2].messages.all().delete()
    [again] = fire(w["target"])
    page = reading.read_next(again, limit=5)
    assert [x["title"] for x in page["sources"]] == ["two"]
    reading.read_next(again, after=page["next_after"])
    _end(again)
    assert not RederiveRequest.objects.filter(output=both, done_at__isnull=True).exists()


def test_a_page_that_never_arrived_does_not_close_a_re_derivation(w):
    from apps.brain import cascade
    from apps.brain.models import RederiveRequest

    a, b = _chat(w, w["alice"], "one", "we keep re-keying"), _chat(w, w["alice"], "two", "again the re-keying")
    _link(w, a)
    _link(w, b)
    [run] = fire(w["target"])
    ids = [x["source"] for x in reading.read_next(run, limit=5)["sources"]]
    both = emit.emit(run, kind="idea", title="Stop re-keying", body={"why": "y"}, source_ids=ids)
    _end(run)
    consent.exclude(w["alice"], sources.for_session(a))
    cascade.sweep()
    [again] = fire(w["target"])
    assert [x["title"] for x in reading.read_next(again, limit=5)["sources"]] == ["two"]   # served; its answer is lost
    _end(again)
    assert RederiveRequest.objects.filter(output=both, done_at__isnull=True).exists()


def test_a_timed_out_run_still_records_the_links_it_reported(w):
    from apps.brain.models import BrainRunArtifact

    _link(w, _chat(w, w["alice"], "tenders", "build the tender view"))
    [stuck] = fire(w["target"])
    read_page(stuck)
    Message.objects.create(session=stuck.session, role=Message.ASSISTANT, turn_index=1,
                           plaintext="Opened https://github.com/acme/site/pull/7 for it")
    BrainRun.objects.filter(pk=stuck.pk).update(created_at=timezone.now() - dt.timedelta(days=2))
    assert runs.abandon_stale() == 1
    assert list(BrainRunArtifact.objects.filter(run=stuck).values_list("kind", flat=True)) == ["github.pull"]


def test_run_now_is_not_held_by_a_run_past_its_timeout(w):
    from apps.brain import targets

    _link(w, _chat(w, w["alice"], "tenders", "build the tender view"))
    [stuck] = fire(w["target"])
    BrainRun.objects.filter(pk=stuck.pk).update(created_at=timezone.now() - dt.timedelta(days=2))
    assert targets.run_now(w["target"], by=w["owner"]).pk != stuck.pk
