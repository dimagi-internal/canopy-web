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
good nor bad) and where to look into it (`href`, a page under the workspace). The page opens with what moved
most between the last two whole weeks (`frontend/src/pages/pulse/pulseMath.ts::movers`): good news and bad apart,
activity never, and a count only when it moved by a fifth as well as by a floor, so noise is not news.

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
(`apps/pulse/migrations/0003_seed_finding_initiative.py`), `unknown` where the logged change does not say.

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
  `brain.finding.evidenced`), and the median days from raised to done. A reference added later counts for the week
  the finding was done in, so that share is the one number a finished week can still move.
- **Predictions that held** (`brain.prediction.checked`) and **agreement with the shadow auto-decider** (the
  `shadow`/`agreed` of a decision fact; brain-findings.md § The shadow auto-decider).

- **Random audits** (brain-findings.md § Random audits), each label weighted by frame / drawn: findings right on a
  uniform sample of everything raised (unbiased precision), problems Brain caught among those a person named in
  randomly drawn sessions it read (recall, matched by type), problems per audited session (incidence, the outcome), and
  the Brier score of stated confidence (calibration). These lead the lens.
