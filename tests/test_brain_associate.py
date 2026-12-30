"""Associations: the four layers, the port of canopy's `classify`, the precedence between them, and
the two things a person can rely on: a rejection sticks, and nothing sealed or foreign is ever linked."""
from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, AgentProject, AgentTask
from apps.common.rollout import after_rollout
from apps.brain import associate, sources
from apps.brain.models import BrainSource, ProjectSignature, SourceLink
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.harness import runner_requirements as rr
from apps.harness.models import Turn
from apps.workspaces.models import Workspace
from tests.fixtures.brain_world import agree, brain_world, member, user
from tests.fixtures.accounts import logged_in as client
from tests.fixtures.built_once import built_once
from tests.fixtures.http_calls import put_json as put

pytestmark = pytest.mark.django_db


@built_once
def w():
    out = brain_world()
    lead = Agent.objects.create(slug="eva", name="Eva", owner=out["owner"], workspace=out["ws"])
    out["supply"] = AgentProject.objects.create(agent=lead, ext_id="P1", name="Supply", handle="supply")
    out["sig"] = ProjectSignature.objects.create(
        project=out["supply"], repo="connect-labs", remote="dimagi-internal/connect-labs",
        paths=["connect_labs/supply_chain"], exclude_paths=["connect_labs/supply"],
        mcp_prefixes=["supply_chain_"], name_terms=["supply"], branch_patterns=["supply/*"],
        prs={"dimagi-internal/connect-labs#10": {"cross_cutting": False},
             "dimagi-internal/connect-labs#11": {"cross_cutting": False},
             "dimagi-internal/connect-labs#12": {"cross_cutting": True}})
    out["lead"] = lead
    for u in (out["alice"], out["bob"]):   # the automatic layers look only at sessions everyone in agreed to
        agree(u, "project")
    return out


def session(w, *, title="", activity=None, **kw):
    s = Session.objects.create(workspace=w["ws"], created_by=w["alice"], origin=Session.ORIGIN_WEB, title=title,
                               activity=activity or {}, **kw)
    return s


def link_of(s, project):
    return SourceLink.objects.filter(source__ref=str(s.pk), subject=str(project.pk)).first()


def look(s):
    associate.associate(sources.for_session(s))
    return s


# ---- the port ------------------------------------------------------------------------------------

@pytest.mark.parametrize("path,hit", [
    ("/Users/a/wt/connect_labs/supply_chain/models.py", True),
    ("connect_labs/supply_chain", True),
    ("supply_chain/stock", True),                    # activity records some dirs relative
    ("/Users/a/wt/connect_labs/supply/views.py", False),
    ("connect_labs/supply", False),                  # a sibling, not a prefix
    ("/Users/a/wt/other/supply_chain/x.py", False),  # an absolute path needs the whole spec
])
def test_path_matches_is_canopy_s(path, hit):
    assert associate.path_matches(path, ["connect_labs/supply_chain"]) is hit


def test_classify_tiers():
    c = associate.classify
    assert c(["owns 1"], [], owned=1, edits=0, mcp=0, excluded_edits=0, mcp_min=3)[0] == "adjacent"   # a lone PR
    assert c(["owns 1", "edits"], [], owned=1, edits=4, mcp=0, excluded_edits=0, mcp_min=3)[0] == "core"
    assert c(["calls"], [], owned=0, edits=0, mcp=5, excluded_edits=0, mcp_min=3)[0] == "core"
    assert c([], ["supply"], owned=0, edits=0, mcp=0, excluded_edits=0, mcp_min=3)[0] == "candidate"
    assert c([], ["supply"], owned=0, edits=0, mcp=0, excluded_edits=2, mcp_min=3)[0] == ""          # excluded only
    assert c([], [], owned=0, edits=0, mcp=0, excluded_edits=0, mcp_min=3) == ("", [])


# ---- layer 2: signals, against a hand-checked list ------------------------------------------------

EDIT = {"paths": {"connect-labs:connect_labs/supply_chain": 6}}
TRULY_SUPPLY = {
    "edits": EDIT,
    "owns a PR": {"prs": [{"repo": "dimagi-internal/connect-labs", "number": 10, "actions": ["created"]}],
                  **EDIT},
    "mcp heavy": {"mcp_tools": {"mcp__connect_labs__supply_chain_tender_list": 4}},
    "edits and mcp": {"paths": {"connect-labs:supply_chain/stock": 2},
                      "mcp_tools": {"mcp__connect_labs__supply_chain_item_get": 3}},
    "two PRs": {"prs": [{"repo": "dimagi-internal/connect-labs", "number": 10, "actions": ["created"]},
                        {"repo": "dimagi-internal/connect-labs", "number": 11, "actions": ["created"]}]},
    "edits plus a lone PR": {"prs": [{"repo": "dimagi-internal/connect-labs", "number": 11,
                                      "actions": ["created"]}], **EDIT},
    "edits in the project beside excluded ones": {"paths": {"connect-labs:connect_labs/supply_chain": 3,
                                                             "connect-labs:connect_labs/supply": 9}},
    "relative dir": {"paths": {"connect_labs/supply_chain/views": 5}},
    "mcp exactly three": {"mcp_tools": {"mcp__connect_labs__supply_chain_x": 3}},
    "edits two repos": {"paths": {"connect-labs:connect_labs/supply_chain": 1, "other:src": 40}},
}
NOT_SUPPLY = {
    "other repo with same dir": {"paths": {"other:connect_labs/supply_chain": 8}},
    "excluded edits only": {"paths": {"connect-labs:connect_labs/supply": 8}},
    "nothing": {},
    "generic mcp": {"mcp_tools": {"mcp__plugin_canopy_canopy-web__list_tasks": 30}},
    "two mcp calls": {"mcp_tools": {"mcp__connect_labs__supply_chain_x": 2}},
}


def test_core_precision_and_recall_against_the_hand_list(w):
    by_name = {}
    for name, act in {**TRULY_SUPPLY, **NOT_SUPPLY}.items():
        by_name[name] = look(session(w, title=f"s: {name}" if name in TRULY_SUPPLY else name, activity=act))
    truth = [by_name[n].pk for n in TRULY_SUPPLY]
    out = associate.compare(w["supply"], truth)
    assert out["precision"] >= 0.9 and out["recall"] >= 0.9, out
    assert out["extra"] == [] and out["missed"] == []
    # the weak-only and lone-PR sessions are not core
    assert link_of(by_name["nothing"], w["supply"]) is None
    assert link_of(by_name["excluded edits only"], w["supply"]) is None


def test_a_lone_owned_pr_is_adjacent_and_a_name_alone_is_a_candidate(w):
    lone = look(session(w, activity={"prs": [{"repo": "dimagi-internal/connect-labs", "number": 10,
                                              "actions": ["created"]}]}))
    named = look(session(w, title="supply tender view"))
    cross = look(session(w, activity={"prs": [{"repo": "dimagi-internal/connect-labs", "number": 12,
                                               "actions": ["created"]}]}))
    branch = look(session(w, activity={"branches": ["supply/tenders"]}))
    assert link_of(lone, w["supply"]).tier == "adjacent"
    assert link_of(named, w["supply"]).tier == "candidate"
    assert link_of(cross, w["supply"]).tier == "candidate"          # cross-cutting: weak
    assert link_of(branch, w["supply"]).tier == "candidate"
    assert "owns 1 project PR(s)" in link_of(lone, w["supply"]).evidence


def test_a_signals_link_goes_when_the_signal_does_and_a_stronger_one_never_does(w):
    s = look(session(w, activity=EDIT))
    assert link_of(s, w["supply"]).tier == "core"
    ProjectSignature.objects.filter(pk=w["sig"].pk).update(paths=["elsewhere/dir"])
    associate.associate(sources.for_session(s))
    assert link_of(s, w["supply"]) is None
    d = look(session(w, activity=EDIT))
    associate.put(sources.for_session(d), w["supply"], how="dispatched", tier="core", evidence=["task:1"])
    ProjectSignature.objects.filter(pk=w["sig"].pk).update(paths=["elsewhere/dir"])
    associate.associate(sources.for_session(d))
    assert link_of(d, w["supply"]).how == "dispatched"              # the signal went; the certain link stays


# ---- layer 1: dispatched -------------------------------------------------------------------------

def test_a_session_a_task_s_turn_ran_in_is_core_and_certain(w):
    task = AgentTask.objects.create(agent=w["lead"], ext_id="T1", title="x", project=w["supply"])
    s = session(w)
    Turn.objects.create(agent=w["lead"], origin=Turn.ORIGIN_API, prompt="p", idempotency_key=uuid.uuid4().hex,
                        raised_from_task=task, canopy_session=s)
    look(s)
    link = link_of(s, w["supply"])
    assert (link.tier, link.how, link.evidence) == ("core", "dispatched", [f"task:{task.pk}"])
    chat = session(w)
    Turn.objects.create(origin=Turn.ORIGIN_API, prompt="p", idempotency_key=uuid.uuid4().hex,
                        raised_from_task=task, chat_session=chat)
    assert link_of(look(chat), w["supply"]).how == "dispatched"


def test_a_personal_project_and_another_workspace_s_project_are_never_linked(w):
    personal = AgentProject.objects.create(agent=w["lead"], ext_id="P2", name="Mine", handle="mine",
                                           visibility=AgentProject.PERSONAL, owner_user=w["alice"])
    other = Workspace.objects.create(slug="other", display_name="Other", created_by=w["owner"])
    stranger_lead = Agent.objects.create(slug="zed", name="Zed", owner=w["owner"], workspace=other)
    foreign = AgentProject.objects.create(agent=stranger_lead, ext_id="P1", name="Foreign", handle="foreign")
    ProjectSignature.objects.create(project=personal, paths=["connect_labs/supply_chain"], repo="connect-labs")
    ProjectSignature.objects.create(project=foreign, paths=["connect_labs/supply_chain"], repo="connect-labs")
    s = session(w, activity=EDIT)
    for p in (personal, foreign):
        t = AgentTask.objects.create(agent=w["lead"] if p is personal else stranger_lead, ext_id=f"T{p.pk}",
                                     title="x", project=p)
        Turn.objects.create(agent=w["lead"], origin=Turn.ORIGIN_API, prompt="p", idempotency_key=uuid.uuid4().hex,
                            raised_from_task=t, canopy_session=s)
    look(s)
    assert set(SourceLink.objects.filter(source__ref=str(s.pk)).values_list("subject", flat=True)) == {
        str(w["supply"].pk)}


def test_a_sealed_session_is_not_looked_at(w):
    s = session(w, activity=EDIT, metadata={rr.METADATA_KEY: ["sensitive-data"]})
    src = sources.for_session(s)
    assert associate.associate(src) is False
    assert not SourceLink.objects.exists()
    src.refresh_from_db()
    assert src.associated_at is not None and src.associate_due_at is None


# ---- precedence and the rejection that sticks ----------------------------------------------------

def test_declared_outranks_signals_and_a_persons_rejection_survives_every_rerun(w):
    s = look(session(w, activity=EDIT))
    src = sources.for_session(s)
    assert link_of(s, w["supply"]).how == "signals"
    row = associate.declare(src, w["supply"], tier="rejected", by=w["alice"])
    assert (row.tier, row.how, row.by_id) == ("rejected", "declared", w["alice"].pk)
    for _ in range(3):                                                  # a re-run, a re-seed, a dispatch
        associate.associate(src)
        associate.put(src, w["supply"], how="dispatched", tier="core")
        associate.put(src, w["supply"], how="judged", tier="core", confidence=0.99, model="m")
        associate.declare(src, w["supply"], tier="core", by_agent=w["lead"])
    assert (link_of(s, w["supply"]).tier, link_of(s, w["supply"]).by_id) == ("rejected", w["alice"].pk)
    assert associate.undeclare(src, w["supply"], by=w["alice"])
    associate.associate(src)
    assert (link_of(s, w["supply"]).tier, link_of(s, w["supply"]).how) == ("core", "signals")   # resumes


def test_the_layers_rank_in_order(w):
    s = session(w)
    src = sources.for_session(s)
    p = w["supply"]
    associate.put(src, p, how="signals", tier="candidate")
    associate.put(src, p, how="judged", tier="adjacent", confidence=0.7, model="m")
    assert link_of(s, p).how == "judged"
    associate.put(src, p, how="signals", tier="core")                  # weaker: ignored
    assert (link_of(s, p).how, link_of(s, p).tier) == ("judged", "adjacent")
    associate.put(src, p, how="dispatched", tier="core")
    associate.declare(src, p, tier="adjacent", by_agent=w["lead"])
    assert (link_of(s, p).how, link_of(s, p).tier) == ("declared", "adjacent")
    associate.put(src, p, how="dispatched", tier="core")               # the agent's call outranks it
    assert link_of(s, p).how == "declared"
    associate.declare(src, p, tier="core", by=w["alice"])              # a person outranks the agent
    associate.declare(src, p, tier="adjacent", by_agent=w["lead"])
    assert (link_of(s, p).by_id, link_of(s, p).tier) == (w["alice"].pk, "core")
    assert SourceLink.objects.count() == 1


def test_one_person_s_rejection_is_not_overturned_by_another(w):
    s = session(w)
    src = sources.for_session(s)
    associate.declare(src, w["supply"], tier="rejected", by=w["alice"])
    row = associate.declare(src, w["supply"], tier="core", by=w["bob"])
    assert (row.tier, row.by_id) == ("rejected", w["alice"].pk)


# ---- debounce and the worker ---------------------------------------------------------------------

def test_a_fold_marks_the_source_due_once_and_the_worker_looks_and_clears_it(w, django_capture_on_commit_callbacks):
    s = session(w, activity={})
    src = sources.for_session(s)
    associate.associate(src)
    src.refresh_from_db()
    assert src.associate_due_at is None
    with django_capture_on_commit_callbacks(execute=True):
        s.activity = EDIT
        s.save(update_fields=["activity", "activity_keys"])
    src.refresh_from_db()
    first = src.associate_due_at
    assert first is not None and first > timezone.now()
    with django_capture_on_commit_callbacks(execute=True):
        s.activity = {**EDIT, "branches": ["x"]}
        s.save(update_fields=["activity"])
    src.refresh_from_db()
    assert src.associate_due_at == first                                # a burst of folds is one look
    with django_capture_on_commit_callbacks(execute=True):
        s.save(update_fields=["title"])                                 # not a fold
    BrainSource.objects.filter(pk=src.pk).update(associate_due_at=timezone.now() - dt.timedelta(seconds=1))
    out = associate.run_due()
    assert out["looked"] >= 1
    assert link_of(s, w["supply"]).tier == "core"
    src.refresh_from_db()
    assert src.associate_due_at is None


@pytest.mark.parametrize("early", ["due_again", "associate"])
def test_work_a_migration_holds_for_the_next_release_is_not_taken_early(w, early):
    """The release before a migration serves for minutes after it. Whatever happens in it (a project's signature edited,
    one source looked at), what `after_rollout()` holds is still there when the new release starts."""
    src = sources.for_session(session(w, activity=EDIT))
    held = after_rollout()
    BrainSource.objects.filter(pk=src.pk).update(associate_due_at=held)
    if early == "due_again":
        associate.due_again(pk=src.pk)
    else:
        associate.associate(src)
    associate.run_due()
    src.refresh_from_db()
    assert src.associate_due_at == held


def test_a_source_waiting_out_the_debounce_is_still_brought_forward(w):
    src = sources.for_session(session(w, activity=EDIT))
    BrainSource.objects.filter(pk=src.pk).update(associate_due_at=timezone.now() + associate.DEBOUNCE)
    assert associate.due_again(pk=src.pk) == 1
    associate.run_due()
    src.refresh_from_db()
    assert src.associate_due_at is None


def test_the_worker_makes_sources_for_sessions_that_have_none_and_a_second_pass_changes_nothing(w):
    s = session(w, activity=EDIT)
    assert not BrainSource.objects.filter(ref=str(s.pk)).exists()
    associate.run_due()
    assert link_of(s, w["supply"]).tier == "core"
    n = SourceLink.objects.count()
    associate.run_due()
    assert SourceLink.objects.count() == n


def test_the_worker_is_registered_as_a_tick():
    from apps.common import ticks

    assert "brain.associate" in ticks.jobs()


# ---- seeding a signature -------------------------------------------------------------------------

def test_a_signature_is_seeded_from_the_certain_sessions_and_only_widened(w):
    ProjectSignature.objects.filter(pk=w["sig"].pk).delete()
    for _ in range(3):
        s = session(w, activity={
            "repos": ["connect-labs"], "remotes": ["dimagi-internal/connect-labs"],
            "paths": {"connect-labs:connect_labs/supply_chain": 4, **({"connect-labs:docs/x": 1} if _ == 0 else {})},
            "mcp_tools": {"mcp__connect_labs__supply_chain_tender_list": 2,
                          "mcp__plugin_canopy_canopy-web__list_tasks": 9},
            "prs": [{"repo": "dimagi-internal/connect-labs", "number": 30 + _, "actions": ["created"]}]})
        associate.declare(sources.for_session(s), w["supply"], tier="core", by_agent=w["lead"])
    noise = session(w, activity={"paths": {"connect-labs:other/dir": 5}})          # not on the project
    sig = associate.seed_signature(w["supply"])
    assert sig.repo == "connect-labs" and sig.remote == "dimagi-internal/connect-labs"
    assert "connect_labs/supply_chain" in sig.paths and "other/dir" not in sig.paths
    assert "docs/x" not in sig.paths                                  # one session in three is not a signature
    assert sig.mcp_prefixes == ["supply_chain_"]                      # not the canopy server's tools
    assert "supply" in sig.name_terms and len(sig.prs) == 3
    sig.paths = [*sig.paths, "hand/added"]
    sig.save()
    again = associate.seed_signature(w["supply"])
    assert "hand/added" in again.paths                                # widened, never narrowed
    assert noise.pk and not SourceLink.objects.filter(source__ref=str(noise.pk)).exists()


def test_a_signals_link_never_feeds_the_signature(w):
    look(session(w, activity={"paths": {"connect-labs:new/dir": 5, "connect-labs:connect_labs/supply_chain": 5}}))
    assert "new/dir" not in associate.seed_signature(w["supply"]).paths


# ---- the routes ----------------------------------------------------------------------------------

def url(s, handle="supply"):
    return f"/api/me/learning/sessions/{s.pk}/projects/{handle}/"


def test_a_person_declares_rejects_and_takes_it_back(w):
    s = look(session(w, activity=EDIT))
    SessionParticipant.objects.create(session=s, user=w["bob"])
    c = client(w["alice"])
    r = put(c, url(s), {"tier": "rejected"})
    assert r.status_code == 200 and r.json()["projects"] == [
        {"project": "supply", "name": "Supply", "tier": "rejected", "how": "declared"}]
    assert client(w["bob"]).get(f"/api/me/learning/sessions/{s.pk}/").json()["projects"][0]["tier"] == "rejected"
    r = put(client(w["bob"]), url(s), {"tier": "core"})                # someone else's rejection is theirs to undo
    assert r.status_code == 409
    assert c.delete(url(s)).json()["projects"][0]["how"] == "signals"
    assert put(client(w["bob"]), url(s), {"tier": "core"}).json()["projects"][0]["how"] == "declared"


def test_the_routes_refuse_a_stranger_an_unreadable_project_and_a_bad_tier(w):
    s = session(w)
    stranger = user("stranger")
    member(stranger, w["ws"])
    assert put(client(stranger), url(s), {"tier": "core"}).status_code == 404
    assert put(client(w["alice"]), url(s, "nope"), {"tier": "core"}).status_code == 404
    AgentProject.objects.create(agent=w["lead"], ext_id="P9", name="Hers", handle="hers",
                                visibility=AgentProject.PERSONAL, owner_user=w["carol"])
    assert put(client(w["alice"]), url(s, "hers"), {"tier": "core"}).status_code == 404     # not hers to read
    assert put(client(w["alice"]), url(s), {"tier": "candidate"}).status_code == 422
    assert not SourceLink.objects.exists()
    other_ws = Workspace.objects.create(slug="o2", display_name="O2", created_by=w["owner"])
    lead2 = Agent.objects.create(slug="yan", name="Yan", owner=w["owner"], workspace=other_ws)
    AgentProject.objects.create(agent=lead2, ext_id="P1", name="X", handle="elsewhere")
    assert put(client(w["alice"]), url(s, "elsewhere"), {"tier": "core"}).status_code == 404   # another workspace


def test_the_session_view_hides_links_to_projects_the_reader_may_not_read(w):
    s = session(w)
    hers = AgentProject.objects.create(agent=w["lead"], ext_id="P9", name="Hers", handle="hers",
                                       visibility=AgentProject.PERSONAL, owner_user=w["carol"])
    associate.put(sources.for_session(s), hers, how="declared", tier="core")
    associate.put(sources.for_session(s), w["supply"], how="signals", tier="core")
    assert [p["project"] for p in client(w["alice"]).get(f"/api/me/learning/sessions/{s.pk}/").json()["projects"]
            ] == ["supply"]


def test_an_agent_login_outside_a_running_turn_cannot_declare(w):
    bot = Agent.objects.create(slug="hal", name="Hal", owner=w["owner"], workspace=w["ws"], user=user("hal_login"))
    member(bot.user, w["ws"])
    s = session(w)
    r = put(client(bot.user), f"/api/brain/sessions/{s.pk}/projects/supply/", {"tier": "core"})
    assert r.status_code == 403
    assert put(client(w["alice"]), f"/api/brain/sessions/{s.pk}/projects/supply/", {"tier": "core"}).status_code == 403
    assert not SourceLink.objects.exists()


# ---- an agent at close-out -----------------------------------------------------------------------

def _running_turn(w, s):
    """A turn of an agent with its own login, running on a box, in session `s`, and that login's token."""
    from apps.agents.models import AgentAdmin
    from apps.harness import turn_agent_tokens
    from apps.harness.models import Runner, RunnerAssignment

    bot = Agent.objects.create(slug="echo", name="Echo", owner=w["owner"], workspace=w["ws"], user=user("echo_login"))
    member(bot.user, w["ws"])
    op = user("op")
    member(op, w["ws"])
    AgentAdmin.objects.create(agent=bot, user=op)
    box = Runner.objects.create(name="cloud-ec2-1", kind=Runner.CLOUD, owner=op, workspace=w["ws"],
                                last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    RunnerAssignment.objects.create(agent=bot, runner=box, rank=0)
    turn = Turn.objects.create(agent=bot, origin=Turn.ORIGIN_EMAIL, prompt="x", idempotency_key=uuid.uuid4().hex,
                               status=Turn.CLAIMED, claimed_by=box, canopy_session=s)
    return bot, turn, turn_agent_tokens.issue(turn, box)["token"]


def test_an_agent_in_its_running_turn_declares_its_own_session_only(w):
    s, other = session(w), session(w)
    bot, turn, tok = _running_turn(w, s)
    auth = {"HTTP_AUTHORIZATION": f"Bearer {tok}"}

    def call(sess, handle="supply", tier="core"):
        return Client().put(f"/api/brain/sessions/{sess.pk}/projects/{handle}/", data=json.dumps({"tier": tier}),
                            content_type="application/json", **auth)

    r = call(s)
    assert r.status_code == 200, r.content
    link = link_of(s, w["supply"])
    assert (link.how, link.tier, link.by_agent_id, link.by_id) == ("declared", "core", bot.pk, None)
    assert call(other).status_code == 404                               # not the conversation this turn runs in
    assert call(s, "nope").status_code == 404
    assert call(s, tier="rejected").status_code == 422                  # only a person rejects
    associate.declare(sources.for_session(s), w["supply"], tier="rejected", by=w["alice"])
    assert call(s).status_code == 200
    assert link_of(s, w["supply"]).tier == "rejected"                   # and never over a person's call


def test_an_agent_declares_nothing_about_a_sealed_session_or_a_project_it_cannot_read(w):
    s = session(w, metadata={rr.METADATA_KEY: ["sensitive-data"]})
    bot, turn, tok = _running_turn(w, s)
    auth = {"HTTP_AUTHORIZATION": f"Bearer {tok}"}
    r = Client().put(f"/api/brain/sessions/{s.pk}/projects/supply/", data=json.dumps({"tier": "core"}),
                     content_type="application/json", **auth)
    assert r.status_code == 404 and not SourceLink.objects.exists()


# ---- review fixes: personal projects, consent before the automatic layers, a robust pass ---------

def test_an_agent_never_links_a_personal_project_even_one_it_may_read(w):
    s = session(w)
    bot, turn, tok = _running_turn(w, s)
    AgentProject.objects.create(agent=bot, ext_id="P8", name="Mine", handle="mine",
                                visibility=AgentProject.PERSONAL, owner_user=w["owner"])
    r = Client().put(f"/api/brain/sessions/{s.pk}/projects/mine/", data=json.dumps({"tier": "core"}),
                     content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {tok}")
    assert r.status_code == 404 and not SourceLink.objects.exists()


def test_a_person_never_links_a_personal_project_even_their_own(w):
    s = session(w)
    AgentProject.objects.create(agent=w["lead"], ext_id="P7", name="Mine", handle="mine",
                                visibility=AgentProject.PERSONAL, owner_user=w["alice"])
    assert put(client(w["alice"]), url(s, "mine"), {"tier": "core"}).status_code == 404
    assert not SourceLink.objects.exists()


def test_the_automatic_layers_link_a_session_nobody_agreed_to_and_the_link_opens_nothing(w):
    """Linking is how canopy works, not a learning use: a session nobody in agreed to project learning is linked by
    layers 1 and 2 and seeds the signature, and that link opens no read to anyone, and no project run reads it."""
    from apps.brain import consent, readers, reading
    from apps.brain.models import BrainRun
    from apps.canopy_sessions import access

    consent.revoke(w["alice"])
    consent.revoke(w["bob"])
    s = look(session(w, activity={"paths": {"connect-labs:connect_labs/brand_new/x": 3, **EDIT["paths"]}}))
    assert (link_of(s, w["supply"]).how, link_of(s, w["supply"]).tier) == ("signals", "core")
    other = session(w)
    task = AgentTask.objects.create(agent=w["lead"], title="t", project=w["supply"])
    Turn.objects.create(agent=w["lead"], origin=Turn.ORIGIN_EMAIL, prompt="x", idempotency_key=uuid.uuid4().hex,
                        canopy_session=other, raised_from_task=task)
    assert link_of(look(other), w["supply"]).how == "dispatched"
    associate.declare(sources.for_session(s), w["supply"], tier="core", by_agent=w["lead"])
    assert "connect_labs/brand_new/x" in associate.seed_signature(w["supply"], min_sessions=1).paths
    # ... and no use of it: the project leg, the audience, a teammate's list, a project run, the judge
    carol = w["carol"]
    for sess in (s, other):
        assert not access.readable_sessions(carol, brain=True).filter(pk=sess.pk).exists()
        assert readers.project_reader_ids(sess) == set()
    listed = client(carol).get("/api/brain/workspaces/acme/projects/supply/sessions/?tiers=core,adjacent,candidate")
    assert listed.status_code == 200 and listed.json() == []
    run = BrainRun(capability=w["proj"], subject_type="project", subject=str(w["supply"].pk), purpose="learn")
    assert not reading.eligible_for(run).filter(session__in=[s, other]).exists()
    # once everyone in it agrees, the same link opens the leg: consent governs the use, not the link
    agree(w["alice"], "project")
    agree(w["bob"], "project")
    assert access.readable_sessions(carol, brain=True).filter(pk=s.pk).exists()
    assert reading.eligible_for(run).filter(session=s).exists()


def test_a_session_someone_took_out_of_learning_is_not_linked(w):
    from apps.brain import consent

    s = session(w, activity=EDIT)
    consent.exclude(w["alice"], sources.for_session(s))
    assert associate.associate(sources.for_session(s)) is False
    assert link_of(s, w["supply"]) is None
    assert associate.proposals_for([s]) == {s.pk: []}


@pytest.mark.parametrize("metadata,field", [
    ({rr.METADATA_KEY: ["sensitive-data"]}, None), ({}, "content_deleted_at"), ({"brain_run": {"run": 1}}, None)])
def test_a_sealed_session_is_never_linked_nor_proposed_nor_seeds(w, metadata, field):
    from apps.brain.models import BRAIN_RUN_KEY

    metadata = {BRAIN_RUN_KEY: {"run": 1}} if "brain_run" in metadata else metadata
    s = session(w, activity={"paths": {"connect-labs:sealed/dir": 4, **EDIT["paths"]},
                             "canopy": {"tasks": {"X-1": "write"}}}, metadata=metadata)
    if field:
        Session.objects.filter(pk=s.pk).update(**{field: timezone.now()})
        s.refresh_from_db()
    src = sources.for_session(s)
    task = AgentTask.objects.create(agent=w["lead"], title="t", project=w["supply"])
    Turn.objects.create(agent=w["lead"], origin=Turn.ORIGIN_EMAIL, prompt="x", idempotency_key=uuid.uuid4().hex,
                        canopy_session=s, raised_from_task=task)
    assert associate.associate(src) is False
    associate.run_due()
    assert not SourceLink.objects.filter(source__ref=str(s.pk)).exists()
    assert associate.proposals_for([s]) == {s.pk: []}
    associate.declare(src, w["supply"], tier="core", by_agent=w["lead"])
    assert "sealed/dir" not in associate.seed_signature(w["supply"], min_sessions=1).paths


# ---- what a session operated on ------------------------------------------------------------------

def _task(w, project=None, **kw):
    return AgentTask.objects.create(agent=w["lead"], title="t", project=project or w["supply"], **kw)


def test_a_task_of_the_project_changed_through_canopy_makes_core_and_one_read_adjacent(w):
    ProjectSignature.objects.all().delete()
    other = AgentProject.objects.create(agent=w["lead"], ext_id="P3", name="Other", handle="other")
    changed, read = _task(w), _task(w, other)
    s = look(session(w, activity={"canopy": {"tasks": {changed.key: "write", read.key: "read"}}}))
    assert (link_of(s, w["supply"]).tier, link_of(s, w["supply"]).how) == ("core", "signals")
    assert link_of(s, w["supply"]).evidence == [f"changed task {changed.key}"]
    assert link_of(s, other).tier == "adjacent"
    by_address = look(session(w, activity={"canopy": {"projects": {"acme/supply": "write", "other": "read"}}}))
    assert link_of(by_address, w["supply"]).tier == "core" and link_of(by_address, other).tier == "adjacent"


def test_a_sweep_across_the_board_makes_adjacent_and_reads_nothing(w):
    ProjectSignature.objects.all().delete()
    projects = [AgentProject.objects.create(agent=w["lead"], ext_id=f"P{9 + i}", name=f"p{i}", handle=f"p{i}")
                for i in range(associate.SPREAD + 1)]
    looked_at = AgentProject.objects.create(agent=w["lead"], ext_id="P30", name="seen", handle="seen")
    tasks = {_task(w, p).key: "write" for p in projects} | {_task(w, looked_at).key: "read"}
    s = look(session(w, activity={"canopy": {"tasks": tasks}}))
    assert {link_of(s, p).tier for p in projects} == {"adjacent"}
    assert link_of(s, looked_at) is None


def test_what_a_session_operated_on_never_links_a_personal_or_foreign_project(w):
    ProjectSignature.objects.all().delete()
    personal = AgentProject.objects.create(agent=w["lead"], ext_id="P2", name="Mine", handle="mine",
                                           visibility=AgentProject.PERSONAL, owner_user=w["alice"])
    other_ws = Workspace.objects.create(slug="other", display_name="Other", created_by=w["owner"])
    zed = Agent.objects.create(slug="zed", name="Zed", owner=w["owner"], workspace=other_ws)
    foreign = AgentProject.objects.create(agent=zed, ext_id="P1", name="Foreign", handle="foreign")
    t_personal, t_foreign = _task(w, personal), AgentTask.objects.create(agent=zed, title="t", project=foreign)
    s = look(session(w, activity={"canopy": {"tasks": {t_personal.key: "write", t_foreign.key: "write"},
                                             "projects": {"other/foreign": "write", "mine": "write"}}}))
    assert not SourceLink.objects.filter(source__ref=str(s.pk)).exists()


def test_operating_and_a_signature_merge_into_one_link_the_stronger_wins(w):
    s = session(w, title="supply review", activity={"canopy": {"tasks": {_task(w).key: "write"}}})
    (p,) = [x for x in associate.propose_signals(s, w["ws"].pk) if x.project == w["supply"]]
    assert p.tier == "core" and "supply" in p.evidence and any(e.startswith("changed task") for e in p.evidence)
    assert associate.propose_many([s])[s.pk] == associate.propose(s, w["ws"].pk)


# ---- seeding a signature for a project that has none ---------------------------------------------

def test_a_project_with_no_signature_is_seeded_from_what_it_names(w):
    ProjectSignature.objects.all().delete()
    w["supply"].repo_slug = "dimagi-internal/connect-labs"
    w["supply"].name = "Supply chain"
    w["supply"].save()
    task = _task(w, links=[{"label": "pr", "url": "https://github.com/dimagi-internal/connect-labs/pull/77"}])
    dispatched = session(w, activity={"prs": [{"repo": "dimagi-internal/connect-labs", "number": 78,
                                               "actions": ["created"]}]})
    Turn.objects.create(agent=w["lead"], origin=Turn.ORIGIN_EMAIL, prompt="x", idempotency_key=uuid.uuid4().hex,
                        canopy_session=dispatched, raised_from_task=task)
    w["supply"].member_agents.add(w["lead"])
    by_member = session(w, agent=w["lead"], activity={
        "repos": ["connect-labs"],
        "prs": [{"repo": "dimagi-internal/connect-labs", "number": 79, "actions": ["created"]},
                {"repo": "dimagi-internal/hal", "number": 5, "actions": ["created"]}]})
    from apps.canopy_sessions import activity as session_activity

    Session.objects.filter(pk=by_member.pk).update(activity_keys=session_activity.index_keys(by_member.activity))
    out = associate.run_due()
    assert out["seeded"] == 1
    sig = ProjectSignature.objects.get(project=w["supply"])
    assert (sig.repo, sig.remote) == ("connect-labs", "dimagi-internal/connect-labs")
    assert set(sig.prs) == {f"dimagi-internal/connect-labs#{n}" for n in (77, 78, 79)}
    assert {"supply", "supply chain"} <= set(sig.name_terms)
    assert associate.run_due()["seeded"] == 0                         # once: it has a signature now
    # a session that opened one of the project's PRs is now tied to it
    s = look(session(w, activity={"prs": [{"repo": "dimagi-internal/connect-labs", "number": 77,
                                           "actions": ["created"]}], "paths": {"connect-labs:x/y": 1}}))
    assert link_of(s, w["supply"]).tier in ("adjacent", "core")


def test_seeding_only_adds_and_a_shared_repo_lends_no_member_prs(w):
    w["sig"].repo, w["sig"].remote = "hand-set", ""
    w["sig"].save()
    w["supply"].repo_slug = "connect-labs"
    w["supply"].save()
    AgentProject.objects.create(agent=w["lead"], ext_id="P5", name="Twin", handle="twin", repo_slug="connect-labs")
    w["supply"].member_agents.add(w["lead"])
    s = session(w, agent=w["lead"], activity={"repos": ["connect-labs"], "prs": [
        {"repo": "dimagi-internal/connect-labs", "number": 90, "actions": ["created"]}]})
    from apps.canopy_sessions import activity as session_activity

    Session.objects.filter(pk=s.pk).update(activity_keys=session_activity.index_keys(s.activity))
    sig = associate.seed_from_project(w["supply"])
    assert sig.repo == "hand-set"                                     # a person's value stays
    assert "dimagi-internal/connect-labs#90" not in sig.prs           # the repo is two projects': no member PR
    assert "connect_labs/supply_chain" in sig.paths                   # nothing removed


def test_the_seed_pass_is_bounded(w, monkeypatch):
    ProjectSignature.objects.all().delete()
    for i in range(5):
        AgentProject.objects.create(agent=w["lead"], ext_id=f"P{40 + i}", name=f"n{i}", handle=f"n{i}")
    assert associate.seed_missing(limit=2) == 2
    assert ProjectSignature.objects.count() == 2


def test_one_session_failing_does_not_stop_the_pass(w, monkeypatch):
    first, second = session(w), session(w)
    BrainSource.objects.filter(session__in=[first, second]).delete()
    real = sources.for_session
    calls = []

    def flaky(s):
        calls.append(s.pk)
        if len(calls) == 1:
            raise RuntimeError("a race")
        return real(s)

    monkeypatch.setattr(sources, "for_session", flaky)
    out = associate.run_due()
    assert len(calls) >= 2 and out["made"] == len(calls) - 1


@pytest.mark.parametrize("path", [".github/workflows", "./.github/workflows/ci.yml", "/a/wt/.github/workflows/ci.yml"])
def test_a_directory_starting_with_a_dot_matches_itself(path):
    assert associate.path_matches(path, [".github/workflows"]) is True
