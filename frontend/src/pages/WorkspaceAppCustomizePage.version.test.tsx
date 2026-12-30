// @vitest-environment jsdom
import { cleanup, fireEvent, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

const publishDraft = vi.fn<typeof Api.publishDraft>()
vi.mock(import('@/api/workspaceApps'), async (orig) => ({ ...(await orig()), publishDraft: (...a) => publishDraft(...a), listHelpers: async () => [] }))
vi.mock(import('@/api/workspaces'), async (orig) => ({ ...(await orig()), listMembers: async () => [] }))

import type * as Api from '@/api/workspaceApps'
import type { AppDraft, InstalledApp } from '@/api/workspaceApps'
import { partial } from '@/testing/partial'
import { renderWithRouter } from '@/testing/render'
import { DraftPanel } from './WorkspaceAppCustomizePage'

afterEach(cleanup)

const m = { settings: {}, collections: {}, actions: {}, pages: [] }
const draft = partial<AppDraft>({
  id: 7, number: 3, origin: 'release', template_version: '2.0', digest: 'abc',
  review: {
    changes: [], risks: [], quarantine: [], forked_pages: [], checks: { ok: true, ran_at: 'now', results: [] },
    template_change: { from: '1.0', to: '2.0', changelog: '', risks: ['its pages may read Salesforce as the viewer'] },
  },
})

function open(may_manage: boolean) {
  const app = partial<InstalledApp>({ key: 'sales', name: 'Sales', may_manage, manifest: {} })
  renderWithRouter(
    <DraftPanel workspace="w" app={app} draft={draft} m={m} busy={false} run={async (fn) => { await fn() }}
      testHref={(s) => s} onPoll={async () => {}} />, { at: '/', path: '/' })
}

describe('a whole new version, as a draft', () => {
  it('shows what it reaches before publishing, and publishes the draft on screen', () => {
    open(true)
    expect(screen.getByText('New version 1.0 → 2.0')).toBeTruthy()
    expect(screen.getByText('its pages may read Salesforce as the viewer')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Publish' }))
    expect(publishDraft).toHaveBeenCalledWith('w', 'sales', 'abc')
  })

  it('leaves publishing a wider version to an admin', () => {
    open(false)
    expect((screen.getByRole('button', { name: 'Publish' }) as HTMLButtonElement).disabled).toBe(true)
  })
})
