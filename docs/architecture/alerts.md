# Alerts: system problems a person can fix

An **alert** is one record per problem in the fleet that a person can resolve —
a runner's Claude credential signed out, turns that failed and nobody could
handle, turns no runner can claim, a device key waiting for approval, an agent
with no runner it can use. Every screen, email, push and MCP client reads the
same record, so a problem never shows on one screen and not another.

Tasks, chats and access requests are not alerts: they stay attention rows on
Home (`apps/attention/services.py`) with their own per-person hide.

## The model (`apps/attention`)

Start at the `apps/attention/alerts.py` module docstring (the source contract) and
the `Alert` / `AlertEvent` docstrings in `models.py`.

- Identity is `(kind, subject_key)`, so four failed turns from one cause are one
  alert, not four. A reconcile that still reports it bumps `last_seen_at`;
  `occurrences` counts only `changed` and `reopened` (`alerts._upsert`).
- `workspace` is NOT NULL; `scopes` (`workspace:<slug>`, `runner:<pk>`,
  `agent:<slug>`) say which screens it belongs on. `title`/`body` use the names
  people gave things (a token's label), never a slot name like `subscription-1`.
- **`title` and `body` are for a person; `details` is for whoever fixes it.** The first two say what
  happened and what to do in everyday words. Versions, ids, error text and commands go in `details`: folded
  on screen, never mailed, read by the agent that has it. `apps/attention/plain.py` holds the words a person
  is not sent; `tests/test_alerts_plain_words.py` holds every source to it, and a line an agent writes for a
  person (`hand_off_alert`, `hand_off_failure_investigation`) is refused with the words to take out.
- **What to do and what happened are said apart.** A failure's hand-off has `ask` (only what the person must do)
  and `found` (what happened, what it affects, what is not certain); the email and the investigation's page show them
  in that order. Every prompt that offers a hand-off words it with `auto_debug.HAND_OFF_WORDS`.
- **A yes is a button, never a message to pass on.** An agent that needs only a person's yes files an approval
  request, which starts its work in their name (`docs/architecture/approvals.md`); a failure's hand-off that has them
  message an agent is refused (`plain.refuse_relay`).
- `handler_agent` / `handler_user` — who has it: an agent working it (shown,
  **silent**: nobody is notified), a person it was handed to (told once, on the
  hand-off), or neither (the people holding a closing action).
- **Every kind says who has it first** (`HANDLER` in its module, held by the registry test):
  `agent` goes to the workspace's steward agent (`apps/harness/alert_work.py::steward_for`, the agent
  its organisation named for failures, where its login is a member), `people` is for what only a person can do (a passkey, a
  login, a yes) and for anything `blocking`, `source` names the agent or person itself. A steward
  that finds only a person can finish one hands it over with the one thing it asks of them
  (`hand_off_alert`), and it stays with them across ticks. With no steward, the people who can close it have it and nobody is told, except a source with
  `PERSON_WITHOUT_STEWARD`, which hands it to its `default_person`.
- **An agent that has an alert is made to look, and cannot sit on it.** `alert_work.start_waiting`
  (on the tick) starts one batched turn per agent for the alerts nothing has started on; its docstring
  has the caps. One not started in `START_WITHIN`, or not closed or handed on in `FINISH_WITHIN`, is
  `overdue`: it stops counting as handled and needs that agent's owner now.
- **One open question per alert, however many chats look at it** (`alerts.open_questions`, rows in `AlertQuestion`). A chat
  that asks its person about an alert names it in its `set_handback` (`alert`, `question`), also in a session that takes no
  handback (a schedule's), and a hand-off's ask is recorded the same way. `question` on the row, and on
  `get_failure_investigation`, then tells every reader a person has been asked, and another conversation's question or hand-off
  is refused (409 `already-asked`, with the first one); so is one from a conversation canopy does not know.
  - It refuses for three days (`alerts.BLOCKS_FOR`); one left unanswered longer is still shown, but refuses nobody.
  - **An investigation's hand-off is never refused**: nothing starts a second debug turn on an open investigation, so a
    refused one would leave it with nobody. Both questions are kept, the newest shown.
  - It is over when the alert closes, when a person writes in the chat that asked, when that chat closes or its agent says
    `finished`. What was asked by handing the alert over outlives that, and anything a chat asks later, since the person still
    has the alert; once its chat is closed it refuses nobody.
  - Nobody is notified of a question. Its words and link go only to who reads that conversation, and a hand-off's words also
    to who reads the alert's history; anyone else who reads the alert learns that one is open, since when, and by which agent if they may see it
    (`alerts_api._question_out`).
- **`needs_you`** (`alerts.needs_you`, on every row) says whether the alert is THIS viewer's:
  `now` (handed to them, or nobody has it and it is blocking or a decision), `later` (nobody
  has it, nothing is stopped), `no` (an agent or someone else has it). Every count and list
  reads it, so a screen never claims more of a person than the notifications do.
- `AlertEvent` is the audit trail, one row per change, written in the same
  transaction; it is never purged by retention (`models.py`).
- `alerts.py` is the framework half (the source registry `SOURCES`, dotted paths so
  the framework never imports a product app; reconcile, resolve, dismiss, `act`,
  `notify_users`, the `tick` on `apps/common/ticks.py`). One source's `reconcile`
  raising skips that source entirely, so a source we could not read resolves
  nothing as "gone" (`alerts.tick`).

- **An alert has its own page, `/alerts/<id>`** (`AlertPage.tsx`, `alerts.page_path`): its words and its buttons. A
  source whose alert is a question (`asks`) sends people there; the rest link to the screen where the fix is made.
- **People ask their AI what an alert means, so every message has a line to paste to one** (`alerts.ai_line`).
  The agent reads it with `get_alert`: in a turn a person asked for, on the login canopy-web issued for that turn, it
  also reads the open alerts handed to that person (`alerts_api._handed_to_asker`), never others they could see.
  `details` says how to help. It presses a button only signed in as them (`create_act_as_request`).
- **An answer only the person may give takes their passkey** (`Action.passkey`): refused to every token, an
  act-as-you one included, with the link to give them. The Runner app opens the page in their browser.

## Sources

A source is a module in the app that owns the subject; the kinds are the `SOURCES`
list in `apps/attention/alerts.py`, and each module's docstring says what it
raises, its fingerprint (its "new fact" rule), its tenancy and its actions. Add a
kind by adding a module and a `SOURCES` entry; the registry test in
`tests/test_alerts_core.py` holds the contract.

- **Actions are the fixes, nothing else.** An action is `Action(id, label, closes,
  href)`. An `href` action is a link the browser follows; the server only logs
  `acted` (`alerts.act`). A link tagged "closes" means the destination is where the
  fix is made: the alert closes on the next reconcile, once the source no longer
  reports the condition. `act` asks the source what is offered before it takes the
  row lock and re-checks only the status under it; a handler that raises
  `ValueError` rolls back and the route answers 409 `action-failed`.
- **Dismiss is opt-in** per source (include `alerts.DISMISS` in `actions()`; grep it
  for the kinds that do). Kinds whose fix is not optional offer none.
- **`runner_credential` offers only the two actions that fix a broken credential**
  (replace it, or remove it when removing is allowed — never the runner's last token
  or API key), and no dismiss (`apps/harness/alerts/runner_credential.py`). It is also
  where a box's own `claude_auth_required` / `claude_credit_exhausted` report goes when no
  probe check raises it (a laptop, an inconclusive probe, a runner with no workspace);
  `credential_notify` mails only the two notices (usage cap, API-key fallback).
- **`turn_failure` lives in the investigation's workspace (the debugger's), not
  the failing agent's**: `auto_debug.can_handle`, the gate on every action, is asked
  about that workspace. The exception is an alert handed to the failing
  runner's owner, who may not be in the debugger's workspace: it moves to the
  runner's (`auto_debug.handling_workspace`), and they may close it. The agent and runners are in its scopes. One alert per
  investigation from failure to fix; who holds it follows the investigation
  (`apps/harness/alerts/turn_failure.py` docstring, `apps/harness/auto_debug.py`,
  [`api-turns-and-routing.md`](api-turns-and-routing.md)).
- **An agent's refused Google login is one `turn_failure`, however each command words it**
  (`apps/harness/login_refusal.py`). Besides the senders of the messages it stopped, it tells whoever set up
  each scheduled run it stopped, once per outage (`stuck_message._missed_runs`; the agent's owner, when the agent set
  it up itself); a refusal after a resolve is
  never filed as an old fix waiting to deploy (`auto_debug._recurred_after_fix`).
- **`left_over` is what a fix leaves broken for someone** (`apps/harness/alerts/left_over.py`). An agent that resolves an
  investigation must say in `still_broken` what is still wrong for a person, or `""`; what it says goes to someone who may
  handle that investigation, as an alert of its own that stays until they mark it done. It may not resolve with an
  unmerged PR, nor with one of canopy-web's own that is not running yet (`own_release.not_live`), nor say nothing while the message a stalled session holds is still unanswered (`faults.unanswered`).
- **`turn_failure` is also a product's problem** ([`product-problems.md`](product-problems.md)): the same investigation and
  alert, in the product's workspace, held by the product's agent instead of the debugger.
- **`team_turn_failed` is a team's own** ([`teams.md`](teams.md)): no investigation is kept for a team, so
  its owners and admins are told which agent failed and where to look, never the note
  (`apps/harness/alerts/team_turn.py`).
- **A turn that cannot do its work is aborted, not finished.**
  `apps/harness/turn_abort.py` ends it FAILED with the reason, which enters the
  `turn_failure` lifecycle, and stops the box still running it. The canopy plugin's
  credential guard calls it when a tool fails on credentials; agents use
  `canopy turn abort`. Every scheduled run is told to when it cannot do what it is for
  (`schedule_turns.IF_IT_CANNOT_BE_DONE`): one failure per schedule, however each day's run words it, and its person is
  told as for a refused Google login.
- **`vault_key_missing` is one alert per machine, not per agent** (`apps/agents/alerts_vault_key.py`
  docstring: who can end the wait and how it closes): it resolves itself when the key arrives, is
  raised at once by the refusal (`zk.device_wrap_missing`), and sends no email of its own
  (`vault_alerts.UNIFIED`).
- **`device_key_pending` is one alert per key event** (`apps/harness/alerts/device_key.py`
  docstring: the three shapes): a new pending key, an active key whose new ECDH/RSA key waits
  for re-approval, and a key a box replaced by re-pairing (revoke, or dismiss if expected).
  Only a workspace runner's pending key is reconciled from state; the rest are raised at the
  event (`device_key_notify`, which mails only a new runner's invitation) and re-confirmed
  while true. A runner with no workspace has its alerts in its owner's
  (`apps/harness/alerts/home.py`).
- **`vault_grant_waiting` is one summary per person who can act** (`apps/agents/alerts_vault_grant.py`,
  the person-side twin of `vault_key_missing`): `zk_notify`'s sweep decides when a wait is due and what
  to say and keeps it on the `ZkGrantNotice` row; once every due wait is recorded it raises, for each
  person asked (the vault's holders, or the one person a machine is handed to), ONE alert listing every
  wait on them across every vault, with one link (`grant_all_url`). It is handed to that person, so it is
  emailed once when raised and never again by the blocking fan-out; a sweep that adds waits to an open
  summary emails its person once. Grant (a link) or dismiss; it resolves when every wait it lists closes.
  Rows zk_notify mailed itself are never raised.
- **`vault_rotation_dropped` is one alert per rotated vault that left holders out**
  (`apps/agents/alerts_vault_rotation.py` docstring): a rotation campaign's post-rotation step
  (`rotation_campaigns.announce_drops`) raises it at once instead of mailing. Owners and admins get
  give access (a link) or dismiss, and each dropped person who is not an admin is told once. It
  resolves when no dropped holder is still out (back in, or no longer entitled). Drops mailed
  before it existed are never raised.
- **`vault_read_anomaly` is one alert per (agent, anomaly kind)** (`apps/agents/alerts_vault_read.py`
  docstring: the kinds, who is told, the closing actions): raised at once by the vault path, no
  email of its own; a repeat tells no one again, a dismiss holds only while the same boxes do it,
  and a read after a close reopens it. Its body is what happened and the one question only the owner can answer (`vault_alerts._DO`). A refusal
  nobody can act on is an `agent.credentials.refused` event, not an alert: a known box that does not run the
  agent, a person's own pending key, a serving machine's proof that only arrived too late
  (`late_proof_refused`: it slept mid-request), and a request on the login canopy-web issued
  for one of the agent's own running turns (`vault_alerts.own_turn_refused`; the login proves the turn, a turn id
  in a header does not). The alert says whether the machine is proven (`turn_asker.login_facts`).
- **A refused request on a person's own login is asked of that person** (`apps/agents/credentials/refused_login.py`
  docstring: the two answers, when the agent's owner is told or asked, how long an answer holds). One alert per
  (agent, person). They never get Dismiss, whatever they administer: a stolen login could clear its own warning.
- **A rule for what is not worth an alert is asked again at every reconcile**, of facts kept on the record
  (`refused_login.nothing_to_do`), so changing the rule closes the open alerts it would no longer raise. A new
  source that raises from recorded events does the same.
- **How far a runner is behind is one account** (`apps/harness/runner_behind.py::signal`: runner code in days, the canopy CLI in releases, since the beat that first showed it), read by the runner page, the runners table and `runner_behind`. That source raises only the canopy CLI, after a day on a cloud box and a week on a laptop, and a laptop that goes to sleep keeps the alert it has; runner code behind stays `runner_code`'s.
- **`runner_check` is the one alert for every health check that stays red** (`apps/harness/alerts/runner_check.py`): a day on a cloud box (a nearly full disk an hour, because a fleet machine starts with an empty one and never lasts a day), a week on a laptop, counted by `apps/harness/runner_checks.py` in `Runner.checks_failing`; a fleet's new machine goes on from the count of the one it replaces, and a machine not in service counts nothing: a spare starts from zero when it is switched on. Everything wrong with one machine is one alert; an agent's GitHub access, the same answer on every machine, is one alert for the agent. What another source raises is left to it (`_told_elsewhere`), so a new health check needs no alert of its own. A sensitive-data machine that fails its check with made-up data (`drills.check_after_update`) is told at once.
- **`agents_out_of_usage` says that agents wait for a computer's usage limit to reset** (`apps/harness/alerts/out_of_usage.py`):
  every computer they may use is down and at least one paused itself at its Claude usage cap. One alert per computer, the
  one that is back first, naming the agents and the time, for whoever administers it.
- **`nightly_red` puts a check of canopy-web's own code that keeps failing in front of the agent that keeps canopy
  running** (`apps/harness/alerts/nightly_red.py`): any workflow with a `schedule:` whose last three scheduled runs on
  main did not pass, or, for a weekly one (`WEEKLY`), whose last run on main did not, one started by hand included. The workflow's own GitHub issue is only the record; a new scheduled workflow joins `WORKFLOWS`.
  The scheduled workflows of ace-web, canopy and connect-labs (`OTHER_REPOS`) are watched the same way, with no list to keep.
- **`runner_release` tells the same agent that the deployed laptop version has no build for some platform**
  (`apps/harness/alerts/runner_release.py`), an hour and a half after the first release that lacked it. A newer release does not restart that clock
  (`RunnerReleaseGap`), and only one that has the platform closes it.
- **`unclaimable_turns`'s diagnosis is fleet-wide** and `actions()` runs per viewer
  per read, so it is memoised per process (`MEMO_TTL_S` in `unclaimable.py`);
  `perform` re-checks on a fresh read.

## Rules against a wasteland

Home must not become a list people learn to ignore. Each rule is code or a test:

- **Every kind offers someone a closing action** (`CLOSING_ACTION_IDS`
  non-empty; registry test in `tests/test_alerts_core.py`).
- **Self-healing.** A reconciled source resolves the alert the moment its
  condition clears; one not re-confirmed within `CONFIRM_WITHIN` is resolved as
  stale (`alerts._expire_stale`, `tests/test_alerts_tick.py`).
- **One alert per problem**, not per occurrence (identity `(kind, subject)`).
- **Raise bar.** Only what a person can resolve; transient, self-recovering
  conditions (a runner dark for an hour, a capped credential) stay facts on
  their own pages, unless a cap leaves an agent nothing to run on
  (`agents_out_of_usage`). Configuration is a raise condition, liveness is not.
- **Shared dismiss sticks** until the source's fingerprint for that subject
  changes (a new fact, not a repeat).
- **Visibility** = member of the alert workspace's organisation tree AND at
  least one action offered (`alerts_api.list_alerts`, `alerts.visible_actions`).
- **Notifications** (`alerts.notify_new_blocking`): only `blocking`, on raise and
  on reopen, once per alert (`notified_at`, claimed by a conditional update BEFORE
  sending, so overlapping ticks mail once; given back if every delivery fails),
  email + Web Push to the people holding a closing action — and never while an agent
  or a person holds it. Handing any alert to a person notifies that person once,
  whatever its severity (`alerts._assign`).

## Notices, not alerts

An alert is a problem with a closing action. A message that reports something that
went as intended, with nothing to fix in the usual case, is a **notice**. It stays
outside this system, because an alert raised every time would only ever be dismissed.
These are notices on purpose. Each names why:

- **A keeper granted someone a vault's key** (`vault_keeper._announce`): the keeper
  carries out a membership an owner, an admin or a link rule already made. Its managers
  are told so nobody gets a vault unheard. A wrong grant is undone the way any wrong
  membership is (remove them, change the key), not from an alert.
- **An admission rule rejected a turn** (`admission/notices._owner_notice`): a rule a
  workspace admin set did what it says, once per message. The work it owes is the
  "Waiting on you" review ask it parks on the board (a task, see above), recorded as an
  `AdmissionNotice`. The email tells that person the ask is there.
- **A runner refresh finished** (`runner_refresh.finished`). A refresh that never
  finishes is the `runner_refresh` alert.
- **A Claude usage cap or an API-key fallback** (`credential_notify`): it recovers by
  itself or is only informational, so it is under the raise bar.
- **A runner invitation** (`device_key_notify.notify_invitation`): a message to a person.

The rest of the mail canopy-web sends itself is not about problems at all: messages
between people (an idea, suggested edits, an access request), and mail as the product
(sign-in mail, the mail app, mail a workspace app is set up to send).
`tests/test_direct_mail_is_classified.py` lists every module that mails directly, each
with its reason. A new one fails it until it raises an alert instead or joins the list
(and, for a notice, this section).

## Read API

`apps/attention/alerts_api.py` (`list_alerts`, `act_on_alert`, `undismiss_alert`,
`alert_history`) →
[`api-people-and-attention.md`](api-people-and-attention.md).

## Screens

Every screen renders alerts with one component,
`frontend/src/components/alerts/AlertList.tsx` (API: `frontend/src/api/alerts.ts`),
and never decides what to show beyond naming a scope. Its callers say where each
scope appears: Home (all), the Topology side panel (`workspace:<slug>`, which also
matches every workspace below it — the one place a runner or agent problem shows,
with no separate can't-run list), the agent page (`agent:<slug>`), the runner
detail (`runner:<pk>`) and the Supervisor Runners tab (every open alert you can
act on). What someone else has is folded as "Being handled" on all of them. **Supervisor's
Feed is for sessions waiting on your next prompt**: it carries no task or alert count, only one
line for a fleet hold or for alerts whose `needs_you` is `now`, which opens Home
(`FeedAlertLine.tsx`); the app-icon count is the same number. Home has no personal hide: dismiss is
shared ("Dismiss for everyone").

A request for the viewer's own yes or no (`approval_request`) is not a problem to
fix, so it must not read like one: `AlertList.tsx::isDecision` draws its row
apart (accent bar, a "Your decision" chip, a filled Approve), and its push is sent
with `kind="decision"` (`apps/approvals/channel_push.py::send`), which
`frontend/public/sw-push.js` keeps on screen with a "Review & decide" button. A new
kind that asks the viewer for a decision joins `DECISION_KINDS` and passes that kind.
