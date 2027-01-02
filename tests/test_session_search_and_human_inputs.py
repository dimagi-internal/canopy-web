"""T73 — walking EVERY session (`GET /canopy-sessions/search`, cursor-paged, with
q/repo/since/until), and T77 — reading only what people typed into one
(`GET /canopy-sessions/{id}/human-inputs`).

The bare list (`GET /canopy-sessions/`) keeps its shape: a plain array, waiting
and running first, capped at 500. The cursor walk is a separate route so the
list's existing callers (the web UI, the canopy CLI, MCP) are untouched.
"""
import datetime as dt
import importlib

import pytest
from django.apps import apps as live_apps
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import transcript_read
from apps.canopy_sessions.models import Message, RunnerBinding, Session
from apps.harness.models import Runner, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

T0 = dt.datetime(2026, 8, 1, tzinfo=dt.timezone.utc)


def _ctx(username="jj"):
    user = User.objects.create_user(username, f"{username}@dimagi.com", "pw")
    ws = Workspace.objects.create(slug=f"w-{username}", display_name="W", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    c = Client()
    c.force_login(user)
    return user, ws, c


def _runner(ws, user):
    return Runner.objects.create(name="laptop", workspace=ws, location=Runner.LOCAL,
                                 status=Runner.ONLINE, last_heartbeat_at=timezone.now(), owner=user)


def _web(ws, user, title, *, at):
    s = Session.objects.create(workspace=ws, created_by=user, origin=Session.ORIGIN_WEB, title=title)
    Session.objects.filter(pk=s.pk).update(created_at=at)
    return s


def _walk(c, query=""):
    seen, cursor, pages = [], None, 0
    while True:
        url = f"/api/canopy-sessions/search?{query}" + (f"&cursor={cursor}" if cursor else "")
        resp = c.get(url)
        assert resp.status_code == 200, resp.content
        body = resp.json()
        seen += [r["title"] for r in body["sessions"]]
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            return seen, pages


# --- T73: the cursor walk ---------------------------------------------------

def test_search_walks_every_session_newest_activity_first():
    user, ws, c = _ctx()
    for i in range(7):
        _web(ws, user, f"s{i}", at=T0 + dt.timedelta(days=i))
    seen, pages = _walk(c, "limit=3")
    assert seen == [f"s{i}" for i in range(6, -1, -1)]   # every one, once, newest first
    assert pages == 3


def test_search_order_is_total_when_activity_ties():
    user, ws, c = _ctx()
    for i in range(5):
        _web(ws, user, f"tie{i}", at=T0)                    # identical activity
    seen, _ = _walk(c, "limit=2")
    assert sorted(seen) == [f"tie{i}" for i in range(5)]   # no dupes, none lost
    assert len(seen) == 5


def test_search_reaches_past_the_list_cap():
    """The bug: the list stops at 500 and ignores offset. The walk does not stop."""
    user, ws, c = _ctx()
    Session.objects.bulk_create([
        Session(workspace=ws, created_by=user, origin=Session.ORIGIN_WEB, title=f"b{i}")
        for i in range(520)
    ])
    assert len(c.get("/api/canopy-sessions/?state=all&limit=1000").json()) == 500
    seen, _ = _walk(c, "limit=500")
    assert len(seen) == 520 and len(set(seen)) == 520


def test_search_activity_is_the_binding_then_newest_message():
    user, ws, c = _ctx()
    old_web = _web(ws, user, "web-with-recent-message", at=T0)
    Message.objects.create(session=old_web, turn_index=0, role=Message.USER, plaintext="hi")
    Message.objects.filter(session=old_web).update(created_at=T0 + dt.timedelta(days=5))
    disc = Session.objects.create(workspace=ws, origin=Session.ORIGIN_RUNNER, title="runner")
    RunnerBinding.objects.create(session=disc, runner=_runner(ws, user), session_key="k",
                                 last_interacted_at=T0 + dt.timedelta(days=9),
                                 live_seen_at=timezone.now())
    _web(ws, user, "plain", at=T0 + dt.timedelta(days=2))
    seen, _ = _walk(c, "limit=10")
    assert seen == ["runner", "web-with-recent-message", "plain"]


def test_search_since_until_window():
    user, ws, c = _ctx()
    for i in range(6):
        _web(ws, user, f"d{i}", at=T0 + dt.timedelta(days=i))
    seen, _ = _walk(c, "since=2026-08-02T00:00:00Z&until=2026-08-05T00:00:00Z")
    assert seen == ["d3", "d2", "d1"]                 # [since, until)
    naive, _ = _walk(c, "since=2026-08-05T00:00:00")   # no zone = UTC
    assert naive == ["d5", "d4"]


def test_search_q_matches_title_and_session_key():
    user, ws, c = _ctx()
    _web(ws, user, "Fix the Pagination bug", at=T0)
    _web(ws, user, "unrelated", at=T0)
    disc = Session.objects.create(workspace=ws, origin=Session.ORIGIN_RUNNER, title="by key")
    RunnerBinding.objects.create(session=disc, runner=_runner(ws, user),
                                 session_key="hal-pagination-1", live_seen_at=timezone.now())
    seen, _ = _walk(c, "q=pagination")
    assert sorted(seen) == ["Fix the Pagination bug", "by key"]   # matched on its session_key


def test_search_repo_matches_project_or_emdash_project():
    user, ws, c = _ctx()
    repo_chat = Session.objects.create(workspace=ws, created_by=user, project="canopy-web", title="repo chat")
    disc = Session.objects.create(workspace=ws, origin=Session.ORIGIN_RUNNER, title="runner")
    RunnerBinding.objects.create(session=disc, runner=_runner(ws, user), session_key="k",
                                 emdash_project="canopy-web", live_seen_at=timezone.now())
    _web(ws, user, "other", at=T0)
    titles = {r["id"] for r in c.get("/api/canopy-sessions/search?repo=Canopy-Web").json()["sessions"]}
    assert titles == {str(repo_chat.id), str(disc.id)}


def test_search_defaults_to_all_states_and_honours_state():
    user, ws, c = _ctx()
    _web(ws, user, "live", at=T0)
    gone = _web(ws, user, "archived", at=T0)
    Session.objects.filter(pk=gone.pk).update(status=Session.ARCHIVED)
    assert {r["title"] for r in c.get("/api/canopy-sessions/search").json()["sessions"]} == {"live", "archived"}
    assert [r["title"] for r in c.get("/api/canopy-sessions/search?state=active").json()["sessions"]] == ["live"]
    assert c.get("/api/canopy-sessions/search?state=bogus").status_code == 422


def test_search_rejects_a_forged_cursor():
    _user, _ws, c = _ctx()
    assert c.get("/api/canopy-sessions/search?cursor=not-a-cursor").status_code == 422


def test_search_is_tenant_scoped():
    user, ws, c = _ctx()
    _web(ws, user, "mine", at=T0)
    other, ows, _ = _ctx("other")
    _web(ows, other, "theirs", at=T0)
    seen, _ = _walk(c)
    assert seen == ["mine"]


def test_bare_list_shape_is_unchanged_and_takes_the_filters():
    user, ws, c = _ctx()
    _web(ws, user, "alpha", at=T0)
    _web(ws, user, "beta", at=T0 + dt.timedelta(days=3))
    body = c.get("/api/canopy-sessions/").json()
    assert isinstance(body, list) and {r["title"] for r in body} == {"alpha", "beta"}
    assert [r["title"] for r in c.get("/api/canopy-sessions/?q=alp").json()] == ["alpha"]
    assert [r["title"] for r in c.get("/api/canopy-sessions/?since=2026-08-02T00:00:00Z").json()] == ["beta"]


# --- T77: human inputs --------------------------------------------------------

def _msg(s, i, role, text, **kw):
    return Message.objects.create(session=s, turn_index=i, role=role, plaintext=text,
                                  content={"text": text}, **kw)


def test_human_inputs_are_only_what_a_person_typed():
    user, ws, c = _ctx()
    s = _web(ws, user, "chat", at=T0)
    _msg(s, 0, Message.USER, "please fix the list")
    _msg(s, 1, Message.ASSISTANT, "on it")
    _msg(s, 2, Message.TOOL_USE, "Bash")
    _msg(s, 3, Message.TOOL_RESULT, "ok")
    _msg(s, 4, Message.SYSTEM, "compacted")
    _msg(s, 5, Message.USER, "<task-notification> Monitor event: deploy done")   # harness record
    _msg(s, 6, Message.USER, "thanks, ship it")
    body = c.get(f"/api/canopy-sessions/{s.id}/human-inputs").json()
    assert [m["plaintext"] for m in body["messages"]] == ["please fix the list", "thanks, ship it"]
    assert body["next_cursor"] is None
    assert body["source"] == "transcript"


def test_human_inputs_exclude_program_prompts_but_keep_chat_sends():
    user, ws, c = _ctx()
    s = _web(ws, user, "chat", at=T0)
    Turn.objects.create(chat_session=s, origin="canopy_scheduler", prompt="/hal:turn",
                        idempotency_key="sched:1", workspace=ws)
    Turn.objects.create(chat_session=s, origin="canopy_web_chat", prompt="what changed?",
                        idempotency_key=f"chat:{s.id}:1", workspace=ws, initiator_user=user)
    _msg(s, 0, Message.USER, "/hal:turn")
    _msg(s, 1, Message.USER, "what changed?")
    _msg(s, 2, Message.USER, "/hal:turn", author={"name": "JJ", "user_id": user.id})   # a person, by marker
    body = c.get(f"/api/canopy-sessions/{s.id}/human-inputs").json()
    assert [m["turn_index"] for m in body["messages"]] == [1, 2]


def _command(name, args):
    return f"<command-message>{name}</command-message>\n<command-name>/{name}</command-name>\n<command-args>{args}</command-args>"


def test_a_command_a_schedule_sent_is_nobodys_typing_and_a_persons_is():
    """Claude Code stores a command in tags, so a schedule's never read as the prompt it was: its session counted as a person's."""
    user, ws, _c = _ctx()
    s = _web(ws, user, "chat", at=T0)
    Turn.objects.create(chat_session=s, origin="canopy_scheduler", prompt="/ada:brain-findings all: take <one>\n\nthen stop",
                        idempotency_key="sched:1", workspace=ws)
    Turn.objects.create(chat_session=s, origin="canopy_web_chat", prompt="/ada:turn now", idempotency_key=f"chat:{s.id}:1",
                        workspace=ws, initiator_user=user)
    sent = _msg(s, 0, Message.USER, _command("ada:brain-findings", "all: take <one>\n\nthen stop"))
    other = _msg(s, 640, Message.USER, _command("ada:brain-findings", "only the first"))
    persons = _msg(s, 1280, Message.USER, _command("ada:turn", "now"))
    assert transcript_read.mark_typed(s, [0, 640, 1280]) == 2
    assert set(s.messages.filter(typed=True)) == {other, persons}

    # What was stored before is judged again. (Delete this half once a deploy has run 0104.)
    s.messages.update(typed=True)
    importlib.import_module("apps.canopy_sessions.migrations.0104_scheduled_commands_not_typed").untype(live_apps, None)
    assert set(s.messages.filter(typed=False)) == {sent}


def test_a_schedules_command_is_still_nobodys_typing_once_its_session_is_closed():
    """A closed session's binding holds no key, so only the turn's own link says what started it."""
    user, ws, _c = _ctx()
    s = _web(ws, user, "run", at=T0)
    agent = Agent.objects.create(slug="ada", name="Ada", email="ada@x.org", workspace=ws)
    Turn.objects.create(agent=agent, canopy_session=s, origin="canopy_scheduler", prompt="/ada:turn now", idempotency_key="sched:1", workspace=ws)
    row = _msg(s, 0, Message.USER, _command("ada:turn", "now"), typed=True)
    importlib.import_module("apps.canopy_sessions.migrations.0105_scheduled_commands_of_closed_sessions").untype(live_apps, None)
    row.refresh_from_db()
    assert row.typed is False


def test_human_inputs_page_forward_with_a_cursor():
    user, ws, c = _ctx()
    s = _web(ws, user, "chat", at=T0)
    for i in range(12):
        _msg(s, 2 * i, Message.USER, f"ask {i}")
        _msg(s, 2 * i + 1, Message.TOOL_RESULT, f"result {i}")
    got, after = [], None
    while True:
        url = f"/api/canopy-sessions/{s.id}/human-inputs?limit=5" + (f"&after={after}" if after is not None else "")
        body = c.get(url).json()
        got += [m["plaintext"] for m in body["messages"]]
        after = body["next_cursor"]
        if after is None:
            break
    assert got == [f"ask {i}" for i in range(12)]


def test_human_inputs_fall_back_to_the_runner_tail():
    user, ws, c = _ctx()
    disc = Session.objects.create(workspace=ws, origin=Session.ORIGIN_RUNNER, title="local")
    RunnerBinding.objects.create(
        session=disc, runner=_runner(ws, user), session_key="k", live_seen_at=timezone.now(),
        tail=[{"role": "user", "text": "hello agent"}, {"role": "assistant", "text": "hi"},
              {"role": "user", "text": "<system-reminder> x"}],
    )
    body = c.get(f"/api/canopy-sessions/{disc.id}/human-inputs").json()
    assert [m["plaintext"] for m in body["messages"]] == ["hello agent"]
    assert body["source"] == "tail" and body["next_cursor"] is None


def test_human_inputs_follow_the_session_access_rule():
    user, ws, c = _ctx()
    s = _web(ws, user, "chat", at=T0)
    _msg(s, 0, Message.USER, "secret")
    _other, _ows, c2 = _ctx("other")
    assert c2.get(f"/api/canopy-sessions/{s.id}/human-inputs").status_code == 404


# --- provenance: what the transcript record says, not what the text looks like ---
#
# Real record shapes from session "c-run-the-ddd-loop-for-supply-5126" (the
# Supply DDD loop), trimmed. The endpoint returned 51 rows there against 22
# typed prompts: the extras were the agent's own ScheduleWakeup fires, a skill
# body and a compaction summary — all `type: "user"` records.

import canopy_transcript as ct  # noqa: E402

from apps.canopy_sessions import transcript_ingest  # noqa: E402

_SKILL_ID = "toolu_019YSB9iTAYw5QYH9FM1kNfd"
_WAKEUP_PROMPT = ("Continue the DDD run supply-sophie-unanswered-round-2026-10-02-002: check "
                  "`watchdog check <run_id> fixer:batch0` for the batch0 fixer; when it finishes, "
                  "push/PR/merge/deploy, post narrative v7.")


def _supply_records():
    typed = lambda text: {"type": "user", "isSidechain": False, "promptSource": "typed",  # noqa: E731
                          "turnOrigin": "human", "origin": {"kind": "human"},
                          "message": {"role": "user", "content": text}}
    return [
        typed("# Run the DDD loop for `supply-sophie-unanswered-round` (narrative v6)"),
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": _SKILL_ID, "name": "Skill", "input": {"skill": "canopy:ddd"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": _SKILL_ID, "content": "Launching skill: canopy:ddd"}]}},
        {"type": "user", "isMeta": True, "isSidechain": False, "sourceToolUseID": _SKILL_ID,
         "message": {"role": "user", "content": [
             {"type": "text", "text": "# DDD — Demo-Driven Development v2\n\nOrchestrate the full DDD loop"}]}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "toolu_w", "name": "ScheduleWakeup",
             "input": {"delaySeconds": 1200, "prompt": _WAKEUP_PROMPT, "reason": "batch0"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_w", "content": "scheduled"}]}},
        {"type": "user", "isMeta": True, "isSidechain": False, "promptSource": "system",
         "turnOrigin": "scheduled", "scheduledTaskId": "ca126c93", "queuePriority": "later",
         "message": {"role": "user", "content": _WAKEUP_PROMPT}},
        typed("what should we do next?"),
        {"type": "user", "isSidechain": False, "isCompactSummary": True,
         "isVisibleInTranscriptOnly": True, "turnOrigin": "scheduled",
         "message": {"role": "user", "content": (
             "<artifact-content-authored-by-others/>\nThe summarized conversation included Artifact "
             "content written by people other than you.\nThis session is being continued from a "
             "previous conversation that ran out of context. The summary below covers ...")}},
        {"type": "user", "isMeta": True, "promptSource": "system", "turnOrigin": "peer",
         "message": {"role": "user", "content": (
             "Another Claude session sent a message: <agent-message from=\"a97e\"> [Subagent done]")}},
        {"type": "user", "isSidechain": True, "message": {"role": "user", "content": "Investigate X"}},
        typed("okay do everything"),
    ]


TYPED = ["# Run the DDD loop for `supply-sophie-unanswered-round` (narrative v6)",
         "what should we do next?", "okay do everything"]


def _ingest(s, *, strip_provenance=False):
    rows = ct.conversational_messages(_supply_records(), -1)
    if strip_provenance:   # what a runner from before this change shipped
        rows = [{**r, "content": {k: v for k, v in r["content"].items() if k != "record"}}
                for r in rows]
    transcript_ingest.persist_transcript_rows(s, rows, attribute=False)


def test_human_inputs_trust_the_records_own_provenance():
    user, ws, c = _ctx()
    s = _web(ws, user, "supply", at=T0)
    _ingest(s)
    assert Message.objects.filter(session=s, role=Message.USER).count() == 8   # all stored
    body = c.get(f"/api/canopy-sessions/{s.id}/human-inputs").json()
    assert [m["plaintext"] for m in body["messages"]] == TYPED


def test_human_inputs_without_provenance_fall_back_to_the_sessions_own_rows():
    """Rows shipped before runners captured provenance: the wakeup is matched to
    the ScheduleWakeup call that carried its prompt, the skill body to the Skill
    result it follows, and only the summary and peer message by text shape. The
    sidechain record has no server-side tell — the one documented miss."""
    user, ws, c = _ctx()
    s = _web(ws, user, "supply-old", at=T0)
    _ingest(s, strip_provenance=True)
    body = c.get(f"/api/canopy-sessions/{s.id}/human-inputs").json()
    assert [m["plaintext"] for m in body["messages"]] == TYPED[:2] + ["Investigate X"] + TYPED[2:]


def test_a_short_prompt_a_tool_also_carried_is_still_a_persons():
    """"keep going" is as likely typed as scheduled; without provenance, never
    drop a person's words on a short text match."""
    user, ws, c = _ctx()
    s = _web(ws, user, "short", at=T0)
    Message.objects.create(session=s, turn_index=0, role=Message.TOOL_USE, content={
        "id": "t", "name": "ScheduleWakeup", "input": {"prompt": "keep going"}})
    _msg(s, 64, Message.USER, "keep going")
    body = c.get(f"/api/canopy-sessions/{s.id}/human-inputs").json()
    assert [m["plaintext"] for m in body["messages"]] == ["keep going"]


def test_provenance_beats_a_misleading_text():
    """A typed prompt that QUOTES a compaction summary is still typed when the
    record says so; a skill body with no tell-tale prefix is still a skill body."""
    user, ws, c = _ctx()
    s = _web(ws, user, "quote", at=T0)
    quoted = "why did it say 'This session is being continued from a previous conversation'?"
    Message.objects.create(session=s, turn_index=0, role=Message.USER, plaintext=quoted,
                           content={"text": quoted, "record": {"prompt_source": "typed"}})
    Message.objects.create(session=s, turn_index=64, role=Message.USER, plaintext="Do a turn of work as Hal.",
                           content={"text": "Do a turn of work as Hal.", "record": {"meta": True}})
    body = c.get(f"/api/canopy-sessions/{s.id}/human-inputs").json()
    assert [m["plaintext"] for m in body["messages"]] == [quoted]


def test_the_chat_is_told_which_lines_no_person_typed():
    """`MessageOut.automatic`: the chat draws a wake-up, a skill body or a summary
    on the person's side but not as their words. Only the server's judgement says
    so; every line a person typed stays unflagged."""
    user, ws, c = _ctx()
    s = _web(ws, user, "supply-chat", at=T0)
    _ingest(s)
    body = c.get(f"/api/canopy-sessions/{s.id}").json()
    users = [m for m in body["messages"] if m["role"] == Message.USER]
    assert [m["plaintext"] for m in users if not m["automatic"]] == TYPED
    assert sum(bool(m["automatic"]) for m in users) == len(users) - len(TYPED)
    # True or null, never false: an unflagged line is the person's.
    assert {m["automatic"] for m in body["messages"]} == {True, None}


def test_a_send_not_yet_judged_is_never_automatic():
    from apps.canopy_sessions.transcript_read import is_automatic

    unsaved = Message(role=Message.USER, plaintext="hi", content={"text": "hi"})
    unsaved.pk = "transient:abc"
    assert not is_automatic(unsaved)


_MODEL_ROW = ("<command-name>/model</command-name>\n            <command-message>model</command-message>\n"
              "            <command-args>opus</command-args>")


def test_the_runners_model_switch_is_not_a_persons_words():
    """The ACP adapter re-applies the claim's model at every resumed turn, which
    Claude Code records as a `/model` row with empty provenance flags. It is not
    something the person typed, before it is judged or after (a row stored as
    typed before this rule is still drawn as automatic)."""
    from apps.canopy_sessions import transcript_read

    user, ws, c = _ctx()
    s = _web(ws, user, "model-switch", at=T0)
    switch = Message.objects.create(session=s, turn_index=0, role=Message.USER,
                                    plaintext=_MODEL_ROW, content={"record": {}})
    Message.objects.create(session=s, turn_index=1, role=Message.USER, plaintext="yes ship it",
                           content={"record": {"turn_origin": "human", "prompt_source": "sdk"}})
    transcript_read.mark_typed(s, [0, 1])
    switch.refresh_from_db()
    assert switch.typed is False
    body = c.get(f"/api/canopy-sessions/{s.id}/human-inputs").json()
    assert [m["plaintext"] for m in body["messages"]] == ["yes ship it"]

    Message.objects.filter(pk=switch.pk).update(typed=True)
    switch.refresh_from_db()
    assert transcript_read.is_automatic(switch) is True
    # A /model the person ran with other words after it is not just a switch.
    assert transcript_read.is_model_switch(_MODEL_ROW + " and also fix the list") is False
