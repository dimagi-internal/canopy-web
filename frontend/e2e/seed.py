"""E2E seed: a user + an authenticated session + the echo agent with a project,
a spread of tasks and one pending action. Writes the session key to .auth/session.txt for
Playwright to use as a cookie. Run via `manage.py shell -c` from the repo root."""
import datetime as dt
import os

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore

from apps.agents.models import (
    Agent, AgentProject, AgentSkill, AgentSync, AgentTask, AgentTaskAction,
)
from apps.reviews.models import ReviewRequest
from apps.workspaces import services as wsvc

FLEET_AUDIT_RUN_ID = "ada-fleet-audit-2026-07-14"
FLEET_AUDIT_BATCH = "fleet-audit-2026-07-14"

User = get_user_model()
user, _ = User.objects.get_or_create(username="e2e", defaults={"email": "e2e@dimagi.com"})

# Agents are workspace-scoped: give the e2e user a workspace + membership and
# assign Echo to it (mirrors production, where register() assigns a workspace),
# so /w/<slug>/agents resolves and the frontend switcher/redirects work.
ws = wsvc.ensure_default_workspace()  # slug "dimagi"; owner = first user (the e2e user)
if ws is not None:
    wsvc.ensure_member(ws, user)

a, _ = Agent.objects.update_or_create(slug="echo", defaults=dict(
    name="Echo", email="echo@dimagi-ai.com", description="Marketing agent for Connect.",
    persona="Email-driven marketing agent.", workspace=ws))
a.tasks.all().delete()
a.task_actions.all().delete()
a.projects.all().delete()
# A project with the deliverable the agent recorded on it — project links are
# where a work product used to live.
p1 = AgentProject.objects.create(
    agent=a, ext_id="P1", name="Connect stories",
    outcome="Three publishable field stories for the Connect site.",
    links=[{"label": "Demo story RUWOYD", "url": "https://docs.google.com/document/d/wp1/edit"}])


def t(**k):
    # A task's order is its `rank`; `position` is only a read-only view of it now.
    if "position" in k:
        k["rank"] = k.pop("position")
    return AgentTask.objects.create(agent=a, **k)


t(ext_id="t1", title="ZEGCAWIS polio AFP story", next_action="Get consent to interview the FLW",
  status="suggested", owner="Matt", assigned="Matt", confidence="high",
  rationale="Strong near-miss; timely AFP detection fed national surveillance.",
  source_url="https://example.com/zegcawis", position=0)
t(ext_id="t2", title="Brand-voice loop", next_action="Propose a draft to edits design",
  status="suggested", owner="Amie", assigned="Echo", confidence="low",
  rationale="Learn the house voice from edits.", position=1)
t(ext_id="t3", title="PRIDE cholera story", next_action="Run the interview",
  status="in_progress", owner="Matt", assigned="Sarvesh", position=2, project=p1)
t(ext_id="t4", title="Ideas backlog upkeep", next_action="Append new ideas",
  status="in_progress", owner="Matt", assigned="Echo", position=3, project=p1)
t(ext_id="t5", title="Agent workspace shipped", next_action="", status="done",
  owner="Jonathan", assigned="Echo", position=4)
AgentTaskAction.objects.create(agent=a, task=a.tasks.get(ext_id="t4"), action="nudge",
                               status="pending", by="jonathan@dimagi.com")
# An applied action carries the outcome Echo recorded — surfaced on the card's
# "last:" line and in the activity stream.
AgentTaskAction.objects.create(
    agent=a, task=a.tasks.get(ext_id="t5"), action="done", status="applied",
    by="jonathan@dimagi.com", result_note="Shipped the agent workspace board.",
    applied_at=dt.datetime(2026, 6, 17, 14, 30, tzinfo=dt.timezone.utc))

a.syncs.all().delete()
a.skills.all().delete()
AgentSync.objects.create(
    agent=a, period_start=dt.datetime(2026, 6, 3, tzinfo=dt.timezone.utc),
    period_end=dt.datetime(2026, 6, 17, tzinfo=dt.timezone.utc), title="Manager sync 1",
    summary="First two weeks.", doc_url="https://docs.google.com/document/d/syncdoc/edit",
    self_grades={"work": "C+", "skills": "B-"}, source="manager-sync")
AgentSkill.objects.create(
    agent=a, name="email-communicator", description="Send and receive email as Echo.",
    url="https://github.com/dimagi-internal/echo/blob/main/skills/email-communicator/SKILL.md")
# A launchable skill so the phone composer has a human entry point to render; the
# one above stays non-launchable so the composer's filter has something to drop.
AgentSkill.objects.create(
    agent=a, name="story-ideation", description="Generate Connect story ideas.",
    launchable=True, args_hint="topic (optional)",
    url="https://github.com/dimagi-internal/echo/blob/main/skills/story-ideation/SKILL.md")

# An open emdash session the runner reported — drives /supervisor's Open sessions
# section. status ONLINE + a fresh heartbeat so GET /api/harness/sessions includes it.
# Nothing heartbeats this laptop during the suite (the fake runner is its own runner), and
# a runner reads stale 90 s after its last beat, so its beat is set to hold for the whole
# run: otherwise whether /supervisor shows it online depends on how long earlier specs took.
from apps.harness.models import Runner
from apps.canopy_sessions.models import Session as CanopySession, RunnerBinding, SessionParticipant
from django.utils import timezone as _tz
_runner = Runner.objects.create(
    name="e2e-mbp", kind=Runner.EMDASH, host="e2e-host", owner=user, workspace=ws,
    status=Runner.ONLINE, last_heartbeat_at=_tz.now() + dt.timedelta(hours=6),
    capabilities={"projects": ["canopy-web"]}, ready=False, ready_note="emdash CDP unreachable",
)
# harness.EmdashSession was absorbed into canopy_sessions: the session itself, plus a
# RunnerBinding holding the live runner pointer (`emdash_task` → `session_key`). This
# seed still imported the deleted model, which raised at import time and took the WHOLE
# e2e suite down — every spec, not just the supervisor one.
_session = CanopySession.objects.create(
    workspace=ws, project="canopy-web",
    status=CanopySession.ACTIVE, origin=CanopySession.ORIGIN_RUNNER,
)
RunnerBinding.objects.create(
    session=_session, runner=_runner, session_key="cloud-runner",
    status="in_progress", last_interacted_at=_tz.now(),
)

# A fleet-audit findings review — a run-child gate whose run_id is NOT a DDD run id
# (nothing else in the system references it). It must render standalone: no DDD rail,
# and no narrative conjured out of its run_id. Mirrors what Ada posts.
ReviewRequest.objects.filter(run_id=FLEET_AUDIT_RUN_ID).delete()
fleet_audit = ReviewRequest.objects.create(
    owner=user,
    workspace=ws,
    run_id=FLEET_AUDIT_RUN_ID,
    narrative_slug=None,  # create_review stores NULL for a run-child gate
    version=0,
    gate="product_findings",
    visibility="link",
    request_json={
        "run_id": FLEET_AUDIT_RUN_ID,
        "gate": "product_findings",
        "iteration": 1,
        "clusters": [
            {
                "id": "hal-inbox",
                "title": "hal: discard 81 junk/stale unread emails (of 82 total)",
                "severity": "high",
                "fix_kind": "mechanical",
                "suggested_fix": "All 81 are automated or older than 1 week.",
            }
        ],
    },
)

# Ada's fleet audit as ASKS ON TASKS — an ask is a property of a task
# (`AgentTask.{ask_kind,ask_body,ask_closed_at}`), not a model of its own. Open
# asks in her queue, each running work on another agent when approved (the
# manager case: `on_approve` target_agent != self). hal must exist for that to
# resolve.
ada_agent, _ = Agent.objects.update_or_create(slug="ada", defaults=dict(
    name="Ada", email="ada@dimagi-ai.com", description="Fleet conductor.",
    persona="Conducts the fleet.", workspace=ws))
Agent.objects.update_or_create(slug="hal", defaults=dict(
    name="Hal", email="hal@dimagi-ai.com", description="Inbox agent.",
    persona="Triages email.", workspace=ws))
# Narrowed to this batch's own rows, not `ada_agent.tasks.all().delete()`:
# AgentTask is the SAME table ordinary board tasks live in, so an unscoped delete
# here would also wipe any of Ada's non-ask tasks.
ada_agent.tasks.filter(origin="api", batch_key__startswith="fleet-audit").delete()
AgentTask.objects.create(
    agent=ada_agent, ext_id="fa-hal-inbox", ask_kind=AgentTask.ASK_REVIEW,
    origin="api", batch_key=FLEET_AUDIT_BATCH,
    idempotency_key="fa-hal-inbox", title="hal: discard 81 junk/stale unread emails",
    ask_body="All 81 are automated or older than 1 week.",
    on_approve=[{"target_agent": "hal", "prompt": "/hal:turn", "origin": "email"}],
)
AgentTask.objects.create(
    agent=ada_agent, ext_id="fa-lily", ask_kind=AgentTask.ASK_REVIEW,
    origin="api", batch_key=FLEET_AUDIT_BATCH,
    idempotency_key="fa-lily", title="hal: ONE buried HUMAN email — Lily Olson",
    ask_body="A real person who never got an answer.",
    on_approve=[{"target_agent": "hal", "prompt": "/hal:turn --thread lily", "origin": "email"}],
)
# A QUESTION ask — the other kind. Its card is the only thing that renders the
# answer input, and without one seeded the placeholder-contrast guard had nothing
# to inspect and passed while the bug was live. (Verified: reintroducing the
# invisible-placeholder class now turns that test red.)
AgentTask.objects.create(
    agent=ada_agent, ext_id="fa-question", ask_kind=AgentTask.ASK_QUESTION,
    origin="api", batch_key=FLEET_AUDIT_BATCH,
    idempotency_key="fa-question", title="hal: should the 81 be archived or deleted?",
    ask_body="Archiving is reversible; deleting is not.",
    on_approve=[{"target_agent": "hal", "prompt": "/hal:turn", "origin": "email"}],
)
# A settled card from an OLDER sitting. Tasks are never deleted, so this is what
# accumulates: the unfiltered view must keep it out of the way of the open ones.
# Deliberately in a different batch, so the batch-permalink tests don't see it.
AgentTask.objects.create(
    agent=ada_agent, ext_id="fa-old-settled", ask_kind=AgentTask.ASK_REVIEW,
    origin="api", batch_key="fleet-audit-2026-06-30",
    idempotency_key="fa-old-settled", title="hal: an old finding nobody needs to see again",
    ask_body="Long since declined.", status=AgentTask.DECLINED, ask_closed_at=_tz.now(),
)

# ── Tasks a browser test changes: one per test, one copy per attempt ─────────
#
# A test that decides an ask or finishes a task cannot run again on the same row, and the
# rows other tests read must stay as seeded. So each such test gets its own task, and a CI
# retry (`seeded()` in e2e/fixtures.ts) takes the next copy: "<title>", then "<title> (r1)".
TASK_ATTEMPTS = 2  # = SEEDED_ATTEMPTS below and in e2e/fixtures.ts
ada_agent.tasks.filter(ext_id__startswith="e2e-").delete()
a.tasks.filter(ext_id__startswith="e2e-").delete()
for _r in range(TASK_ATTEMPTS):
    _sfx, _tag = ("", "") if _r == 0 else (f" (r{_r})", f"-r{_r}")
    for _ext, _kind, _title, _body in [
        ("e2e-start", AgentTask.ASK_REVIEW, "e2e: a review to start now", "Start it now."),
        ("e2e-answer", AgentTask.ASK_QUESTION, "e2e: a question to answer", "Archive or delete?"),
        ("e2e-decline", AgentTask.ASK_REVIEW, "e2e: a review to decline", "Decline it."),
    ]:
        AgentTask.objects.create(
            agent=ada_agent, ext_id=_ext + _tag, ask_kind=_kind, origin="api",
            idempotency_key=_ext + _tag, title=_title + _sfx, ask_body=_body,
            on_approve=[{"target_agent": "hal", "prompt": "/hal:turn", "origin": "email"}],
        )
    AgentTask.objects.create(agent=a, ext_id="e2e-done" + _tag, title="e2e: a task to mark done" + _sfx,
                             status="in_progress", owner="Matt", assigned="Echo")

# ── Multiplayer: a SECOND human, and one chat session they both open ──────────
#
# Presence and the co-edited draft are only meaningful between two DIFFERENT
# users: "nobody else here", "Another teammate is editing…" and "take over" are
# all statements about somebody who is not you. A suite with one identity can
# open two browsers and still never exercise any of it — which is why none of
# this had an e2e test before.
mp_user, _ = User.objects.get_or_create(
    username="e2e2", defaults={"email": "e2e2@dimagi.com", "first_name": "Robin",
                               "last_name": "Sharma"})
if ws is not None:
    wsvc.ensure_member(ws, mp_user)
# Give the first user a display name too, so the presence chips render distinct
# initials rather than two identical blanks.
if not user.first_name:
    user.first_name, user.last_name = "Alex", "Kim"
    user.save(update_fields=["first_name", "last_name"])

# ACE, so the fleet the multiplayer tests drive matches the real one.
Agent.objects.update_or_create(slug="ace", defaults=dict(
    name="ACE", email="ace@dimagi-ai.com", description="AI Connect Engine.",
    persona="Runs the Connect opportunity lifecycle.", workspace=ws))

_hal = Agent.objects.get(slug="hal")
# `access.visible_session_q` (the sole ACL, apps/canopy_sessions/access.py) has
# no "workspace owner may open any web session" leg — leg 1 is the creator,
# leg 2 an explicit `SessionParticipant`, and legs 3/4 apply only to
# `origin=ORIGIN_RUNNER`. A web session with neither `created_by` nor a
# participant row is invisible to EVERYONE, e2e user included, so both
# identities need an explicit way in.
mp_session = CanopySession.objects.create(
    workspace=ws, agent=_hal, title="Multiplayer e2e", created_by=user,
    status=CanopySession.ACTIVE, origin=CanopySession.ORIGIN_WEB,
)
SessionParticipant.objects.create(session=mp_session, user=mp_user, role=SessionParticipant.EDITOR)
# A participant still sends only as far as the agent's access list lets them, so the second
# person is on Hal's: without it their composer is refused, and every multiplayer test that
# types as them fails on the refusal instead of testing the room.
from apps.agents import roles as _agent_roles
from apps.agents.models import AgentGrant
AgentGrant.objects.filter(agent=_hal, kind=AgentGrant.PERSON, user=mp_user).delete()
AgentGrant.objects.create(agent=_hal, kind=AgentGrant.PERSON, user=mp_user, role=_agent_roles.READ_WRITE)

# The supervisor feed: sessions that finished a turn and are waiting for the next
# prompt. One web chat (its reply lives in Message rows) and one emdash task
# nobody has opened (its reply lives only in the runner-reported tail) — the two
# sources `services.last_reply_of` reads.
from apps.canopy_sessions.models import Message as CanopyMessage
feed_web = CanopySession.objects.create(
    workspace=ws, agent=_hal, title="Fix the flaky supervisor test", created_by=user,
    status=CanopySession.ACTIVE, origin=CanopySession.ORIGIN_WEB,
)
for _i, (_role, _text) in enumerate([
    ("user", "The supervisor e2e is flaky on CI — find out why and fix it."),
    ("assistant",
     "## Fixed\n\nThe flake was a **timezone bug** in `relativeTime`: CI runs in UTC, so a "
     "session from 23:30 local read as *tomorrow*.\n\n- Pinned the clock in the spec\n"
     "- Added a unit test for the midnight edge\n\nPR is green. **Merge it?**"),
]):
    CanopyMessage.objects.create(session=feed_web, turn_index=_i, role=_role,
                                 plaintext=_text, content={"text": _text})
feed_runner = CanopySession.objects.create(
    workspace=ws, project="canopy-web", title="labs-perf-audit",
    status=CanopySession.ACTIVE, origin=CanopySession.ORIGIN_RUNNER,
)
RunnerBinding.objects.create(
    session=feed_runner, runner=_runner, session_key="labs-perf-audit", status="idle",
    agent_status="awaiting-input", last_interacted_at=_tz.now() - dt.timedelta(minutes=12),
    # Reported just now, as a real report stamps it — without this `unseen_q`
    # (staleness.py) archives it on read and it never reaches the feed.
    live_seen_at=_tz.now(),
    tail=[
        {"role": "user", "text": "Why is the audit page slow?"},
        {"role": "assistant", "text":
            "Two N+1 queries on the visit table — **4.1s → 0.3s** after `select_related`. "
            "Want me to open the PR, or check the export path first?"},
    ],
)


def _mint(u):
    st = SessionStore()
    st["_auth_user_id"] = str(u.pk)
    st["_auth_user_backend"] = settings.AUTHENTICATION_BACKENDS[0]
    st["_auth_user_hash"] = u.get_session_auth_hash()
    st.set_expiry(24 * 3600)
    st.save()
    return st.session_key


session_key = _mint(user)
mp_session_key = _mint(mp_user)

# Both people already set up their vault key, so the one-time sign-in step
# (VaultSetupGate) does not stand in front of every page under test.
from apps.passkeys.models import UserVaultKeyset

for _person in (user, mp_user):
    UserVaultKeyset.objects.get_or_create(
        user=_person, defaults={"public_jwk": {"kty": "EC", "crv": "P-256", "x": "e2e", "y": "e2e"}})

# People for vault-new-key.spec.ts and app-encryption.spec.ts, one per scenario because each replaces their key.
# Each already holds a key sealed by a passphrase nobody knows (random ciphertext of
# the real shape): they have lost it, which is the state that screen is for.
import base64

from apps.canopy_sessions.models import SessionKey, SessionKeyWrap
from apps.passkeys.models import Passkey


def _b64u(n):
    return base64.urlsafe_b64encode(os.urandom(n)).rstrip(b"=").decode()


# A copy of each for every attempt a test may make (fixtures.ts `seeded`): a retry runs on
# `<name>-r1`, since the first attempt has already replaced `<name>`'s key.
SEEDED_ATTEMPTS = 2
_lost_jwk = {"kty": "EC", "crv": "P-256", "x": _b64u(32), "y": _b64u(32)}
vault_sessions = {}
for _name in [_n + ("" if _r == 0 else f"-r{_r}") for _r in range(SEEDED_ATTEMPTS)
              for _n in ("vault-lost", "vault-noprf", "vault-prf", "vault-conversation", "vault-wrong",
                         "app-key-first", "app-key-second", "app-practice")]:
    _person, _ = User.objects.get_or_create(username=f"e2e-{_name}", defaults={"email": f"e2e-{_name}@dimagi.com"})
    if ws is not None:
        # app-encryption.spec.ts: these install the app (the first person of one gives its role out).
        wsvc.ensure_member(ws, _person, *(["admin"] if _name.startswith(("app-key-first", "app-practice")) else []))
    # A database kept from an earlier run: start each of them over.
    Passkey.objects.filter(user=_person).delete()
    SessionKeyWrap.objects.filter(user=_person).delete()
    UserVaultKeyset.objects.update_or_create(user=_person, defaults={
        "public_jwk": _lost_jwk,
        "seals": [{"alg": "2skd", "kdf": "pbkdf2-sha256", "i": 650000, "s": _b64u(16), "n": _b64u(12), "ct": _b64u(48)}],
    })
    vault_sessions[_name] = _mint(_person)
    # Their later visit: registering a passkey counts as a step-up for that session.
    vault_sessions[f"{_name}-later"] = _mint(_person)

# One private conversation each "vault-conversation" person holds a copy of.
for _r in range(SEEDED_ATTEMPTS):
    _private = CanopySession.objects.create(
        workspace=ws, agent=_hal, title="A private conversation", status=CanopySession.ACTIVE,
        origin=CanopySession.ORIGIN_WEB,
        created_by=User.objects.get(username="e2e-vault-conversation" + ("" if _r == 0 else f"-r{_r}")),
    )
    SessionKey.objects.create(session=_private, conversation=_private.id, public_jwk=_lost_jwk)
    SessionKeyWrap.objects.create(
        session=_private, user=_private.created_by, recipient_jkt=_b64u(32),
        wrap={"alg": "ecdh-es", "epk": _lost_jwk, "n": _b64u(12), "ct": _b64u(48)},
    )

os.makedirs("frontend/e2e/.auth", exist_ok=True)
for _name, _key in vault_sessions.items():
    with open(f"frontend/e2e/.auth/{_name}.txt", "w") as f:
        f.write(_key)
with open("frontend/e2e/.auth/session.txt", "w") as f:
    f.write(session_key)
# The second identity, and the session id both browsers will open. Written as
# files for the same reason the first key is: global-setup has no DB access.
with open("frontend/e2e/.auth/session2.txt", "w") as f:
    f.write(mp_session_key)
with open("frontend/e2e/.auth/mp-session-id.txt", "w") as f:
    f.write(str(mp_session.id))

print(f"seeded: {a.tasks.count()} tasks, {a.task_actions.filter(status='pending').count()} pending; "
      f"fleet-audit review {str(fleet_audit.id)[:8]}; session {session_key[:8]}; "
      f"mp session {str(mp_session.id)[:8]} + 2nd user {mp_session_key[:8]}")
