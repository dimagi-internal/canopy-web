// Recipes (`/api/recipes/`): a one-shot prompt, its versions and its scored runs
// (docs/architecture/recipes.md). A thin typed wrapper over the generated client; on a
// tenant page client.v2 pins the call to `/api/w/<ws>/recipes/…`. The shared-run read is
// anonymous and passes `ws` instead (a scoped public viewer is never rewritten).
import { apiV2 } from './client.v2'
import type { components } from './generated'
import { ensureOk, unwrap } from './problem'

type Schemas = components['schemas']

export type Recipe = Schemas['RecipeOut']
export type RecipeDetail = Schemas['RecipeDetailOut']
export type RecipeVersion = Schemas['RecipeVersionOut']
export type RecipeRunSummary = Schemas['RecipeRunSummaryOut']
export type RecipeRun = Schemas['RecipeRunOut']
export type RecipeRunShared = Schemas['RecipeRunSharedOut']
export type RecipeRunShare = Schemas['RecipeRunShareOut']
export type RecipeRunCopy = Schemas['RecipeRunCopyIn']
export type SkillUse = Schemas['SkillUse']
export type RunStep = Schemas['Step']
export type RunArtifact = Schemas['Artifact']
export type RunVerdict = Schemas['Verdict']

export async function listRecipes(): Promise<Recipe[]> {
  const res = await apiV2.GET('/api/recipes/', {})
  return unwrap(res, 'listRecipes') as unknown as Recipe[]
}

export async function getRecipe(slug: string): Promise<RecipeDetail> {
  const res = await apiV2.GET('/api/recipes/{slug}/', { params: { path: { slug } } })
  return unwrap(res, 'getRecipe') as unknown as RecipeDetail
}

export async function listRecipeRuns(slug: string): Promise<RecipeRunSummary[]> {
  const res = await apiV2.GET('/api/recipes/{slug}/runs/', { params: { path: { slug }, query: { limit: 200 } } })
  return unwrap(res, 'listRecipeRuns') as unknown as RecipeRunSummary[]
}

export async function getRecipeRun(extId: string): Promise<RecipeRun> {
  const res = await apiV2.GET('/api/recipes/runs/{ext_id}/', { params: { path: { ext_id: extId } } })
  return unwrap(res, 'getRecipeRun') as unknown as RecipeRun
}

/** A new attempt from `extId`: fresh, or building on earlier runs. Fields left out keep
 *  the copied run's (send `request_as_sent` only when it was edited: it records you as
 *  the one who sent it). */
export async function copyRecipeRun(extId: string, body: Partial<RecipeRunCopy>): Promise<RecipeRun> {
  const res = await apiV2.POST('/api/recipes/runs/{ext_id}/copy', {
    params: { path: { ext_id: extId } },
    body: body as RecipeRunCopy,
  })
  return unwrap(res, 'copyRecipeRun') as unknown as RecipeRun
}

export async function shareRecipeRun(extId: string, action: 'rotate' | 'revoke'): Promise<RecipeRunShare> {
  const res = await apiV2.POST('/api/recipes/runs/{ext_id}/share', {
    params: { path: { ext_id: extId } },
    body: { action },
  })
  return unwrap(res, 'shareRecipeRun') as unknown as RecipeRunShare
}

export async function deleteRecipeRun(extId: string): Promise<void> {
  const res = await apiV2.DELETE('/api/recipes/runs/{ext_id}/', { params: { path: { ext_id: extId } } })
  ensureOk(res, 'deleteRecipeRun')
}

/** One shared run, for whoever holds its link (no session, no prompt). */
export async function getSharedRecipeRun(token: string, workspace: string): Promise<RecipeRunShared> {
  const res = await apiV2.GET('/api/recipes/shared/{token}/', { params: { path: { token }, query: { ws: workspace } } })
  return unwrap(res, 'getSharedRecipeRun') as unknown as RecipeRunShared
}
