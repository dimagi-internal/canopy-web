# Recipes — one-off AI work made repeatable

A **recipe** is a person's one-off AI work captured so it can be run again: a one-shot
prompt, how to judge a run of it (`reference`, what a run is scored against and never
ground truth; `metrics`), and what it was captured from (`made_from`). The prompt is
versioned; each attempt is a **recipe run**, scored and diagnosed, and the next version
says what changed and why. On canopy a person sees, per run, the person's message exactly
as sent and the exact prompt the agent received, what happened (steps, and the tools and
skills each unit used), and the output (results, scores, diagnosis); copies the last run
into a new attempt, fresh or building on earlier runs; shares one run by link; and lets
runs go after sharing.

Code: `apps/recipes` (framework tier, L2 features — see `ARCHITECTURE.md`); start at its
`models.py` docstring, then `access.py` (who), `services.py` (what happens) and `api.py`
(the routes, `recipes_*`). Routes and bodies are `api.py` / `schemas.py` and the OpenAPI
schema. The pages are `frontend/src/pages/recipes/`: the list, one recipe (where it stands,
its latest run and what is next, its runs, a curve of one metric, its versions), one run,
and the public shared run at `/w/<ws>/recipe-share/<token>`. They are written for someone
who lands from a link and did not follow the work: a run is named by its title, the
machine id is secondary.

## Rules

- **A run is an `AgentRun`, not a second run table.** `services.start_run` writes an
  `AgentRun` with `kind="recipe"`, `subject` the recipe's slug and `ext_id`
  `<slug>-YYYY-MM-DD-NNN` (`agent_runs.documents.next_ext_id`, retried on a race), and a
  `RecipeRun` beside it for what only a recipe run has (the request as sent, inputs, units,
  diagnosis, headline, retention, share token). Steps, artifacts and verdicts are written
  through the agent-run store (`DbRunStore.upsert_step`, `record_artifact`,
  `record_verdict`) by `api.recipes_run_update`.
- **One module decides access: `access.py`.** A recipe's `access_scope` names the list:
  the workspace's members, a project's readers (`project_read_q`, so a personal project's
  lead and its agents' logins only), or an agent's access list (`turn_context.for_asker`
  not refused). It is always ANDed with membership of the recipe's workspace (app members
  excluded). Whoever may view the project or agent views the recipe; whoever may edit it
  edits the recipe: a workspace recipe needs `content.write` there, a project one the
  project's own rule (`agents.gates.may_edit_project`), an agent one an editor of the agent
  (`access.may_edit_agent`) or its admin. Deleting is the creator's, or a workspace admin's
  (`retention.manage`). Unreadable is a 404, never a 403. A run inherits its recipe's
  access; the agent running it also writes it under its own login (`access.may_write_run`).
- **Lists read once.** `access.readable_q` is one filter: an agent-scoped recipe's agents
  are judged once each from `Standings`, never per row.
- **The generic run routes ask the recipe's rule.** `apps.py` registers the kind on
  `agent_runs.kinds`, so `/api/agents/{slug}/runs/…` and `/api/agent-runs/…` hide a recipe
  run from whoever its recipe hides it from, refuse its writes to whoever may not change
  it, refuse to fork it (409: the fork would be a plain run every reader of the agent sees)
  and refuse to start one (422: `recipes_run_create` starts it). A DDD package never reads
  one as its record (`runs.aggregate._run_record`).
- **The scope names its list, in the database.** `Recipe.clean` and the check constraint
  `recipes_recipe_scope_names_its_list`: a project exactly when scoped to one, an agent
  when scoped to one, both in the recipe's tenant tree. `models.drop_or_unset_agent`: an
  agent-scoped recipe goes with its agent; one that only defaulted to it keeps going.
- **Versions are append-only** (`RecipeVersion.save` refuses an update), numbered 1..n
  under a lock on the recipe (`services.add_version`).
- **A fresh run carries nothing of earlier runs; a building-on run is told to extend and
  correct them.** `services.compose_prompt` renders the version's prompt with `inputs`
  (`{{name}}`), and only for `builds_on` adds each earlier run's artifacts (their links)
  and diagnosis under `BUILDS_ON_HEADING` with `BUILDS_ON_RULE`. A run builds only on
  runs of its own recipe. The composed prompt is kept on the run (`RecipeRun.prompt`).
- **What was sent is recorded, never reconstructed.** `RecipeRun.request_as_sent` is only
  ever a person's real message, verbatim, with `request_source` (where and when it was
  sent); with none, it stays blank and the pages say no message was recorded. A version's
  `request_template` is a template, shown on the recipe page only, never as sent.
  `RecipeRun.prompt` is exact when `prompt_exact`: set by whoever records the run (create
  or update with `prompt`), or by a dispatch, which records what the queued turn was told
  (`api._enqueue`); otherwise it was composed from the version and the page says so. A
  unit may carry its own exact `prompt`. A share link shows neither prompt.
- **A run's title is its `AgentRun.label`.** `services.run_title` reads it; a run started
  without one carries the recipe's title there (what the generic run pages show), which
  reads as no title, and the pages fall back to "Run N · vX".
- **A recipe's metrics decide how every page shows a number.** `Recipe.metrics` items are a
  name or an object with `key` and optionally `label`, `format` (`schemas.METRIC_FORMATS`),
  `hint` and `higher_is_better`, other keys kept (`schemas.check_metrics`). The pages
  (`recipeParts.tsx::metricSpecs`, `MetricValues`) show them in the recipe's order with
  their labels, "—" where a run lacks one, the hint as a tooltip; a headline value is a
  scalar or `{value, scope}`. A verdict names its metric in `criteria.metric`.
- **Copying keeps the agent and records the lineage.** `api.recipes_run_copy` starts the
  new run on the copied run's agent with `AgentRun.forked_from` the source; `builds_on`
  defaults to the run copied.
- **Dispatch is an agent turn's gates, exactly.** With `dispatch`, `api._dispatch_gates`
  runs `turn_gates.check_shape`, `resolve_target`, `check_asker` and `clis.refusal`
  before anything is written, then `harness.enqueue_turn` (origin `api`,
  `idempotency_key` `recipe-run:<ext_id>`, `origin_ref.recipe_run`) with the caller as
  initiator; the turn's prompt is `services.dispatch_prompt`.
- **A share link reads one run's page and nothing else.** `recipes_run_share` mints or
  revokes `RecipeRun.share_token`; `GET /api/recipes/shared/{token}/` (`recipes_run_shared`,
  anonymous through `apps/common/middleware.py::_is_recipe_run_share_link`, not an MCP
  tool) returns the run's title, the request and its source, steps, skills, artifacts,
  verdicts, diagnosis, headline and the recipe's metrics — never a unit's session or
  prompt, the run's state or its prompt; sessions stay under the session
  ACL. A wrong, revoked or other-workspace token is a 404.
- **A page shows an action only where the API says so.** `RecipeOut.may_write` /
  `may_delete` and `RecipeRunOut.may_write` / `may_delete` are `access.may_write`,
  `may_write_run` and `may_delete` for the caller; the pages never decide it themselves.
  `RecipeRunShareOut.page_url` is the public viewer, a scoped viewer in
  `apps/common/middleware.py::_SCOPED_VIEWER` like the other share pages.
- **Runs go when asked.** A run's `delete_after` (or its recipe's
  `default_retention_days` at start) is enforced by `retention.sweep`, hourly on the
  off-request clock and by `manage.py recipe_run_sweep` (`--dry-run`); it deletes the
  `AgentRun` with its steps, artifacts and verdicts. Artifacts outside canopy are untouched.
