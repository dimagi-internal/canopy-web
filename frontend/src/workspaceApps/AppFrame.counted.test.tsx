// @vitest-environment jsdom
// Which pages count for the app's totals: only what people really use. The sandboxed frame is stood in for.
import { cleanup, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import type * as Report from './pageReport'

const openingOf = vi.hoisted(() => vi.fn<typeof Report.openingOf>(() => () => undefined))
vi.mock(import('./pageReport'), async (orig) => ({ ...(await orig()), openingOf }))
vi.mock('@/dynamicViews/DynamicViewFrame', () => ({ DynamicViewFrame: () => null }))

import { partial } from '@/testing/partial'
import { AppFrame, type Surface } from './AppFrame'

afterEach(() => { cleanup(); vi.clearAllMocks() })

it.each<[string, Surface, { draft?: number; practice?: { id: number } }, number]>([
  ['a live page', 'member', {}, 1],
  ['a public page', 'public', {}, 1],
  ['a draft’s test copy', 'member', { draft: 4 }, 0],
  ['a practice', 'member', { practice: { id: 5 } }, 0],
  ['a preview as a visitor', 'preview', {}, 0],
  ['a private link’s page', 'link', {}, 0],
])('%s', (_name, surface, { draft, practice }, times) => {
  const props = partial<Parameters<typeof AppFrame>[0]>({
    workspace: { slug: 'team', name: 'Team' }, app: { key: 'ledger', name: 'Ledger', practice }, version: 3,
    page: partial({ slug: 'home', title: 'Home', kind: 'jsx', code: '', sources: [], fills: {} }),
    roles: ['member'], params: {}, surface, draft, dataModel: {}, settings: {}, connections: [], viewer: { email: 'me@example.org', name: 'Me' }, onGo: () => undefined,
  })
  render(<MemoryRouter><AppFrame {...props} /></MemoryRouter>)
  expect(openingOf).toHaveBeenCalledTimes(times)
})
