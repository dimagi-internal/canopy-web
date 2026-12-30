# A person's yes, carried into a dispatch

When a person tells an agent to do several things, deploy included, and the agent fans the work out to background turns,
each child must know the person already said yes. Without that, every child reads "It is NOT human approval" in its brief
footer (`apps/harness/dispatch_marker.py::NOT_APPROVAL_SENTENCE`) and runs manual, waiting for a yes the person gave in
another conversation. The agent's own say-so cannot fix this: a brief is machine-written, and a child that trusted it would
let any agent mint approvals. So canopy-web carries the yes, and only from its own record.

Code: `apps/harness/dispatch_approval.py` (module docstring: the rule), wired into `POST /api/harness/turns/`
(`api_turns.enqueue_turn`), `canopy agent dispatch --approved "<scope>"` in the canopy CLI. The `enqueue_turn` MCP tool
is the same route and takes the same yes: the token middleware only notes an MCP call's login, so the route works out its
person itself (`turn_asker.attach`), by the same checks as over REST. A refusal names the one condition that failed.

## The rule

A dispatch declares the approval with `TurnIn.approved`, a short scope in the person's terms. `dispatch_approval.check`
accepts it only for an agent turn that is not an email turn, and only when all of these hold; otherwise it refuses
with a sentence that says why:

- **The request comes from inside the person's running turn.** It carries the login canopy-web issued for one turn of the
  dispatching agent, and that turn is executing (or, on a laptop, its session is still held). This is `turn_asker.of`, the
  same check that decides whether an agent acts on someone's behalf: never a stored token, a finished turn, a confined turn
  or a turn nobody asked for.
- **The person spoke in that turn.** Its initiator is that person, verified (`caller_context.is_verified`). A turn that only
  carries them, because an earlier dispatch was made on their behalf, cannot pass their yes on: they did not give it there.
- **Their own yes approves the target agent's outbound.** The rule of [access.md](access.md) § Turn mode, read from
  `turn_context.for_asker` for the target agent (`dispatch_approval.standing`): its owner or an admin, or a verified asker holding `write` on a
  line that is not `manual_only`. No new predicate.

## What it does

- **Stamped on the child turn**, server-side only: `origin_ref["dispatch_approval"]` holds who, which parent turn, the
  scope and when. `services.enqueue_turn` drops a client's copy, as it does `on_behalf_of`.
- **Mode.** When the approver may grant `auto` (`review.may_request_auto`, the owner or an admin), the dispatch asks `auto`
  as them, through the dispatch rung of `apps/harness/turn_mode.py`, so the claim re-checks that they are still an admin.
  Its basis names the carried approval. A dispatch that also asks `turn_mode: manual` keeps manual. An editor's approval is
  carried but does not raise the mode.
- **The brief's footer says what is true.** `dispatch_approval.carry_into` swaps the "NOT human approval" sentence for
  `dispatch_marker.APPROVED_SENTENCE` (who, which turn, the scope; anything outside it still needs a person). A brief that
  was never stamped gets the sentence added beside its marker. Without an approval the footer is unchanged.
- **The caller envelope names it:** its `dispatch_approval` block, built by `dispatch_approval.envelope`.
- **The person sees it.** The parent session's info lists every approval carried out of it (`carried_approvals` on
  `GET /api/canopy-sessions/{id}/info`, `dispatch_approval.carried_from`), and the decision is recorded as an on-behalf
  event (`turn_asker.note`, `agent.on_behalf.decided`).

## A yes given after the hand-over, or further down

A dispatch carries a yes at the hand-over only. What a person says in the parent's chat afterwards never reaches the
child as a yes: canopy cannot tell which of several things a typed "yes" meant, and the managing agent's account of it
is an agent's claim. An agent that was itself dispatched cannot pass a yes on either (the rule above). In both cases the
agent doing the work asks for itself:

1. It files `agent.outbound` for the one act, with its turn's own login (`POST /api/approvals/`, `file_approval`).
   canopy-web reads the conversation from that login (`api._asked_in`) and keeps it on the request's own record
   (`ApprovalRequest.asked_in`); a conversation named only in a header is never it.
2. The agent's owner or an admin gets the card, and the conversation at the top of the chain of managed sessions, where
   the person is, is told that it waits, with the link (`child_signals.tell_approval`).
3. They read the exact words and press Approve. The next turn of the conversation that asked is theirs, for that act
   (`kinds/agent_outbound.py::AgentOutbound.execute`), and carries canopy's record of it (`given: button`) in its brief
   and envelope. A decline is told there too.

**Why it cannot be fooled.** The words come from the request's stored params, the ones on the page: other words are another
request. A request is decided once. Only a person who administers the agent decides it, never an agent's login, not even
one that administers the agent (`authority.is_agents_login`). The yes covers one act of one agent: that turn cannot
carry it into a dispatch (`dispatch_approval._covers`). It goes into the conversation only when that is still open, is this
agent's, is not sensitive or a caller's, and is one the approver may write in, and never when the words touch deleting,
secrets, access or money (`risky.RISKY`). Then the approved act runs in a session of its own, and the one that asked is
told so.

Pinned in `tests/test_a_yes_reaches_the_work.py`.

## Another organisation

A dispatch reaches only agents the dispatching agent's own login can see, and that stops at the organisation's edge. A
person's agent in one organisation (Bailey) that needs their agent in another (Ada) asks the person instead:

1. Bailey calls `POST /api/me/work-requests/` (`apps/approvals/api_work_requests.py`, the `create_work_request` tool)
   with its turn's login: `agent`, `title`, `covers` (what the yes is for) and `brief` (everything Ada is told).
   canopy-web works out the person from the login (`turn_asker.check`); nothing Bailey sends names them.
2. That files an `agent.work_request` approval, seen and decided by that person alone. Its page shows the whole brief
   word for word. Approving takes a passkey touch made for that request.
3. canopy starts ONE turn of Ada as the person's own request (`initiator.APPROVAL`, verified), carrying the same record as
   a dispatch above: footer, envelope, mode and the list on their conversation all read the same. The session is managed
   by Bailey, so it reports back to the conversation that asked, which also hears a decline or an expiry (72 hours).

It widens nobody's access. The person's standing on the target (`dispatch_approval.standing`) is asked when it is
filed and again when they approve, and they could type the same words to that agent themselves. The asking agent gets
the same 422 for an agent that does not exist and one its person cannot approve work for. A sensitive conversation cannot
file one, since the brief is stored with the request. At most five wait on one person from one agent.

Pinned in `tests/test_agent_work_request.py`.

### Without the passkey, from a live conversation

A person can let one pair of their agents skip the passkey while they are talking to the first
(`apps/approvals/live_yes.py`, `StartAtOnce`). It is off by default. They turn it on under Settings > Agents, in a
browser, with their passkey (`POST /api/me/start-at-once/`), so no token or agent can. The same call then starts the
work and answers `done` with a `turn_id`, when ALL of these hold (`live_yes.why_not`):

- the person turned on this pair, runs the asking agent (`Agent.is_admin`), and their yes counts for the receiving one;
- the turn that asks is running, and answers a message they typed themselves in canopy's own chat, signed in
  (`via` chat, assurance `session`). Email, Slack, a schedule, a token, an act-as login, a contact, another agent's
  message and a report posted in their name all wait for the passkey, or have nobody to ask;
- they wrote there within the hour, and nobody else has written in that conversation;
- the title and `covers` mention nothing about deleting, secrets, access or money (`live_yes.RISKY`, a word list that
  errs towards asking).

Otherwise nothing starts, the request waits for the passkey as above, and `waits_because` says which part failed.

canopy, not the agent, posts what was sent into the conversation in the same transaction that starts it: if the
notice cannot be posted, nothing starts. It links to the request's page, which has the whole brief and **Stop this
work** (`POST /api/me/work-requests/{id}/stop`, the person only): that stops the turn and takes back its yes.

The receiving turn's record says `given: in_conversation`, and its footer and envelope say that such a yes never
covers deleting data, secrets, access or spending. It also goes no further: that turn cannot carry it into another
dispatch (`dispatch_approval.check`).

What this does not prove is that the brief matches what the person said, since the asking agent writes it. That is
why it is the person's choice per pair, why they are shown it, and why the passkey stays for the riskiest things.
The word list reads what the person is told, not the whole brief. The steps in canopy that need a passkey of their own
(secrets, vaults, acting as someone) still need it.

Pinned in `tests/test_start_at_once.py`, with a refused case for each limit.

## Why an agent cannot escalate with it

- **The approver is canopy-web's fact.** Who is behind the dispatch is worked out from the per-turn login and the parent
  turn's own row. An agent cannot name the person, and a stored token establishes no one.
- **It is bound to a moment the person was there.** Their verified turn is still running when the dispatch is made. A
  finished turn, a turn canopy or another agent started, and a chain of dispatches carry nothing.
- **It grants nothing the person does not hold.** Acceptance is the existing rule for whose yes counts, asked about the
  target agent. `auto` follows the existing dispatch-mode rule and is re-checked at every claim, so a demoted admin's
  approval runs manual.
- **The scope is shown to the person it binds.** The agent writes the scope, so an over-broad one is possible. It is
  recorded verbatim next to the person's name and listed on their own conversation. A false claim is visible there, not
  buried in a child's transcript.
- **The child is told the limits.** The footer and the envelope both say the yes covers the scope and nothing more.
  Anything outside it still needs a person.
