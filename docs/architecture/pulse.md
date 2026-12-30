# Pulse: every workspace, week by week

Pulse answers, for any workspace, the question analytics does not: **what is Canopy doing for us, and is it
getting better?** Analytics counts activity (turns, tokens, sessions). Activity is the cost, not the value, so
every Pulse number answers one of three questions, and activity appears only labelled for what it is or as the
denominator of a share. Page: `/w/:workspace/pulse`; the superusers' view of every organisation is a tab of
`/system`.

## Rule

**Every Pulse number is a `Measure` declared once in `apps/pulse/measures.py` (`MEASURES`) and counted from the
analytics fact log alone (`apps/pulse/counts.py::count`).** A screen draws the measures it is sent, in order, and
never names one itself; a new measure is one entry there, and a new fact it needs is a kind in `activity.KINDS`
emitted at its one source (`docs/architecture/analytics.md`).

A measure also says whether its lens leads with it (`headline`: three per lens, never activity, which is neither
good nor bad) and where to look into it (`href`, a page under the workspace).

**The page opens on the Overview: how it is going, then what to do next.** It must read on a phone. In order:

- one line each for what is getting better and what is getting worse, over the lenses' headline measures;
- **a card per lens**: one measure (the lens's `lead`, or any other the reader picks), its value, its weeks as a line
  (tap or arrow to a week to read it), the word for where it is heading and the agents most of it came from;
- **Worth doing next**: a few of the findings the reader may decide (§ What to do next).

What is picked lives in the address (`weeks`, `view`, `<lens>=<measure>`, `repo`), so a view can be sent to someone.

**The server says which way a measure is heading, never a screen** (`apps/pulse/trends.py`), so the page, a dynamic
view, an agent and an email use one word for one set of numbers. `trend` compares the average of the newest whole weeks, up
to `SPAN` (3), with as many before them: `rising` or `falling`, `good` or `bad` by the measure's `better`, `steady`
below its unit's `FLOOR` or, for anything but a share, a tenth of where it was. The week still growing never counts,
and one week is never a trend. `lead` is the lens's first headline with a trend to tell. `agents` names the few most
of a measure came from over the same weeks (`DRIVEN_BY` says which measures agents' own numbers add up to), only for a
viewer who runs every workspace the lens counts.

**All measures** (one tap) is the full page: every lens with its headline cards and its table, one set of column widths
for all of them so a week is in the same place down the page. Its Change column is the same `trend` the overview says in
a word, so the two views never disagree. A measure with nothing counted yet is named under its table, not drawn.

## What to do next

`GET /api/workspaces/{slug}/pulse/opportunities` (`apps/pulse/opportunities.py`) is the open findings the caller may
decide (`brain.review.decidable`), ranked by Brain's `review.score` and lifted when the pulse already shows what they are
about. `because` says it as a fact: the finding is about an agent most of the failed runs came from, or it has waited
21 days or more. It never claims the fix will move the number. Each comes with what is wrong, the fix and what the
caller may do, as a `BrainOutputOut`; the card's buttons are the Brain page's own calls. `places` counts them by the
repository the fix belongs in, and `repo` narrows to one.

It is a route of its own because a finding's words are not for everyone the numbers are for: it answers the person
themselves, never a turn's or an agent's token, and it stays out of the dynamic-view catalog (a test pins that).

## Building on the numbers

A [dynamic view](dynamic-views.md) reads the pulse as its viewer through the catalog's `pulse` and `pulse_products`, so
anyone can lay the same numbers out another way without new code here. A measure's `unit` says how to write it: `ratio`
is times (2.5×), `number` a plain decimal.

## Lenses and tiers

| Lens | Question | Who sees it | Over which workspaces |
|---|---|---|---|
| `org` (Adoption) | Is it spreading and sticking, and what got done? | any member | the workspace and every one below it the viewer is a member of |
| `you` | Is it doing more for you, for less of your effort? | any member | the same, only the facts whose actor is the viewer |
| `builder` (Platform) | Is the platform getting more reliable, and doing more on its own? | whoever runs the workspace (`logs.read` on it) | the tree below it where they hold `logs.read` |
| `learning` (Learning) | Is Brain working: does it see enough, do its findings get decided, and do its fixes hold? | the same | the same |

`apps/pulse/service.py` decides the lenses and their scopes **before** anything is counted: a lens the viewer
may not see is never computed for them, so nothing past their tier can leak through a field someone forgets to
drop. The per-agent and per-person tables (`events.analytics.tables`, the one aggregation behind every
analytics table) come with the `builder` lens only.

The superusers' read (`GET /api/system/pulse`, gate `superuser`) shows the `org`, `builder` and `learning` lenses of every
organisation (a workspace, never a team, with no parent) and its tree, **totals only**: no table and no person.
A superuser holds no workspace access (`roles.md`), so nothing there names what is inside one.

## Weeks, and why nothing is stored

A week is Monday 00:00 to the next Monday, UTC (`apps/pulse/weeks.py`); the week the clock is in is `partial`.
`count` reads one week more than it shows, so "came back" has a week before the first one shown.

The fact log is append-only and retention never purges it, so a finished week counts the same every time it is
read. Pulse therefore keeps no snapshot table and runs no job: there is nothing to go stale or fall behind. The
cost is a fixed handful of grouped queries whatever the number of weeks, workspaces or people
(`apps/pulse/tests/test_pulse.py`).

## The facts it counts

Besides turns, chat messages and the people behind them, Pulse counts three facts that exist for it, each from
the one place its event happens:

- `task.done` (`activity.TASK_DONE`): written by `agents.work.record_changes`, the one writer of a task's
  history, when a status becomes done. Its `ref` is the history row, so a task done, reopened and done again is
  two pieces of finished work. A recurring template never completes; its instances do.
- `brain.finding.raised` (`activity.BRAIN_FINDING_RAISED`): a new finding from `brain.emit` (a repeat that folds
  into an open one is not new); `meta.came_back` when it repeats one already done.
- `brain.finding.decided` (`activity.BRAIN_FINDING_DECIDED`): a finding's FIRST decision,
  `brain.findings.set_status` moving it off `open`, with `meta.age_days` since it was raised and `meta.initiative`
  (brain-findings.md § A finding's lifecycle).

Brain facts carry the learner, its purpose class and the finding's type word (`brain.budget.finding_type`, a
closed vocabulary) and never a finding's title or body. `manage.py backfill_activity --only tasks,findings` seeds
all three from the history that exists, and the deploy runs it once through a data migration
(`apps/pulse/migrations/0001_seed_task_and_finding_facts.py`). A finding's first decision is not kept apart
from its latest status, so a backfilled decision is the status the finding has now, at `status_at`. A decided or
done fact recorded before facts carried an initiative gets one from `backfill_activity --only initiative`
(`apps/pulse/migrations/0003_seed_finding_initiative.py`), `unknown` where the logged change does not say. A done fact
recorded without an outcome signal gets the one its finding is checked by from `backfill_activity --only signals`
(`signal_derived` when read from `fix_belongs.agent`), and every logged change of a finding from done back to open or
accepted gets its reopened fact from `--only reopened` (`apps/pulse/migrations/0004_seed_fix_signals_and_reopened.py`).

## Is Brain working? (the Learning lens)

Brain is judged by measures that do not flatter it; their definitions, and the research behind them, live in the
`dimagi/brain-research` project (its metrics page). The lens counts Brain's own record (`apps/brain/facts.py`, every brain
fact in one module) through `counts._count_brain`:

- **Coverage**: sessions the learning runs read, and the effective number of people whose words were in them
  (1 / sum of squared shares), from `brain.run.finished`. Near 1 means Brain learns from one person.
- **The loop**: findings waiting at each week's end and those waiting 21+ days (a stock, so it reads every finding fact
  before the window), findings decided and days to decide, from `brain.finding.raised` / `.decided`.
- **Fixes that held**: of findings done 28-35 days before the week began, the share not raised again (`recurs_of`)
  within 30 days, from `brain.finding.done`.
- **Fixes of the week**, from `brain.finding.done`: those done with no one asking (`initiative` unprompted: is Brain
  improving the system on its own?), the share that say what fixed them (`refs`, or a later
  `brain.finding.evidenced`), the share **proven by a test** (`tests` on either fact), and the median days from raised
  to done. A reference added later counts for the week the finding was done in, so those shares are the numbers a
  finished week can still move.
- **Fixes reopened**: findings done that someone set back to open or accepted that week (`brain.finding.reopened`).
- **Fixes whose numbers improved**: of the findings done 14-21 days before the week began whose done or evidenced fact
  names an outcome signal (`signal`), the share `improved` among those with enough runs or calls to judge, each checked
  by `brain.outcomes.check` over the workspaces counted (brain-findings.md § Did the numbers move). Their after window
  has ended before the week begins, so a finished week keeps its value.
- **Predictions that held** (`brain.prediction.checked`) and **agreement with the shadow auto-decider** (the
  `shadow`/`agreed` of a decision fact; brain-findings.md § The shadow auto-decider).

- **Random audits** (brain-findings.md § Random audits), each label weighted by frame / drawn, only those about a round's
  own week: findings that are real problems, of a uniform sample of everything raised (unbiased precision), problems Brain
  caught among those named in the drawn sessions it had read (recall), problems per drawn session (incidence, the outcome),
  and the Brier score of stated confidence (calibration). These lead the lens. Whether they moved is `brain.progress`'s.

## Busy areas

Whoever sees the `builder` lens also gets `areas` (`apps/pulse/areas.py::busy`), over the same workspaces: the parts
of the system whose week was far busier, or far quieter, than the weeks before it. Nothing else in canopy notices an
agent that goes from 25 runs a week to 142 from four people. An area is:

- an **agent**: its runs (`turn.enqueued`, by `agent_slug`) and its failed or lost runs (`turn.finished`);
- an **MCP tool family**: canopy's own MCP tool calls (`mcp.call`) folded by `areas.tool_family`. It drops a client's
  `mcp__<server>__` prefix, then takes the first match of `FAMILY_PREFIXES` (the first word: `kb`, `brain`,
  `knowledge`, …), `FAMILY_PAIRS` (`workspace_app`, `dynamic_view`, `act_as`, …) or `FAMILY_NOUNS` (`session`, `turn`,
  `task`, `project`, …, the first in that order winning), else the first word that is not a verb (`VERBS`), singular;
- a **project**: the runs in sessions tied to a workspace project by a `core` or `adjacent` source link
  (`brain.SourceLink`, matched on the run's `meta.thread`);
- a product **area** (kind `area`, key `<product>/<area>`): its weekly numbers (`products.AreaWeek`), judged by the same
  rule over its requests, actions or views (`apps/pulse/products.py`; `products.md` § Pulse, which also has the
  Products view).

Per area and week it counts the work, the distinct people who started it, and the failures. `areas.judge` then
compares each week with its trailing baseline, the mean of the `BASELINE_WEEKS` (4) weeks before it, so the read
counts four weeks more than it shows:

| Flag | When |
|---|---|
| `spike` | at least `SPIKE_RATIO` (2) times the baseline, at least `MIN_CHANGE` (30) more, from at least `MIN_PEOPLE` (1) people: one power user's jump is a lead |
| `growth` | `GROWTH_WEEKS` (3) rises in a row adding up to at least `MIN_CHANGE`, from at least `MIN_PEOPLE` people |
| `drop` | a week that is over, at most half the baseline and at least `MIN_CHANGE` below it |
| `failing` | only for a product's foundation, and its only flag: `MIN_ERRORS` errors or more, at a share of its use `SPIKE_RATIO` times the baseline's |

A week carries one flag at most, spike before growth before drop. The page lists every area flagged in a shown week
(at most `MOST_AREAS`, the most recently flagged first), links each to its page, and says which learners are aimed
at it (`brain.BrainTarget`: a system learner aimed at the agent, or a learner aimed at the project); a tool family
has none to aim. Ada reads the block on her weekly review and aims the system learner at a spiking agent nobody
watches, for as long as it stays busy. The rule's numbers come back with the areas, so the card states them; the
tests pin each rule and the motivating case (`apps/pulse/tests/test_areas.py`).
