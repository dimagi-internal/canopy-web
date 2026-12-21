import { apiV2 } from './client.v2'
import type { components } from './generated'
import { ensureOk } from './problem'

export type PulseProductsOut = components['schemas']['PulseProductsOut']
export type PulseProductOut = components['schemas']['PulseProductOut']
export type PulseProductAreaOut = components['schemas']['PulseProductAreaOut']

/** The products this workspace's tree owns, their areas and each area's weeks (counts only). */
export async function getPulseProducts(slug: string, weeks: number): Promise<PulseProductsOut> {
  const res = await apiV2.GET('/api/workspaces/{slug}/pulse/products', { params: { path: { slug }, query: { weeks } } })
  ensureOk(res, 'Failed to load the products')
  return res.data as unknown as PulseProductsOut
}

/** Confirm or reject what is proposed for an area (an owner or admin of the product's workspace). */
export async function decideArea(product: string, key: string, decision: 'confirm' | 'reject'): Promise<void> {
  const res = await apiV2.POST('/api/products/{slug}/areas/{key}/decide', {
    params: { path: { slug: product, key } }, body: { decision },
  })
  ensureOk(res, 'Failed to decide the proposal')
}

export interface PageView { route: string; workspace: string; n: number }

/** The browser's batch of page views: route patterns only, never a URL. */
export async function recordPageViews(views: PageView[]): Promise<void> {
  if (views.length === 0) return
  await apiV2.POST('/api/me/page-views', { body: { views } })
}
