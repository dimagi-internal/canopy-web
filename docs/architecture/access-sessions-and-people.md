# Access: sessions, participants and what agents know about a person

Who can see a chat session, who is in one, how Slack threads map onto sessions, and what the fleet brain (the people brain) holds about a person: project participants, coverage and contact notes. The words and the one rule are defined in [access.md](access.md). The HCP service, which lets outside applications ask a person for parts of their instance through OAuth, is [hcp-service.md](hcp-service.md).

**See also:** [access.md](access.md), [chat-sessions.md](chat-sessions.md), [hcp-service.md](hcp-service.md), [hcp-conformance.md](hcp-conformance.md).

## Who can see a session

A session is visible to the people who were **in the conversation where it
happened**, plus whoever they explicitly add — never to someone merely for being
in the same workspace. Multiplayer is always an explicit choice (a participant
row, added by the session's owner). No workspace role reads a member's sessions unless that
member is in learning mode (§ Learning mode). Agents get no implicit access: an agent's own
login reads a session only if it was made a participant, it is running a live
turn in it (`access.own_turn_session`), the person is in learning mode and it is their coach,
the person asked it to review that one session, read through a pinned token (below), or it is a
`managed` child that agent's turn spawned (leg 9, `access._managed_child_q`: an editor, so it can
drive it to done, read its outcome and close it; never a `handoff` child → [session-ownership.md](session-ownership.md)). Canopy only operates on what a machine has already **sent**; it asks a
machine for more (live streaming, history) only when its owner, or someone they
explicitly added, asks (`access.may_pull`). Adding someone is the session owner's
(`access.can_share`), with one more way in: the owner of the agent a member's
conversation is with (`Agent.owner`, not its agent admins), once in it, may bring someone
new in — a person or an agent — but owns nothing, reads nothing new, and changes or
removes nobody; never a contact's or a sensitive one (`access.can_add_people`). Sensitive conversations stay sealed to
their own people (`tenancy-sensitive-conversations.md` § Sensitive conversations). The rule is
`apps/canopy_sessions/access.py`; the ACL's gotchas are in
`tenancy-session-access-and-retention.md` § The chat-session ACL (CI-enforced).

| Where it happened | Who sees it (read + write unless noted) | Who may pull from the machine |
|---|---|---|
| **Laptop** (a runner-discovered session) | the box's owner (`Runner.owner`), + people they add; the box's runner admins read only (to move it off the box) | the box owner, + people they add as editor |
| **Web chat** | its creator + people they add | the same |
| **Email** | everyone on the thread who is a verified member (§ Who is in a session) | the agent's admins, + the thread's people |
| **Slack** | everyone in the Slack channel (a DM: its people), read + write, as in Slack | the agent's admins, + the channel's people |
| **Panel** (an embedded widget) and **a host site's contact** (e.g. a Connect Worker over labs) | the visitor (a contact: `contact_session_q`); + the agent's admins, read-only (`access._contact_conversation_q`, leg 4b), so a wrong or missing answer can be seen and fixed. A sensitive one stays sealed to its own people | the visitor |
| **An agent's own work** (an alarm, a scheduled turn) | the agent's admins (`Agent.is_admin`) | the agent's admins |
| **Work an agent starts for you** (a dispatched session) | you + the parent conversation's people (`services._inherit_participants`); a `managed` child also its parent agent's login, as an editor; a `handoff` child also the person it is handed to, as an editor (`ownership.join`) | the same |
| **Coaching** | + the coaches of the person (`CoachingOptIn` + `CoachingRole`: the login of an agent designated for the workspace and below — one of its tree, or one the workspace owner owns elsewhere whose login is a member there (`api_coaching.coach_candidates`) — in a running turn; never a person), read-only, in a turn asked by them or by the agent's admin, or dispatched for that one person, never a sensitive one, never one whose words its person deleted, never one someone in it took out of learning, only in the workspaces the person's learning consent covers (`access._coach_q`) | no — it reads what is already uploaded |
| **A project's sessions** (the brain's leg 7, only where the session's workspace has "Learning reads" on) | + every person (never an agent's login) who may read the project a session is `core`-tied to, read-only, secrets scrubbed, never a pull, when everyone in it agreed to project learning (`brain.readers.project_q`); only on the surfaces that scrub (`access.visible_session_q` `brain=True`), never turn content, attachments or the socket → [brain.md](brain.md) | no |
| **Learning mode** (the person's own switch, or an owner's for them) | + the owners and admins of the workspace the session lives in, an ancestor's too (`perms.LEARNING_READ`), and the admins of the agent it was with (`Agent.is_admin`'s sense), each as themselves (the app, a step-up, their own token), read-only, never a sensitive one, never a contact's, never one whose words its person deleted or someone took out of learning, only where the person's learning consent allows coaching (`access._learning_mode_q`, leg 8); never an agent's login, which reads only as a coach | no — it reads what is already uploaded |
| **One session, asked from its page** | + the coach the person asked (`SessionReviewAsk`), as the person, with a token pinned to that session, only inside the chat the ask opened, never a sensitive one, never one whose words its person deleted | no — it reads what is already uploaded |

**Every session says who can see it.** `GET /api/canopy-sessions/{id}` carries `audience`
(`apps/canopy_sessions/audience.py`), built from the same legs as the ACL.
`tests/test_session_audience.py` holds its readers equal to `access.can_read` for every
session shape, so a leg changed in `access.py` fails it until `audience.py` follows.

The email and Slack rows describe the entry points those channels open (participant rows
written when a person is on the thread or in the channel); the session ACL itself
only honours the rows.

**Every change to who can see a session is an event.** A participant change, a Slack
thread bound or detached, a move between workspaces, a person's project sharing or a coach's
grant, and a session becoming sensitive each write one `session.*` event to the workspace's
log, ids only, naming who did it and under which turn, so a workspace admin can say what
happened to a session without reading it (`apps/canopy_sessions/lifecycle.py`,
`chat-sessions.md` § A session's lifecycle is in the event log).

## The weekly coaching pass

A turn nobody asked for (the schedule's sweep) sees the coach's whole roster and reads no session
(`access._coach_q`). It starts one turn per person with `reads_for` (`POST /api/harness/turns/`,
`canopy agent dispatch --reads-for`), which only that agent's own login, inside such a turn, may name, and only
for a live grantor (`turn_gates.check_reads_for`). The stamp is the server's (`turn_asker.READS_FOR`,
`enqueue_turn` drops a client's copy). Held by canopy-web on that turn:

* it reads that person's own sessions, its own conversation and its own turn (`access.reach_of`), not
  another grantor's, a channel it was given, or the agent's other work, and its roster is that person;
* it writes mail only to that person's account address (`apps/mail/api.py::_check_scoped_recipients`);
* it gets no GitHub identity (`delegations.github_refusal`, a 409 at the runner's route in `harness/api_runners_credentials.py`);
* anything it starts carries the same scope (`dispatch_stamp`), and naming another person is refused.
* it sets up, changes and starts no schedule, trigger or project check-in and creates no agent
  (`schedule_services._check_may_set_up`, `checkins.may_write`, `creation._turn_asker`), since what those start has no scope;
* its caller token reads no session but its own conversation (`access.turn_reach`).

A turn that goes on with it (carried on after a cut, moved, repeated, followed up, told news of its children or of an
approval) is **held to the same person** by a key of its own, `turn_asker.LIMITED_TO`, which only ever refuses. What it
reads is decided by whom it answers to, as for any turn, and of that it keeps only what is that person's: so one carried on under
the agent's own login reads none of their sessions, and one moved by a person gives them nothing they could not read. It mails
only that person and passes the limit on (`repeat.limited` for a turn canopy starts out of another, `limit_stamp` for one a
request inside it starts). Whoever moved it may still be why something is refused, as before, and lends it nothing: no
connection, yes, wake-up or act-as permission (`lending_person`, `OnBehalf.limited`, `subjects`). A request asks
`turn_asker.held`, which a lower role does not lift. What a person then approves with their own yes starts as theirs. Held by `tests/test_a_carried_on_turn_gains_nothing.py`, a table of every
route against what it could do without the limit.

The envelope's `reads_for` names the person to the turn, which is who its scripts treat as asking.

A dispatch with no scope is still a turn nobody asked for: it reads nothing (`access._coach_q`).
It keeps the full profile, because it must run the mail and ledger scripts. So the box's other
credentials and its ledger file are still in its hands, and the ledger's limits are the script's.

## Asking a coach to review one session

The person whose session it is (`access.is_own_session`, never someone added to it) presses
"Ask <coach> to review this" in the session's menu, with no passkey and no standing grant
(`apps/contacts/session_review_asks.py`, `POST /api/people/me/session-reviewers/sessions/{id}/`).
That writes one `SessionReviewAsk` per (session, agent, person), live for 7 days
(`WINDOW`), opens a chat with the coach owned by the person, and starts a turn there whose
verified asker is them.

**The profile.** Every turn in that chat runs confined in canopy's built-in `session_review`
profile (`published_profiles.SESSION_REVIEW`, `turn_context._review_rule`), whoever asks: owner, admin and
canopy too, as a sensitive conversation does, and a fork or a Slack branch of it stays in it or is
refused. `turn_context.resolve_turn_context` decides this; nothing is started as canopy. The transcript is text someone
may have written to steer whoever reads it, so the turn holds:

* no agent login (`turn_agent_tokens.refusal`), no GitHub identity (`github_token_for_turn`), and on
  a cloud runner no agent `.env`, no vault and no mail credentials (`runner/ec2/cloud_runner.py::_confined_env`);
* a confined caller token that lists only `who_is_asking` and `read_asked_session`, refused on REST
  (`_authenticate_caller_token`), so no send, task, dispatch or write exists for it;
* a profile with no Bash and no Write, which `profile_guard` and the native deny rules hold on the
  box. Those two are the box's: on a laptop every session is the same OS user
  (`access-confinement-and-act-as.md`, Known limit).

**The read** (`GET /api/canopy-sessions/asked-review/messages`, tool `read_asked_session`) takes no
session id. Only the turn's caller token gets through. It finds the live ask its conversation was
opened by and its asker made, then reads that session through the session ACL as the person, held to
`access.turn_reach`, which for this chat is itself and that session. Any other session is refused, on
every route that asks the ACL, whatever a transcript asks for. A later turn asked by someone else in
that chat finds no ask. Never a sensitive or contact conversation, even if it becomes sensitive after
the ask. The envelope's `session_review` names the session to the turn, and `audience` says so on the
session's "Who can see this" line. Each change is a `session.sharing_changed` event and on the person's
audit.

**Withdrawing** (`DELETE` on that route) refuses the next read and stops the turn through
`control.stop_session`: a queued turn ends at once, a running one gets `cancel_requested` in its
ledger, which the lease sweep honours if the runner is gone, and bound work with no turn gets
`RunnerBinding.pending_interrupt`. None of that depends on a socket frame. **It cannot take back what
the turn has already read**, nor what it has already said in that chat.
Expiry refuses the next read and stops nothing, since a turn does not run for 7 days.

**A successful injection** can still make the reply wrong or misleading, and can quote this session
back into that chat, which is the person's own. It can read the agent's own repo (`{cwd}/**`). That
is what stays open, and no canopy check covers it.

**The `individual` learning class is the same opt-in** (`docs/architecture/brain.md`): `LearningConsent` mirrors `CoachingOptIn` both ways, and this leg still reads `CoachingOptIn`.

## Learning mode

One per-person switch (`apps/contacts/learning_mode.py`): a person in learning mode has agreed that coaching agents and
admins may read and analyze their sessions. Its record is `CoachingOptIn` (who set it, `set_by`; when; who ended it,
`revoked_by`), and it is the same yes as the brain's `individual` class, so there is one consent, not two. Where it holds
is the person's learning consent (`brain.eligibility.coaching_allows`).

* **No workspace role reads a member's sessions by itself.** Learning mode is what opens leg 5 (coaches) and leg 8
  (the session workspace's owners and admins, the agent's admins) of `access.visible_session_q`. A workspace admin reads
  nobody who is not in it, and an agent's admin reads only the person's sessions with that agent.
* **Who turns it on or off:** the person (`people_api.set_my_learning_mode`), or an OWNER of a workspace they are in
  (`api_coaching.set_member_learning_mode`), who acts only in the workspaces of that person they own: on never widens what the person agreed to elsewhere
  (`brain.consent.owner_individual_on`, refused when their consent reaches further and lacks the class), off where it
  reaches further is a deny rule per owned workspace (`brain.consent.owner_rule`). Either may undo the other; the person
  turning it on lifts an owner's "off". An agent's login and a token that speaks for a turn change nobody's.
* **The person is told and sees it:** an owner's change pushes to the person's browsers (`learning_mode._tell`), each change
  is on their own audit and the event logs, and their settings show its state and the plain list of readers
  (`learning_mode.state`, `learning_mode.readers`). Owners see their members' state (`api_coaching.list_learning_mode`).
* **Never** a write, a share, a pull from a machine, a sensitive session, or a person not in learning mode.
  `tests/test_learning_mode.py`.

**Nothing a grant reads, reads this.** It enrols no one in the weekly pass, uploads no other session
and appears on no roster: `is_coached`, `full_upload_session_ids`, `session_reviewers.live`,
`coach_offers`, `granted_to` and `audience._coaches` read only `CoachingOptIn` and `CoachingRole`, which is why the
scope is a separate table (`tests/test_session_review_asks.py`).

**Who is offered it** (`session_review_asks.state`): the coaches designated for the session's
workspace or one above it (`session_reviewers.coaches_covering`), never another organisation's, and
only someone in the coach's own workspace, since the reply is in a chat there. It says plainly why not when the
session is sensitive, canopy holds none of the session's messages, or `turn_context.resolve_turn_context` gives them nothing
on the agent. Any access opens it, `read_only` too, because that profile is narrower than read mode. The
coach needs no membership of the session's workspace: it reads as the person.

## Direct sessions a person includes in coaching

A direct turn (`Turn.ORIGIN_LOCAL`, `harness/local_turns.py`) is a person's own Claude Code session that used
an agent. Its transcript is the turn's (`TurnTranscript`), never a `Session`'s, so no session leg, coaching
included, reaches it. **Nothing of it is ever included automatically.** The person switches on one SESSION
at a time on Settings → Learning (`apps/contacts/coaching_inclusions.py`, `PUT`/`DELETE /api/people/me/coaching/direct-sessions/{turn_id}`).
A session is one Claude session (`Turn.session_key`) with one agent, started by that person; resuming it after
its turn ended adds a turn, so it is one row with several parts, and a turn with no key is a session of its
own. Switching it on writes a `CoachingInclusion` on each of its turns, switching it off ends them all, each
act once on the person's audit and the settings audit. Only their own direct sessions with a transcript are
offered (`coaching_inclusions.candidates`), never a sensitive part; anything else is "not found", and an
inclusion opens nothing by itself.

* **The coach's read is one separate leg** (`canopy_sessions/access.py::coach_readable_direct_turns`, asked
  by `harness/turn_access.py::_coach_reads_direct_turn` before every other leg of `can_read_turn_log`). All
  must hold: the session included by the turn's initiator (`access.included_direct_turn_ids`: a live
  inclusion of theirs on the turn or on any turn of the same initiator, agent and non-empty session key, so
  a part resumed later is covered and another person's colliding key never is); the person among
  `review_grantors` (so every asker rule of leg 5 applies unchanged, and a turn nobody asked for that names
  no one reads none, as `_coach_q`); the agent's workspace in `coach_scope`; `coaching_allows` for their
  consent there; its conversation, if any, not taken out of learning; never sensitive, each part judged on
  its own (`access.direct_turn_is_sensitive`). It is the one leg a coaching turn dispatched `reads_for` a
  person reads past its reach with, and only that person's included turns. The tenant gate before the turn
  routes still applies.
* **What the coach uses:** every readable part, each its own turn id, part k of n
  (`GET /api/people/session-reviewers/granted-to-me/{person_id}/direct-sessions/`, `coaching_inclusions.included_for_coach`,
  the same leg), then the turn's content routes (`harness/api_turns.py::read_turn_messages`).
* **Ending it** (`DELETE`, or learning mode off) refuses the next read; it cannot take back what was read.
  `tests/test_coaching_direct_sessions.py`.

## Who is in a session

A session is visible to the people who were in the conversation where it happened, plus
whoever they add. A `SessionParticipant` row (EDITOR) is the grant, made at the channel;
the ACL itself stays `apps/canopy_sessions/access.py`. Never a non-member, a contact
or an agent's login, and never into a sensitive conversation.

* **Email: everyone on the thread** (`harness.channels.email.admit_thread_people`) — the
  members among the From, To and Cc of each inbound message whose From is aligned (DMARC,
  or DKIM signed by the From: domain), joined as each message arrives; an unaligned
  message admits nobody, so a forged From cannot Cc someone into a thread's history. The
  agent's own replies admit their To/Cc (`mail.agent_mail._admit_recipients`). Those rows
  are on the thread's anchor, which holds nothing to read. The WORK session a message ran
  in takes that one message's members as VIEWERS when the runner records it
  (`email.admit_mail_people_to_work`), so a person sees the agent's whole transcript for
  mail addressed to them and cannot type into it. Only that message's people: a confined
  caller's Cc never opens an admin's session on the same thread. Someone Cc'd only on the
  agent's own reply gets it from the next inbound message that names them.
* **Slack: everyone in the channel, full access — as in Slack** (`apps/slack/audience.py`) —
  every linked canopy member (`SlackUserLink`, or auto-linked by verified email) in the
  conversation the session lives in (channel members; a DM's or group DM's people) is an
  editor, synced on each inbound message and by a periodic sweep (cadence and cache in
  `apps/slack/audience.py`); one the channel brought in (`SlackAudienceMember`) leaves
  when they leave the channel, never on an answer Slack did not give. Contacts and Slack guests
  see it in Slack only. The one agent login ever added is a channel's review agent
  (`SlackChannelIngestAllow.review_sessions`), as a VIEWER. Never into a sensitive
  conversation (`participants.may_join_implicitly`).

## Slack threads

Who may write into a Slack thread's conversation is an access decision, so these Slack behaviours live here (`apps/slack/`, pinned in `tests/test_slack.py`).

* **A confined reply in someone else's thread gets a thread of its own** (`services._fork_confined`). When a message in an existing thread would run confined (asked of a probe turn through `turn_context.for_turn`, so it cannot disagree with the real stamp) and the thread's session is not the sender's, canopy opens a session keyed to a NEW top-level thread, owned by the sender and seeded with the thread they were reading, and links it from the original. Sharing the owner's session would queue behind the owner's turn (`routing_orders.blocking_turn`) and answer in their thread from a session nobody can find. One fork per (thread, person).
* **`@canopy branch <ask>` and `@canopy offline <ask>`** (`apps/slack/branch.py`, `apps/slack/offline.py`) split a conversation into a child session (`Session.relation` `branch`). Who may: anyone who may write into the conversation (`access.can_write`) or an admin of its agent; a viewer cannot, and a confined reply never branches (it forks, above). Offline puts the child in the requester's own DMs with canopy and **its only person is them**: the channel's other people do not come along. The agent may do the same in words (`POST /api/canopy-sessions/slack/offline`, `take_session_offline`), for THAT turn's person, never one it names. Neither takes a sensitive conversation (`slack.services.private_refusal`; the offline route answers 403).
* **Naming the agent picks its conversation:** `@canopy <agent> branch|offline <ask>` acts on that agent's conversation in the thread; unnamed, it is the thread's latest one.

**Lineage: dispatch, branch, fork, and reporting back** (`apps/canopy_sessions/lineage.py`, module docstring). Every child session records its parent the same way and says how it stands to it in `Session.relation`. **Only a dispatch starts with the parent's people** (`lineage.inherits_people`, `services._inherit_participants`); a branch or fork says who is in it itself. Carrying a caller's conversation on as yourself is a branch whose only person is you ([access-turn-context.md](access-turn-context.md) § What confinement keeps). Any child may report its outcome back (`POST /api/canopy-sessions/lineage/report-back`, `lineage_api.report_back_to_parent`; an agent names its child by `turn_id`): it is a turn in the parent asked by the child's person, who must be able to write there. A `managed` child reports as its agent's own login (the agent its turn runs as, or the one that dispatched it), accountable to the person behind the dispatching turn (`lineage_api.report_person`), and a managed child's close-out that did not report back is relayed for it (`lineage_api.relay_closeout`). Who drives a child to done (`managed` / `handoff`, the refusals, take over and hand back, reporting back, the reaper) → [session-ownership.md](session-ownership.md).

**Notes between an agent's own chats** (`apps/canopy_sessions/own_chat_notes.py`, whose docstring has the whole rule). An agent's running turn may ask its person to pass a short note on to another chat of the same agent that answers to the same person (`POST /api/canopy-sessions/own-chat-notes`, MCP `leave_note_in_own_chat`). It gives the agent no read of either chat, and canopy-web enforces all of it:
* **The person signs every note**, because a chat that read malicious text could otherwise carry it into the other one. Leaving one files an `agent.own_chat_note` approval to that person alone, who reads the exact stored text and approves it with their passkey, in their browser ([approvals.md](approvals.md)). What they were shown is compared with the note at the yes, and their yes with its text again at delivery (`approve`, `_as_signed`). Declined, withdrawn or unanswered, it is never delivered.
* **What the sign-off guarantees: canopy does not hand the other chat's agent a note's words before the yes.** An unsigned one is not in its envelope, the approvals API, the alerts, the settings log or the chat's note list (`Kind.browser_only`, `own_chat_notes.waiting_for`, `approvals/kept_out.py`). Email, push and Slack copies say one waits, without its words.
* **What it does not:** the other agent may still find out that a note exists, and what it says. Its chat's caller token reads the person's other chats as they do, so it can open the transcript of the chat the note was written in. Notes neither add to that nor take it away.
* **Their yes passes the words on, and approves nothing in them.** The envelope says who wrote it, who passed it on and when, and that it is data (`HOW_TO_TREAT`).
* **Whose:** the login canopy-web issued for a running turn, and only its own conversation. Same agent, same workspace, and every turn of both chats answers to one person (`turn_asker.accountable_person`), but for one canopy started only to move the chat off a machine that was going away, in that person's name or nobody's. An unproven or missing person is a refusal.
* **Never** a sensitive, confined, learning-run, session-review, contact, Slack, email, host-site or personal-project conversation, one somebody else is or was in, or one whose words were deleted, on either side; an archived one takes none and is not reopened.
* **Nobody new reads the words:** whoever may read the recipient (its sessions legs, and the turn log when it is dispatched work) must already be able to read the sender. So two private chats may, two dispatched sessions may, and a dispatched one may write to the person's private chat, but a private chat may not write to a dispatched one, which admins can read.
* **Nobody's word:** an `OwnChatNote` row, never a `Message` or a `Turn`, so no rule about what a person wrote, asked or approved can count it. It starts no turn, sends no push, and is not activity.
* **Shown**, once signed, in the caller envelope (`own_chat_notes`) of the recipient's next turn, or its running one when it reads `who_is_asking`, as data, to that turn's own agent only; and to that person on the chat's page (`GET /{id}/own-chat-notes`), which links one that waits to its approval in their own browser. The rules between the chats are asked when it is left, at the yes and at delivery. The chat it came from may have closed since; the one it is for may not.
* Every refusal about the recipient is one 404 that names no reason. Bounded in length, by the hour and by what waits; secrets, and characters a page does not show (`own_chat_notes._plain`), are taken out; deleted with the words of either chat, and by retention, which also empty the approval request and close it if it waited (`apps/approvals/signals.py`).

**A schedule's result, in the chat it was set up in** (`apps/canopy_sessions/schedule_results.py`, whose docstring has the whole rule). A schedule an agent makes with `report_to_chat`, in a turn a person asked for in a chat, lets each of its runs post one result there (`POST /api/canopy-sessions/schedule-results`, MCP `post_schedule_result`). It needs no yes each time: the person's request set it up, and it can go to that one chat only.
* **The server names the chat**, from the login of the turn that creates the schedule. No route takes, changes or shows it, and the settings log withholds it (`audit._WITHHELD_FIELDS`).
* **Only an ordinary chat** of the schedule's agent, in its workspace, with that person alone (the rule for notes, `own_chat_notes._unfit`). Unlike for notes, one that began as the person's own mail will do, while every mail that started a turn in it is proven theirs (`emailed`): the result stays on the chat's page, canopy mails it to nobody, and the envelope of a turn that answers a mail leaves it out (an agent given it earlier in the chat knows it, as it knows the rest of the chat). Asked at creation (422 with the reason) and again at every post, with whether they may still have the schedule. The run is held to the same, except that the person need not be able to open it.
* **One result a run**, while it runs, by the login canopy issued for its turn; on a laptop, where a turn is done once its session exists, while that session is held. A run that was cancelled, missed, failed, lost or replaced while still open posts nothing. It gives no read of the chat and no other write.
* **An edit by anybody but its person ends it** (`schedule_services._still_reports`), and it cannot be turned back on: they may not act in that chat, so they do not decide what is posted there. The agent's own login with no person behind it, a run of the schedule included, is anybody.
* **Automatic, and nobody's word:** a `ScheduleResult` row, never a `Message` or a `Turn`. It starts no turn and does not reopen a closed chat, which still takes one. Only its person is shown it, on the chat's page (with the notes) and on Home until they open the chat in their own browser (`attention_schedule_results.py`). The chat's agent is given it in its next turn's envelope (`schedule_results`) as automatic data. Deleted with the words of the chat or of the run, with the run's turn or session row, and by retention.

A follow-up that a chat schedules may leave a note when a person who may open both sessions stands behind the schedule (`schedule_services._creator`); one set up by an agent alone answers to nobody and leaves none. Work that must wake the other conversation is a dispatched `managed` child and `report_back_to_parent`.

## A person's other email addresses

A person may add other addresses (Settings → Account → Contact details, `contacts.models.PersonAddress`). One they
typed is a label and gives nothing. **A confirmed one counts as them exactly as their sign-in address does**
(`apps/contacts/address_proof.py`): they opened the link mailed to it, in a browser signed in to the account that
added it. Confirming writes the verified allauth `EmailAddress` that `contacts.services.user_for_verified_email`
reads, so there is no second rule: each message from it must still be aligned (DMARC, or DKIM signed by the From:
domain).

* A token or an agent's login can neither confirm an address nor have a link sent.
* An address some agent has, or another account has verified or signs in with, is refused.
* It never signs anyone in and never becomes `User.email` or the primary; allauth's own `/accounts/email/` page,
  which could do both, redirects to Settings.
* Removing it ends it: the verified row goes, and contacts linked through it are unlinked (`address_proof.remove`).

→ `tests/test_confirmed_addresses.py`

## What agents know about a person (the fleet brain)

`apps/contacts/people.py` + `people_api.py` (`/api/people/…`). One `Person` per human: a member (`Person.user`, joined to their correspondent row by a VERIFIED address only) or a contact (`services.person_for(user=…|contact=…)`).

* **What may be kept: work context only.** `PersonFact.kind` is closed (`PersonFact.KINDS`), by a DB CHECK constraint (`person_fact_kind_is_work_context`) as well as `people.record_fact` (anything else is a 400). No health, personal life, performance judgements or sentiment. Facts are append-only: superseded (same person, same workspace) or retracted, never edited.
* **Per workspace.** A fact is written in one workspace and served only there: the envelope carries the facts of the turn's agent's workspace and no other. Reading or writing needs membership of that workspace (an agent's login is a member), AND the person must be someone that workspace deals with (`people.known_in`), otherwise 404, so an id or an address confirms nothing across tenants.
* **Raw conversations stay private.** The people API's one read of turn content is `GET /api/people/{id}/conversations/?agent=<slug>` (`people_api.py::list_person_conversations`): the turns that person started with THAT agent, for that agent's OWN login. An admin of the agent may call it but sees only turns `turn_access.can_read_turn_content` already shows them. No other agent, and no plain member, can read them. A fact's `source_turn` is a link, readable only by whoever can already read the turn.
* **The turn routes agree with it, without serving the words.** A person's private chat with an agent is shown to that agent's own login at the turn tier only (`turn_access.is_agents_own_chat`, `turn_queries.agents_own_chat_q`): `GET /api/harness/turns/` and `GET /api/harness/turns/{id}` show that each turn ran, content blanked with `content_hidden_reason` (`turn_access.OWN_CHAT_REASON`) pointing at the conversations route, and the content routes answer 403 with that reason. The chat ACL still holds (the login cannot read the conversation), and nobody else learns the chat exists.
* **A person id is not a user id.** The members and access lists show user ids; a per-person route given the user id of a member of the workspace answers 404 naming that member's person id (`people_api.py::_user_id_given`), and never resolves it.
* **The person decides what agents get, per session and per agent.** The record and use switches are policy, never a grant: an agent is served only under a grant the person gave THAT agent, and only for people the `HCP_PEOPLE` rollout gate names. Switches, grants, the envelope's `hcp` block and the rollout gate: [`hcp-service.md`](hcp-service.md) § "The person's record/use switches", § "canopy's own agents: grants per agent, only by the person's act" and § "Who has memory at all — the rollout gate".
* **The subject sees everything.** `GET /api/people/me/` (the page `/people/me/`) shows every live fact in every workspace and the recent reads. Every read, the envelope's and the API's, is a `PersonAccess` row (`people.log_access`).
* **Who may retract** (`people.retract`): the person, whoever asserted it (the user, or the asserting agent's login), or a workspace admin (`members.manage`).
* **Who writes: the session that learned it.** The agent records a fact in the turn where the person said it (HCP `addPreference`, `turn` = that turn), prompted by the envelope's person block and canopy's turn checklist. Do not add a second pass over a transcript: the session doing the work has the context.
* **Retention** (`apps/retention`) scrubs turn content, not facts; a fact whose source turn was scrubbed keeps its statement.

### Project participants, coverage, and contact notes

* **Project participants** (`ProjectParticipant`, `apps/agents/participants.py`). One row per project and person, the FIRST source wins. Filled automatically: any fact filed against a project makes its subject a participant (`people.record_fact`), and a task in a project whose `raised_by` turn a HUMAN started makes that human one. Served only inside the agent's workspace, on the same gates as the person (`GET /api/people/{id}/projects/?workspace=` is logged) and in the envelope's `person.projects`.
* **Coverage: a dead brain must be loud** (`apps/contacts/coverage.py` module docstring; `GET /api/people/coverage/?workspace=`, `manage.py people_coverage`, exit 1 when unhealthy). Per agent it counts human-started turns, how many were handed a NON-EMPTY person block (recorded when the envelope is BUILT, as `PersonAccess.had_context`, not re-derived from facts that have since changed), and facts the agent recorded in-session. `healthy` is the rule in that docstring. Counts only, no person named. Members of the workspace read it; an agent admin who is not a member (an inherited owner) sees only the agents they administer; anyone else 404.
* **`Contact.notes` is mirrored into a fact** (`people.py::NOTES_KIND`): each non-empty `notes` is ONE live declared `role` fact, marked `PersonFact.source_contact`. `PATCH /api/contacts/{id}/` with `notes` supersedes the previous mirror (clearing the notes retracts it), so the brain is the one place agents read. The `notes` field is kept.

