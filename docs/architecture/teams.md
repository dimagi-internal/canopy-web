# Teams: closed spaces inside a workspace

A team is a few people and agents with a space of their own inside a workspace. Only the people and agents on its member list can see it. The workspace's owners, admins and superusers see nothing of it unless they are on that list, and a canopy operator sees nothing of it through the API or the app. (Whoever runs the deployment can still read its database and Django admin, as for everything in canopy.)

Start reading at: `apps/workspaces/teams.py` (make, list, who may be added, leaving), `apps/workspaces/api_teams.py` (the routes), `Workspace.kind` and `Workspace._check_team_shape` in `apps/workspaces/models.py`.

## What it is

A team is a `Workspace` row with `kind = "team"` whose `parent` is the workspace it is in. So every reader of its agents, sessions, mail, tasks, files and settings asks the one membership authorizer (`apps/workspaces/services.py`), and the workspace's routes and roles work on it under the team's slug. People never make or manage "a workspace" for it: they see a team inside their workspace.

- It always has a parent, holds no workspace and no other team, stays where it was made, and cannot be turned into a workspace (or the reverse).
- Its slug ends in random characters, so making a team never tells its maker that another has the same name.

## Its address

A team's pages are at `/w/<workspace>/teams/<key>/…`, under the workspace it is in, never beside the workspaces. `<key>` is the team's slug without its workspace's prefix: `strategy-virtual-board-94a5` is at `/w/strategy/teams/virtual-board-94a5/`. The workspace switcher lists no team (unless the caller is not in its workspace, when it is their only way in). On a team's pages it shows the team's workspace, and a line under the top bar reads "Strategy › Virtual board (team)".

Only the address bar changes. The team's slug is its primary key, so the app still routes, links and calls the API with `/w/<slug>/…`: `frontend/src/lib/teamPaths.ts` wraps the browser history so the router reads the nested address as the team's slug and writes the nested address back. An old `/w/<slug>/…` link still opens, and its address is rewritten to the nested one once the caller's teams are known. The login gate admits a team's public links at the nested address too (`apps/common/middleware.py::_SCOPED_VIEWER`).

## What does not cross its edge

| | Rule | Where |
|---|---|---|
| Workspace roles | None flow down. A team's owner is an owner by their own row, and the last one cannot step down. | `services._inherited_role`, `Workspace.role_ancestor_slugs` |
| Access lines | The workspace's defaults do not reach a team's agents, and no line on such an agent, of any kind, lets in someone who is not a member. | `apps/agents/grants.py` (`lines_for`, `resolve`) |
| App member access | Cannot be turned on for a team's agent. | `apps/agents/member_access.py` |
| Agent roles | A team defines none of its own; it uses the ones defined above. | `apps/agents/roleadmin.py` |
| Vaults | Vaults attached to a workspace above do not attach to it. | `apps/agents/credentials/workspace_vaults.py` |
| Projects and recipes | Not shared out, and nothing is shared in. | `apps/agents/services/projects.py`, `apps/recipes/` |
| Learning | Settings, learners and coaches above do not cover it. | `apps/brain/registry.py`, `apps/brain/learning_reads.py` |
| Email | Its agents know their own members as senders, nobody else. | `apps/agents/agent_ask.py` |
| Failures | A failed turn in a team is not handed to the organisation's debugging agent. The team's owners and admins are told which agent failed, by an alert nobody above the team sees. | `apps/harness/auto_debug.py::_in_tree`, `apps/harness/alerts/team_turn.py` |

What does reach it, because it is how the machinery runs and shows nobody anything: a hold or stop on the workspace above, its retention, its runner order, its mail domain, and the connection apps set up there.

**A team address.** A team may have one address on a mail domain it may use (route kind `team`, set by its owners and admins in its Email settings). Mail to it reaches each of the team's agents that has its own address, as if written to that agent; one an agent of the team sends to it reaches the others. The workspace above sees neither the address nor its mail (`docs/architecture/mail.md` § Team address).

**A walk down the workspace tree leaves teams out** unless the caller says `teams=True` (`services.descendant_map`). That is allowed only where the answer is then cut to the reader's own memberships, or nothing is shown. `tests/test_team_tree_walks.py` lists each one with its reason.

**What is written down or counted because of a team says nothing of it outside.** The events, settings and call logs kept in any other workspace have a team's slug replaced by "elsewhere" and the team's own rows left out (`teams.conceal`, called where each log writes). Making a team, and losing a machine one of its agents ran on, are recorded in the team. Lists and counts that a machine's administrator or a workspace's owner reads (open sessions, queued and stopped turns, a role's usage, the mail ledger) leave out the teams they are not in (`teams.hidden_from`). A refusal a team causes says "something private to other people". That last one is deliberate: deleting the workspace has to be refused, and a false reason would be worse.

## Who is in it

- **Making one** takes `members.manage` on the workspace. Its maker is its owner and only member.
- **Adding** is picking from people and agents already in the organisation (`GET …/team-candidates`, then `POST …/members/`). There are no invites and no access requests: someone new joins the organisation first.
- **Its agents** are moved in (`POST /api/agents/{slug}/move`) or made there. A new team gets two default lines (`member_access.open_to_team`): every member may ask its agents, and editors and above may drive them. An agent that should act in the team with its own login is added as a member too, which is also what lets one of its agents ask another.
- **An agent's own login belongs where its agent lives.** It can always be added to that team, and stays when it leaves every other workspace (`teams.home_of`).
- **Leaving the organisation** leaves its teams (`teams.leave_with_organisation`). If that was the last owner, the person with the highest role who has been there longest becomes owner. A team with no person left has no owner, and `manage.py team_owner <team> <email>` names one.

## Which machines run its work

A runner serves a team only if the runner's owner may work in the team (`apps/harness/routing_orders.py::runner_tenant_slugs`). The owner of a machine can read what runs on it, so put a team's agents only on machines whose owner is in the team. Someone who administers such a machine without being in the team sees none of the team's sessions through canopy.

The team's page (`/w/<team>/team`, `GET /api/workspaces/{team}/team`, `apps/agents/api_team.py`) lists the machines its agents run on, by each agent's runner order, leaving out a machine that can never run that agent.

## Lending an account to a team

An owner or admin of a team can lend it a Google account once: their own, or the Google account of an agent they own (`google_mint.lending_agent`). Every agent in the team can then use it, including agents added later, until it is withdrawn (`credentials/team_lending.py`, `models.TeamCredential`). It starts on the team's page or with `POST /api/workspaces/{team}/team/google/lend {account, services}`.

- **The sign-in.** It runs as a delegation to one of the team's agents would (vault.md § Connect your own Google account). The mint row names the team (`AgentGoogleMint.for_team`), and the runner of one of the team's agents finishes it. That runner seals the token to every machine that would hold a delegated credential of the lender's for ANY agent in the team, plus the lender's own vault key (`team_lending.recipients`). Google sends the lender back to the team's page.
- **Bound to the team.** The value is `zks1`/`zks3` under the binding `team:<slug>` (`team_lending.binding_id`), where an agent's entry has its agent id. A copy for one team cannot be served as another's, or as one agent's entry. It is stored once, on the team, never per agent, and never under a vault key.
- **Who gets it.** It is part of a runner's resolve, under `delegated`, with `binding_id` and `team` set (`team_lending.resolve_payload`), for any agent of the team while all of these hold:
  - the agent is still in the team;
  - the lender is still an owner or admin of the team;
  - the lending agent, if there is one, is still the lender's;
  - the machine is one that may hold it for that agent.
  An agent's own delegated entry of the same name comes first. When an agent leaves, or the lender stops being an admin, it stops at once; there is no copy to delete.
- **Keeping it.** A machine that holds it re-seals it for the machines waiting for it (`team_lending.keeper_work`, `reseal`). The keeper is given one agent of the team at a time, and judges that agent's waiting machines by that agent's endorsements and signed record. The re-seal goes to the agent's `…/vault-keeper/{agent}/delegated/{name}` route, which finds the team's entry when the agent has none of its own. `team_lending.prune` (run by `manage.py prune_delegated_recipients`) drops machines that may no longer hold it.
- **Seeing and withdrawing.** The team's page lists each lent account: who lent it, its services, the machines that can open it and those still waiting. Never its value. The lender or an owner or admin of the team withdraws it (`DELETE /api/workspaces/{team}/team/lent/{id}`). As with any delegated credential, revoke it at Google too.

## What a member can still do

A member can make a public link to something in the team, or post it to Slack, as anywhere else in canopy. Those are their own acts, under their own name. A team keeps others from looking in; it does not stop its members from telling.

## Tests

`tests/test_teams_never_leak.py` walks every GET as the workspace's owner, admin, superuser and editor and as a canopy operator, and finds nothing of the team, its address included. `tests/test_mail_team_address.py` covers the team address. `tests/test_team_records.py` covers what is written down, counted and refused. `tests/test_teams.py` covers making, adding and leaving. `tests/test_team_lending.py` covers lending an account to a team.
