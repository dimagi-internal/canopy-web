import { apiV2 } from './client.v2'
import type { components } from './generated'
import { ensureOk, unwrap } from './problem'

export type PulseProductsOut = components['schemas']['PulseProductsOut']
export type PulseProductOut = components['schemas']['PulseProductOut']
export type PulseProductAreaOut = components['schemas']['PulseProductAreaOut']

/** The products this workspace's tree owns, their areas and each area's weeks (counts only). */
export async function getPulseProducts(slug: string, weeks: number): Promise<PulseProductsOut> {
  const res = await apiV2.GET('/api/workspaces/{slug}/pulse/products', { params: { path: { slug }, query: { weeks } } })
  return unwrap(res, 'Failed to load the products') as PulseProductsOut
}

export type AreaChangeOut = components['schemas']['AreaChangeOut']

/** Change an area (an owner or admin of the product's workspace); only what is given changes, and it stays so. */
export async function editArea(product: string, key: string, body: {
  name?: string; description?: string; kind?: PulseProductAreaOut['kind']
}): Promise<void> {
  const res = await apiV2.PATCH('/api/products/{slug}/areas/{key}', { params: { path: { slug: product, key } }, body })
  ensureOk(res, 'Failed to change the area')
}

export async function retireArea(product: string, key: string): Promise<void> {
  const res = await apiV2.POST('/api/products/{slug}/areas/{key}/retire', { params: { path: { slug: product, key } } })
  ensureOk(res, 'Failed to retire the area')
}

/** Every change to a product's areas, newest first. */
export async function listAreaChanges(product: string): Promise<AreaChangeOut[]> {
  const res = await apiV2.GET('/api/products/{slug}/changes', { params: { path: { slug: product }, query: { limit: 50 } } })
  return unwrap(res, 'Failed to load what changed') as AreaChangeOut[]
}

export type ProductConnectionOut = components['schemas']['ProductConnectionOut']
export type ProductKeyOut = components['schemas']['ProductKeyOut']
export type ProductKeyMintedOut = components['schemas']['ProductKeyMintedOut']

/** Add a product to a workspace you manage. */
export async function createProduct(body: { workspace: string; slug: string; name: string; description: string }): Promise<void> {
  const res = await apiV2.POST('/api/products', { body: { ...body, repos: [], site: '' } })
  ensureOk(res, 'Failed to add the product')
}

/** How a product reports to canopy: its host site, its keys, its last report (its managers only). */
export async function getProductConnection(product: string): Promise<ProductConnectionOut> {
  const res = await apiV2.GET('/api/products/{slug}/connection', { params: { path: { slug: product } } })
  return unwrap(res, 'Failed to load how the product reports') as ProductConnectionOut
}

/** Link the host site whose signed requests speak for the product; '' unlinks it. */
export async function linkProductSite(product: string, site: string): Promise<void> {
  const res = await apiV2.PATCH('/api/products/{slug}', { params: { path: { slug: product } }, body: { site } })
  ensureOk(res, 'Failed to change the host site')
}

export async function listProductKeys(product: string): Promise<ProductKeyOut[]> {
  const res = await apiV2.GET('/api/products/{slug}/keys', { params: { path: { slug: product } } })
  return unwrap(res, 'Failed to load the keys') as ProductKeyOut[]
}

/** A new product key. Its value is in this answer and never again. */
export async function mintProductKey(product: string, label: string): Promise<ProductKeyMintedOut> {
  const res = await apiV2.POST('/api/products/{slug}/keys', { params: { path: { slug: product } }, body: { label } })
  return unwrap(res, 'Failed to make a key') as ProductKeyMintedOut
}

export async function revokeProductKey(product: string, id: number): Promise<void> {
  const res = await apiV2.POST('/api/products/{slug}/keys/{key_id}/revoke', {
    params: { path: { slug: product, key_id: id } },
  })
  ensureOk(res, 'Failed to revoke the key')
}

export interface PageView { route: string; workspace: string; n: number }

/** The browser's batch of page views: route patterns only, never a URL. */
export async function recordPageViews(views: PageView[]): Promise<void> {
  if (views.length === 0) return
  await apiV2.POST('/api/me/page-views', { body: { views } })
}

export type ProductProblemsOut = components['schemas']['ProductProblemsOut']
export type ProductProblemOut = components['schemas']['ProductProblemOut']
export type ProblemStatus = ProductProblemOut['status']

/** The kinds of error a product reports, one row each, and whether canopy hears from it at all. */
export async function getProductProblems(product: string, status: ProblemStatus): Promise<ProductProblemsOut> {
  const res = await apiV2.GET('/api/products/{slug}/problems', {
    params: { path: { slug: product }, query: { status } },
  })
  return unwrap(res, 'Failed to load the problems') as ProductProblemsOut
}

/** Mark a problem fixed (there and then, or once the product runs a new release), ignored, or open again. */
export async function decideProblem(product: string, id: number, status: ProblemStatus, nextRelease = false): Promise<void> {
  const res = await apiV2.POST('/api/products/{slug}/problems/{problem_id}/decide', {
    params: { path: { slug: product, problem_id: id } }, body: { status, next_release: nextRelease, note: '' },
  })
  ensureOk(res, 'Failed to change the problem')
}

/** The project a product is looked after from (its handle), where findings to fix in the product are listed; '' is none. */
export async function setProductProject(product: string, project: string): Promise<void> {
  const res = await apiV2.PATCH('/api/products/{slug}', { params: { path: { slug: product } }, body: { project } })
  ensureOk(res, 'Failed to change the project')
}

/** The agent canopy gives the product's problems to; '' is canopy's default. */
export async function setProductAgent(product: string, responder: string): Promise<void> {
  const res = await apiV2.PATCH('/api/products/{slug}', { params: { path: { slug: product } }, body: { responder } })
  ensureOk(res, 'Failed to change the responsible agent')
}
