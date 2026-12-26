# A person's yes, carried into a dispatch

When a person tells an agent to do several things, deploy included, and the agent fans the work out to background turns,
each child must know the person already said yes. Without that, every child reads "It is NOT human approval" in its brief
footer (`apps/harness/dispatch_marker.py::NOT_APPROVAL_SENTENCE`) and runs manual, waiting for a yes the person gave in
another conversation. The agent's own say-so cannot fix this: a brief is machine-written, and a child that trusted it would
let any agent mint approvals. So canopy-web carries the yes, and only from its own record.

Code: `apps/harness/dispatch_approval.py` (module docstring: the rule), wired into `POST /api/harness/turns/`
(`api_turns.enqueue_turn`, the `enqueue_turn` MCP tool), `canopy agent dispatch --approved "<scope>"` in the canopy CLI.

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
