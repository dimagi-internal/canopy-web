import { apiV2, WORKSPACE_HEADER } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'

// The brain page's reads, each PINNED to one workspace (`/api/w/<ws>/brain/…`): that workspace and the ones below it,
// as the viewer's role there allows. Every one is the person's own: the server refuses an agent, a turn's token and
// an MCP client, and answers only with sessions and projects the person already reads.

export type BrainState = components['schemas']['BrainStateOut']
export type BrainLinkPage = components['schemas']['BrainLinkPageOut']
export type BrainStoredLink = components['schemas']['BrainStoredLink']
export type BrainRunPage = components['schemas']['BrainRunPageOut']
export type BrainRun = components['schemas']['BrainRunState']
export type BrainOutput = components['schemas']['BrainOutputOut']
export type BrainScorecard = components['schemas']['BrainScorecardOut']
export type BrainTargetScore = components['schemas']['BrainTargetScore']

const pin = (ws: string) => ({ [WORKSPACE_HEADER]: ws })

/** Canopy learning as it stands at `ws`: counts, learners, runs, removal work. */
export async function getBrainState(ws: string): Promise<BrainState> {
  return unwrap(await apiV2.GET('/api/brain/state', { headers: pin(ws) }), 'Failed to load the brain') as BrainState
}

/** Stored project links of sessions you read, newest first. */
export async function getBrainLinks(ws: string, before = 0): Promise<BrainLinkPage> {
  const res = await apiV2.GET('/api/brain/state/links', { params: { query: { before, limit: 50 } }, headers: pin(ws) })
  return unwrap(res, 'Failed to load stored links') as BrainLinkPage
}

/** Learning runs at `ws` you may see, newest first. */
export async function getBrainRuns(ws: string, before = 0): Promise<BrainRunPage> {
  const res = await apiV2.GET('/api/brain/state/runs', { params: { query: { before, limit: 25 } }, headers: pin(ws) })
  return unwrap(res, 'Failed to load runs') as BrainRunPage
}

/** How each learner target's findings land at `ws`, over the last eight weeks (counts of findings you may read). */
export async function getBrainScorecard(ws: string): Promise<BrainScorecard> {
  return unwrap(await apiV2.GET('/api/brain/scorecard', { headers: pin(ws) }), 'Failed to load the scorecard') as BrainScorecard
}

/** How many findings one read of the list asks for, newest first: the most the server gives. */
export const OUTPUTS_READ = 500

/** What learning produced at `ws` that you may see: `live` (open or being fixed) or `closed`. */
export async function listBrainOutputs(ws: string, status: 'live' | 'closed'): Promise<BrainOutput[]> {
  const res = await apiV2.GET('/api/brain/outputs/', { params: { query: { limit: OUTPUTS_READ, status } }, headers: pin(ws) })
  return unwrap(res, 'Failed to load outputs') as BrainOutput[]
}

/** What learning produced about one project (`<workspace>/<handle>`), with what spans it and others. */
export async function listProjectFindings(ws: string, handle: string, status: 'live' | 'closed'): Promise<BrainOutput[]> {
  const res = await apiV2.GET('/api/brain/outputs/', {
    params: { query: { limit: OUTPUTS_READ, status, project: `${ws}/${handle}` } }, headers: pin(ws),
  })
  return unwrap(res, 'Could not load what learning found') as BrainOutput[]
}

/** What learning found about one thing, whatever it is (`product:<slug>`, `agent:<slug>`, `repo:<name>`, …): about it, to
 *  change in it, or naming it, in `ws` and the workspaces below it. */
export async function listFindingsOn(ws: string, thing: string, status: 'live' | 'closed'): Promise<BrainOutput[]> {
  const res = await apiV2.GET('/api/brain/outputs/', {
    params: { query: { limit: OUTPUTS_READ, status, on: thing } }, headers: pin(ws),
  })
  return unwrap(res, 'Could not load what learning found') as BrainOutput[]
}

/** Put something learned about a project on that project's task list; the task it already is, asked again. */
export async function addOutputTask(ws: string, id: number): Promise<BrainOutput> {
  const res = await apiV2.POST('/api/brain/outputs/{output_id}/task', { params: { path: { output_id: id } }, headers: pin(ws) })
  return (unwrap(res, 'Could not add the task') as components['schemas']['BrainOutputTaskOut']).output as BrainOutput
}

export type ProjectLearning = components['schemas']['ProjectLearningOut']
export type ProjectSession = components['schemas']['ProjectSessionOut']

/** Whether a project is learned from, by whom, and what stops a session being read. */
export async function getProjectLearning(ws: string, handle: string): Promise<ProjectLearning> {
  const res = await apiV2.GET('/api/brain/workspaces/{slug}/projects/{handle}/learning/', { params: { path: { slug: ws, handle } } })
  return unwrap(res, 'Could not load this project’s learning') as ProjectLearning
}

/** The words that mark a session as maybe this project's: the whole list each time. */
export async function setProjectNames(ws: string, handle: string, names: string[]): Promise<ProjectLearning> {
  const res = await apiV2.PUT('/api/brain/workspaces/{slug}/projects/{handle}/learning/names', {
    params: { path: { slug: ws, handle } }, body: { names },
  })
  return unwrap(res, 'Could not save the names') as ProjectLearning
}

/** The sessions canopy guessed may be a project's, of those you read. */
export async function listUnsureSessions(ws: string, handle: string): Promise<ProjectSession[]> {
  const res = await apiV2.GET('/api/brain/workspaces/{slug}/projects/{handle}/sessions/', {
    params: { path: { slug: ws, handle }, query: { tiers: 'candidate' } },
  })
  return unwrap(res, 'Could not load its sessions') as ProjectSession[]
}

/** One thing learning produced, whatever its status or age. */
export async function getBrainOutput(ws: string, id: number): Promise<BrainOutput> {
  const res = await apiV2.GET('/api/brain/outputs/{output_id}', { params: { path: { output_id: id } }, headers: pin(ws) })
  return unwrap(res, 'Could not load that finding') as BrainOutput
}

/** Say that you opened a finding, so agents can tell one people look at from one nobody has seen. Never breaks the page. */
export async function recordOutputOpened(ws: string, id: number): Promise<void> {
  await apiV2.POST('/api/brain/outputs/{output_id}/opened', { params: { path: { output_id: id } }, headers: pin(ws) })
}

export type BrainAutonomy = components['schemas']['BrainAutonomyOut']

/** What learning may fix with nobody asked, and how many of its fixes held (`GET /api/brain/autonomy`). */
export async function getBrainAutonomy(ws: string): Promise<BrainAutonomy> {
  const res = await apiV2.GET('/api/brain/autonomy', { headers: pin(ws) })
  return unwrap(res, 'Could not load what learning may fix by itself') as BrainAutonomy
}

export type BrainLately = components['schemas']['BrainLatelyOut']

/** What learning read and fixed in the last `hours`, what came undone and what it took (`GET /api/brain/lately`). */
export async function getBrainLately(ws: string, hours: number): Promise<BrainLately> {
  const res = await apiV2.GET('/api/brain/lately', { params: { query: { hours } }, headers: pin(ws) })
  return unwrap(res, 'Could not load how learning went') as BrainLately
}

export type BrainLevelName = NonNullable<components['schemas']['BrainPaceIn']['level']>

/** Choose how hard learning works in `ws` for `days` from now; '' goes back to what its fixes earn (its owners and admins). */
export async function setBrainLevel(ws: string, level: BrainLevelName, days: number): Promise<BrainAutonomy> {
  const res = await apiV2.PUT('/api/brain/autonomy/level', { body: { level, days }, headers: pin(ws) })
  return unwrap(res, 'Could not change how hard learning works') as BrainAutonomy
}

export type BrainProgress = components['schemas']['BrainProgressOut']

/** Is Brain getting better, part by part: now against before (`GET /api/brain/progress`). */
export async function getBrainProgress(ws: string): Promise<BrainProgress> {
  const res = await apiV2.GET('/api/brain/progress', { headers: pin(ws) })
  return unwrap(res, 'Could not load how Brain is doing') as BrainProgress
}

export type LearningReads = components['schemas']['LearningReadsOut']
export type BrainLearner = components['schemas']['CapabilityOut']
export type LearnerConfig = components['schemas']['LearnerConfigIn']

/** Turn "Learning reads" on or off at `ws`, or `null` to inherit (its owners and admins, or an ancestor's). */
export async function setLearningReads(ws: string, on: boolean | null): Promise<LearningReads> {
  const res = await apiV2.PUT('/api/brain/learning-reads', { body: { on }, headers: pin(ws) })
  return unwrap(res, 'Could not change learning reads') as LearningReads
}

/** Set which agents of `ws` and below operate a learner, or (when all its operators live there) enable it or change its
 *  entry (its owners and admins). Send only what changes. */
export async function configureLearner(ws: string, slug: string, body: LearnerConfig): Promise<BrainLearner> {
  const res = await apiV2.PATCH('/api/brain/learners/{slug}/', { params: { path: { slug } }, body, headers: pin(ws) })
  return unwrap(res, 'Could not change the learner') as BrainLearner
}

export type BrainTarget = components['schemas']['BrainTargetOut']
export type BrainTargetIn = components['schemas']['BrainTargetIn']

/** Aim a learner at `ws` (or a workspace below it, or a project there), on a schedule of its own. */
export async function addTarget(ws: string, body: BrainTargetIn): Promise<BrainTarget> {
  const res = await apiV2.POST('/api/brain/targets', { body, headers: pin(ws) })
  return unwrap(res, 'Could not add the target') as BrainTarget
}

/** Hand a target to another of its learner's operators living in the target's workspace or above. */
export async function setTargetOperator(ws: string, id: number, operator: string): Promise<BrainTarget> {
  const res = await apiV2.PUT('/api/brain/targets/{target_id}/operator', {
    params: { path: { target_id: id } }, body: { operator }, headers: pin(ws),
  })
  return unwrap(res, 'Could not change who runs the target') as BrainTarget
}

/** Who reads what is learned about a project, and the sessions tied to it: only its people, or everyone who reads it. */
export async function setProjectLearningAudience(ws: string, workspace: string, project: string, peopleOnly: boolean): Promise<void> {
  const res = await apiV2.PUT('/api/brain/workspaces/{slug}/projects/{handle}/learning/audience', {
    params: { path: { slug: workspace, handle: project } }, body: { people_only: peopleOnly }, headers: pin(ws),
  })
  unwrap(res, 'Could not change who reads this project’s learning')
}

/** Take a learner's target away; its schedule goes with it. */
export async function removeTarget(ws: string, id: number): Promise<void> {
  const res = await apiV2.DELETE('/api/brain/targets/{target_id}', { params: { path: { target_id: id } }, headers: pin(ws) })
  unwrap(res, 'Could not remove the target')
}

/** Run one target now: its schedule's own Run now. The server says why when it cannot start. */
export async function runTargetNow(ws: string, id: number): Promise<BrainRun> {
  const res = await apiV2.POST('/api/brain/targets/{target_id}/runs', {
    params: { path: { target_id: id } },
    headers: pin(ws),
  })
  return unwrap(res, 'Could not start the run') as BrainRun
}

export type LearningGroup = components['schemas']['LearningGroupOut']
export type LearningGroupIn = components['schemas']['LearningGroupIn']

/** The learning groups of `ws` you read: projects learned from together. */
export async function listLearningGroups(ws: string): Promise<LearningGroup[]> {
  const res = await apiV2.GET('/api/brain/workspaces/{slug}/groups/', { params: { path: { slug: ws } } })
  return unwrap(res, 'Failed to load learning groups') as LearningGroup[]
}

/** Group projects of `ws` to learn from them together (whoever may aim a learner at each). */
export async function createLearningGroup(ws: string, body: LearningGroupIn): Promise<LearningGroup> {
  const res = await apiV2.POST('/api/brain/workspaces/{slug}/groups/', { params: { path: { slug: ws } }, body })
  return unwrap(res, 'Could not make the group') as LearningGroup
}

/** Delete a learning group, its targets and what it found. Its projects are untouched. */
export async function deleteLearningGroup(ws: string, handle: string): Promise<void> {
  const res = await apiV2.DELETE('/api/brain/workspaces/{slug}/groups/{handle}/', { params: { path: { slug: ws, handle } } })
  if (res.error) unwrap(res, 'Could not delete the group')
}

export type BrainFlag = components['schemas']['BrainFlagOut']

/** Acknowledge something a learning run made that a removal could not undo (its owner or the workspace's managers). */
export async function acknowledgeFlag(ws: string, id: number): Promise<void> {
  const res = await apiV2.POST('/api/brain/flags/{flag_id}/acknowledge', {
    params: { path: { flag_id: id } },
    headers: pin(ws),
  })
  unwrap(res, 'Could not acknowledge it')
}

export type BrainOutputStatus = 'open' | 'accepted' | 'dismissed' | 'done'

/** Say where a finding stands, and `why` in your own words, which its learner's next runs are told (its audience's actors only: a system finding's workspace owners and admins). */
export async function setOutputStatus(ws: string, id: number, status: BrainOutputStatus, why = ''): Promise<BrainOutput> {
  const res = await apiV2.POST('/api/brain/outputs/{output_id}/status', {
    params: { path: { output_id: id } },
    body: why ? { status, why } : { status },
    headers: pin(ws),
  })
  return unwrap(res, 'Could not change its status') as BrainOutput
}

/** Say what has to change to fix it (`area:<product>/<key>`, `project:<id>`, …), which decides whose list it is on; '' leaves
 *  it with whoever it is about. No later run changes what a person said. */
export async function setOutputHome(ws: string, id: number, fixIn: string): Promise<BrainOutput> {
  const res = await apiV2.POST('/api/brain/outputs/{output_id}/home', {
    params: { path: { output_id: id } }, body: { fix_in: fixIn, why: '' }, headers: pin(ws),
  })
  return unwrap(res, 'Could not change where it belongs') as BrainOutput
}

/** Fold `duplicate` into `id` as the same problem; the one kept takes its sightings and evidence. */
export async function mergeOutputs(ws: string, id: number, duplicate: number): Promise<BrainOutput> {
  const res = await apiV2.POST('/api/brain/outputs/{output_id}/merge', {
    params: { path: { output_id: id } }, body: { duplicate }, headers: pin(ws),
  })
  return unwrap(res, 'Could not merge them') as BrainOutput
}

/** Say two findings are different problems: one merged into the other is taken out, and they are never one again. */
export async function keepOutputsApart(ws: string, id: number, other: number): Promise<BrainOutput> {
  const res = await apiV2.POST('/api/brain/outputs/{output_id}/apart', {
    params: { path: { output_id: id } }, body: { other }, headers: pin(ws),
  })
  return unwrap(res, 'Could not record that') as BrainOutput
}

export type BrainFixPlan = components['schemas']['BrainOutputFixPlanOut']
export type BrainFixStarted = components['schemas']['BrainOutputFixOut']

/** What asking an agent about a finding would do: who may be asked, and for this one (`agent`, else the learner's
 * operator) the buttons' words, what happens and the brief, for a fix and for a check. */
export async function getFixPlan(ws: string, id: number, agent = ''): Promise<BrainFixPlan> {
  const res = await apiV2.GET('/api/brain/outputs/{output_id}/fix', {
    params: { path: { output_id: id }, query: agent ? { agent } : {} }, headers: pin(ws),
  })
  return unwrap(res, 'Could not load what asking does') as BrainFixPlan
}

/** Ask an agent to fix a finding (it becomes Being fixed), check whether it is already fixed or talk it over (it stays as it is):
 * your conversation with that agent about it. `answers` is the question you say yes to, as you read it; `note` is
 * anything else you tell the agent. */
export async function askFix(ws: string, id: number, body: {
  agent?: string; purpose?: 'fix' | 'check' | 'talk'; answers?: string; note?: string
} = {}): Promise<BrainFixStarted> {
  const res = await apiV2.POST('/api/brain/outputs/{output_id}/fix', {
    params: { path: { output_id: id } },
    body: { agent: '', purpose: 'fix', answers: '', note: '', ...body },
    headers: pin(ws),
  })
  return unwrap(res, 'Could not ask the agent') as BrainFixStarted
}

export type BrainTargetBudgetIn = components['schemas']['BrainTargetBudgetIn']

/** Change a target's budget (its workspace's owners and admins). */
export async function setTargetBudget(ws: string, id: number, body: BrainTargetBudgetIn): Promise<BrainTarget> {
  const res = await apiV2.PATCH('/api/brain/targets/{target_id}/budget', {
    params: { path: { target_id: id } },
    body,
    headers: pin(ws),
  })
  return unwrap(res, 'Could not change the budget') as BrainTarget
}

export type BrainWhy = components['schemas']['BrainWhyOut']

/** Why `learner` may or may not read a session you are in or read yourself. */
export async function whyNotRead(ws: string, sessionId: string, learner: string): Promise<BrainWhy> {
  const res = await apiV2.GET('/api/brain/why/{session_id}', {
    params: { path: { session_id: sessionId }, query: { learner } },
    headers: pin(ws),
  })
  return unwrap(res, 'Could not look that up') as BrainWhy
}

export type BrainLevels = components['schemas']['BrainLevelsOut']
export type BrainLevel = components['schemas']['BrainLevel']
export type BrainLevelRow = components['schemas']['BrainLevelRow']

/** How Brain is doing at each level at `ws` and below (its owners and admins only), over the last `days` days. */
export async function getBrainLevels(ws: string, days = 28): Promise<BrainLevels> {
  const res = await apiV2.GET('/api/brain/levels', { params: { query: { days } }, headers: pin(ws) })
  return unwrap(res, 'Failed to load Brain by level') as BrainLevels
}
