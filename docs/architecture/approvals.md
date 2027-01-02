# Approval requests — a typed ask for one person's yes, run by fixed code

An **approval request** asks a person to approve ONE specific action. It is an explicit record
(`ApprovalRequest`, `apps/approvals/models.py`) with a `kind` from a closed registry; approving
runs that kind's hard-coded handler, as the approver. No model is involved in approving or
declining. The exceptions are the kinds that say so, `agent.run_turns`, `agent.outbound` and `agent.work_request`, which start agent turns.

Code: `apps/approvals` (framework tier, L2 features), `apps/slack/approvals.py` (the Slack DM and
its buttons). Page: `/w/:workspace/approvals/:id` (`frontend/src/pages/ApprovalPage.tsx`).

## Invariants

- **The preview is the server's, not the requester's.** `Kind.describe(params)` renders the title,
  plan and scopes from the same typed params the handler will run. The requester's own words
  (`reason`, `evidence`) are stored and shown apart, labelled as theirs. A request cannot say one
  thing and do another.
- **The page leads with what is asked this time, then the buttons, then the standing explanation.** A kind's
  plan stays above the buttons, because it is what is being approved; only a kind whose plan reads the same
  every time (`STANDARD_PLAN` in `ApprovalPage.tsx`: `agent.act_as`) leads with its `summary` instead.
- **It links to the session asking** (`ApprovalRequest.session`, card `session_url`), set at filing from
  the act-as grant's conversation or the request's own provenance, and shown only to a viewer who may
  read that session (`cards.session_url`).
- **The conversation that asked hears the outcome** (`asker.py`): one canopy message, which starts its next
  turn, for a yes, a no, a failure, an expiry or a supersession. Never for a yes that itself went there (`agent.outbound`), a withdrawal, in an archived
  session, or for a kind with `Kind.tells_asker` false: `agent.act_as` says only a yes, in its own turn (`act_as_news.py`). New keys
  for an approved AWS role are told the same way, only when the last ones had already run out.
- **The authority is the approver's own.** Each kind's `may_approve(user, params, described)` is the
  same rule the real route enforces, and `execute` runs as the approver. The person a request is
  about never approves it (`Described.about_email`), and an agent's login never decides one, whatever it
  administers (`authority.is_agents_login`). `services.create` refuses a request nobody could
  approve (422).
- **Hard-coded, not routed to a model.** A kind is Python (`apps/approvals/kinds/*.py`): typed
  params, `describe`, `may_approve`, `execute`, registered with `@register`. The registry is
  `GET /api/approvals/kinds`.
- **Decided once.** `services.decide` locks the request row; a second decision is a 409 naming who
  got there first. An approved request whose handler refuses ends `failed` with nothing changed
  (`kinds.ExecError`). Statuses: `ApprovalRequest.STATUSES`; `ApprovalEvent` is the audit trail.
- **A link never decides by itself.** The email's buttons open the request with the choice made, to
  confirm (mail scanners open every link: `channel_email.py`). A Slack click decides, but only from
  the DM canopy sent THAT person for THAT request, matched on the message ts
  (`apps/slack/approvals.py::handle_click`). A decision carries no passkey step-up, except for a kind with `Kind.step_up` (a card says so in its `step_up`; among them `vault.attach_agent`, which stands in for a route that needs one; `agent.definition.publish`, so a turn acting as an admin never approves an agent's change it was asked for; `agent.aws_role`, because it grants AWS account rights; `agent.credential_change`, as changing an agent's vault by hand needs one): `services.decide` approves such a kind only when its caller verified the passkey, which only the web page's ceremony does.
- **A passkey kind is approved with a touch made for THAT request, never a recent one.** The page begins
  a WebAuthn assertion for the request and approver (`apps/approvals/api.py::begin_approve_approval`,
  slot `approval:<id>:<user>`) and approves only on its verification (`finish_approve_approval`), in a
  browser, by a person who may approve it. The recent step-up window that other passkey routes
  accept (`apps/passkeys/stepup.py::require_recent_step_up`) does not approve one: `decide_approval` refuses it with 403
  `passkey_for_this_request`, so a passkey touched for something else a minute ago never carries an
  AWS role or a vault attachment through. A kind with `Kind.choices` (act-as-you's access) takes the
  approver's pick with the touch.
- **A personal kind is addressed to one person, about their own authority.** `agent.act_as`
  (`kinds/agent_act_as.py`, filed only by `POST /api/me/act-as-requests/`, `api_act_as.py`) asks the
  person a turn is for whether its agent may act as them. Its approver may not be a member of the
  agent's workspace, so `Kind.personal` makes it seen and decided by that person alone, whatever their
  workspaces, and by nobody else (`api.py::_visible`, `list_approvals`), on `/approvals/<id>`
  (`cards.url`); `POST /api/approvals/` refuses to file one; it reaches them whatever their
  approval-card preference (`delivery.deliver`). `Kind.lapsed` closes one whose ask is over (the turn
  ended), as `expired` with its reason, which the page and the asking conversation show, and `Kind.closed` carries a decline, withdrawal or expiry back to its own record.
- **Work for an agent in another organisation is handed over by the person who asked for it.** `agent.work_request`
  (`kinds/agent_work_request.py`, personal, `step_up`, filed only by `POST /api/me/work-requests/`,
  `api_work_requests.py`) starts one turn of that agent as the person's own request, after they read the whole brief
  and what their yes covers: [dispatch-approval.md](dispatch-approval.md) § Another organisation. A person may let one
  pair of their agents skip the passkey while they are in the conversation (`live_yes.py`, same section).
- **A note between two of an agent's chats is passed on by the person both are with.** `agent.own_chat_note`
  (`kinds/agent_own_chat_note.py`, personal, `own_route`, `step_up`, `browser_only`, waits
  `own_chat_notes.WAIT_HOURS`) is filed by `leave_note_in_own_chat` alone, for a note that passed every rule between
  the two chats ([access-sessions-and-people.md](access-sessions-and-people.md) § Notes between an agent's own chats).
  The page shows the exact stored text, whole and as plain text, as the agent's own words (`evidence`), with links to
  both chats. `execute` hands back what the request showed: the note is passed on only if its text is the same and every
  rule still holds, else the request is `failed` with the reason. The yes passes the words on; it starts nothing and
  approves nothing they ask for. The chat that asked hears the outcome, without the reason a yes was refused, which is
  about the other chat (`Kind.tells_asker_why`). Chat titles are quoted cleaned (`own_chat_notes.title_of`). When the note is deleted with either chat's words, or by retention, the
  request loses its text whatever was decided, and closes if it waited (`signals.py::_forget_note`).
- **A `browser_only` kind is shown to no token.** The API answers one of its person's tokens, an agent's login and
  a chat's token alike, as if the request did not exist (`api.py::_visible`); it raises no alert, which tokens read and
  the event log copies; its Slack message, push and email say that something waits, without its words
  (`delivery.outside`); and the settings log, which tokens and admins read, keeps the ids of its rows and neither its
  text, the approver's comment nor why it failed (`kept_out.py`). So canopy does not hand its words to an agent before
  the yes. What an agent can read elsewhere is unchanged.
- **A key names one request of its filer's.** Replaying an `idempotency_key` with another kind, another workspace or
  another requester is a 409 (`services._filed_under`, `api.file_approval`),
  and `POST /api/approvals/` refuses keys that start with the name of a kind only its own route files
  (`kinds.key_reserved_for`), since those end in a row id anyone can guess.
- **Connecting a site is filled in by an agent and signed by an owner.** `workspace.host_site.connect`
  (`kinds/host_site_connect.py`, `step_up`) stands in for registering a host site and linking it to a product. An owner
  of the workspace approves it. The agent reads the values with `discover_site` before it files (a workspace admin's
  login may), rather than asking a person to type them. Its keys come from a Signing keys URL, whose host the preview names; what lets a site do more
  (act-as-you, the reply webhook, Claude calls) is not in it. It lapses once a site of that name is connected.
- **Changing a host site is an owner's yes too.** `workspace.host_site.change` (`kinds/host_site_change.py`) adds
  Site URLs and agents, and sets the Default agent of a site that has none. An admin files it (`Kind.files_with`), as
  its refusals tell what the Host sites page shows an admin. It needs no passkey, as the route asks none for these. It
  only adds (`embed_apps.add`), so a yes given later never undoes a change made meanwhile, and it never lands on
  another site connected since under the same name. Keys, the Sign-in issuer, the MCP server and the
  reply webhook are changed by hand only.
- **Some kinds are filed only by their own route** (`Kind.own_route`): `workspace.test_account.adopt` is filed by
  `POST /api/workspaces/{slug}/test-people/adopt`, which checks who is asking and for which agent's vault; the
  generic `POST /api/approvals/` refuses it. A workspace owner who administers the agent approves it with a passkey
  ([access.md](access.md) § Getting into a workspace).
- **A fleet's new key is one approval, filed by canopy itself.** `fleet.new_key` (`kinds/fleet_new_key.py`,
  personal, `step_up`) is filed on the approvals clock (`file_due`) once the machines a person approved have
  vouched for their RSA key (`apps/harness/fleet_vouches.py`), one request for every organisation they approved
  that fleet for. The page's browser checks each vouch, signs, and sends the signatures as the `attachment`;
  the server stores all of them or none. `Kind.steps_up_session` makes that touch also step up the session, so the
  page can go on to write the approval into the vaults without a second one. Signing on the fleet's own
  page supersedes the request.
- **Superseded, not left pending.** When someone with the authority to take a request's action
  takes it directly, the request is closed by `services.supersede`: `cancelled`, result
  `{"superseded": true}`, a comment naming who acted, and no authority asked of them (the route
  already allowed the act). `agent.definition.publish` uses it: publishing
  a draft directly (a person, an act-as agent, or another agent that administers the target)
  closes the draft's open request. That kind is filed only for a draft no agent may publish: an
  agent's draft of itself, or one by an agent that does not administer the target
  ([stored-agents.md](stored-agents.md)).
- **A fenced AWS role is a grant a person approves, never a standing list.** `agent.aws_role` is filed
  only by `POST /api/agents/{slug}/aws-role-requests` (`apps/approvals/api_aws_roles.py`) for a role in
  `settings.CANOPY_AWS_ROLE_AGENTS`; its one param is the server-made `AgentAwsRoleRequest`, so the
  preview (agent, role and ARN, `settings.CANOPY_AWS_ROLE_SUMMARIES`, duration) is the server's. Only an
  owner of the agent's workspace or a canopy superuser may approve it, never an agent's login and never
  an agent's admin as such (`apps/approvals/kinds/agent_aws_role.py::AgentAwsRole.may_approve`). Approving makes a grant
  that `aws-credentials` vends under until it ends or is revoked; the rules are
  `apps/agents/api_aws.py`'s module docstring. **A request and its grant belong to the one conversation that
  asked**, read from its login (`apps/agents/aws_askers.py`), or to the person whose own token asked outside any,
  and whoever holds a grant may end it early (`Asker.holds`), never lengthen or change it;
  the preview names that conversation, links it and says who or what started it. **A request that
  names its AWS `actions` gets keys that can make only those calls**: `apps/agents/aws_limits.py` stores them as
  `AgentAwsRoleRequest.limits` and builds the one STS session policy every signer sends (`aws_sealed.sts_request`), first
  keys and renewed. An action given an ARN is held to it; a name limits the action only; the preview says which. One that
  names none gets the whole role, and the preview says nothing enforces the reason. Two grants are never added together
  (`aws_grants.live_grant` says which answers; `grant` picks one). The preview says when the asker already holds the
  role (`kinds/agent_aws_role.py::already_held`). **What a role can never do is one list beside the roles**,
  `settings.CANOPY_AWS_ROLE_NEVER`, copied from the roles' own denies: the preview shows it, and a request whose
  `actions` name something on it is refused before anyone is asked (`aws_grants.refused`; the reason's prose is
  never matched). So is one AWS would refuse part way: a name AWS does not have, or a stack change whose keys could change
  nothing in the stack (`aws_limits`). What a call often needs as well is only said, never added (`also_needs`). The limits hold the keys, not a role a
  CloudFormation stack has of its own: any request that changes a stack says so on its page (`cloudformation_acts`). A request filed with `delivery: sealed` (`aws_sealed.py`)
  may be approved only by someone who also holds the role's sealed key (`may_approve` asks
  `aws_sealed.may_mint`); its card's `client_step` (`Kind.client_step`, `aws.sealed_session`) has
  the page make the session in the approver's browser on the approval's one passkey touch, which
  also opens their vault key (`frontend/src/aws/sealedSession.ts::approveSealedGrant`), and send it
  as the approval's attachment.
- **An agent's change to its own vault is approved by a vault manager, never by the agent.**
  `agent.credential_change` (`kinds/agent_credential_change.py`) is filed only by
  `POST /api/agents/{slug}/credential-requests` (`apps/approvals/api_credential_changes.py`); its one
  param is the server-made `AgentCredentialChange`, so the preview (each name as new, changed or
  deleted, with a length and fingerprint, never a secret value) is the server's. Only someone who
  could make the change by hand approves it (`credential_changes.may_manage`), with a passkey, and
  approving writes exactly the names and deletions filed. One that sets values has a `client_step`
  (`vault.credential_change`): the approver's browser writes each value under the agent's vault key
  on the approval's one passkey touch (`frontend/src/vault/credentialChange.ts`) and sends them as its
  attachment, without which it is not approved. `Kind.closed` (also called for a
  failed handler, whose writes were rolled back) closes the request and drops its ciphertext
  ([vault.md](vault.md) § An agent asking to change its own vault).
- **An outbound act a manual turn cannot approve itself is filed, never relayed.** In manual mode a
  verified `write` asker's own yes covers their sends and publishing; anyone else's outbound waits for
  the agent's owner or an admin ([access.md](access.md) § Turn mode). For that wait the agent files
  `agent.outbound` (`kinds/agent_outbound.py`, whose `Params` are the one act, exactly) and who asked
  (`asked_by`, who never approves it). Its owner and admins get the card
  (`may_approve` is `Agent.is_admin`); approving starts one turn of the agent as the approver, its
  prompt rendered from the params, covering that act only, in the conversation that asked when canopy-web proved which that
  is ([dispatch-approval.md](dispatch-approval.md) § A yes given after the hand-over, or further down). The agent reads a decline with
  `GET /api/approvals/{id}`; it never asks the person in front of it to carry the question.
- **What only the approver's browser can supply travels with the approval.** `Kind.attachment`
  checks it before anything runs (a refusal is a 422 and leaves the request waiting) and `execute`
  takes it in the same transaction (`services._extras`, which also passes a `choices` kind's pick),
  so a kind's own record is never half-made: a sealed AWS grant is approved together with its
  session or not at all.
- **A passkey kind offers no Approve anywhere but its page.** The card says `step_up` and carries
  `page_url` (`cards.py::build`); in Approve's place the Slack DM, the alert and the email offer a
  link to the request's page (`cards.STEP_UP_APPROVE`), the push opens that page, and the page asks
  for the passkey. Decline needs none and stays on every channel.

- **A kind may be the platform's to file** (`own_route`): `app.job` is made only by an app's action
  ([workspace-apps.md](workspace-apps.md) § Jobs), never through `POST /api/approvals/`.

## Delivery (`delivery.deliver`)

Who is told is `Kind.recipients`: the people accountable, not everyone who could approve (by
default the workspace's own direct admins and owners, not the parent organisation's owners
reaching it by inheritance; an agent kind overrides it), capped at `delivery.MAX_RECIPIENTS`.
Anyone else with the authority still sees the request in `GET /api/approvals/` and can decide it.
Once per person per channel (push and Slack first, email only to someone neither reached);
`approvals.backstop` (`apps/approvals/apps.py`) delivers a pending request nobody was told about
and expires the undecided. A request in a workspace below another uses the organisation's Slack.
After any decision every Slack copy is rewritten.

A pending request, unless its kind is `browser_only`, is also an alert of kind `approval_request` (`alerts_approval.py`), scoped by its
kind, with the kind's Approve / Decline as server actions (`via: alert`); a person who could not
approve it has no actions and so does not see it.
