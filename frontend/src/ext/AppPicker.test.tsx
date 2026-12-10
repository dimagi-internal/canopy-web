// @vitest-environment jsdom
/**
 * The side panel's list of apps: every row is something to click, an app's home page opens in the
 * panel, an app with only tab pages opens on canopy in a new tab, and canopy itself is always there.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { BrowserHomeApp } from '@/api/workspaceApps'
import { AppPicker } from './AppPicker'

const SALES: BrowserHomeApp = {
  workspace: 'dimagi', workspace_name: 'Dimagi', app_key: 'sales', app_name: 'Sales',
  pages: [{ slug: 'today', title: 'Today' }, { slug: 'settings', title: 'Settings' }], tab_hosts: ['mail.google.com'], providers: [],
}
const CRM: BrowserHomeApp = {
  workspace: 'dimagi', workspace_name: 'Dimagi', app_key: 'crm', app_name: 'CRM', pages: [], tab_hosts: ['mail.google.com'], providers: [],
}

function draw(props: Partial<React.ComponentProps<typeof AppPicker>> = {}) {
  const onOpen = vi.fn()
  const onOpenCanopy = vi.fn()
  render(<AppPicker apps={[SALES, CRM]} noMatch onOpen={onOpen} onOpenCanopy={onOpenCanopy} {...props} />)
  return { onOpen, onOpenCanopy }
}

afterEach(cleanup)

describe('AppPicker', () => {
  it('opens an app at its first home page, and its other home pages from their own buttons', () => {
    const { onOpen } = draw()
    fireEvent.click(screen.getByRole('button', { name: 'Open Sales: Today' }))
    expect(onOpen).toHaveBeenLastCalledWith(SALES, 'today')
    fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
    expect(onOpen).toHaveBeenLastCalledWith(SALES, 'settings')
  })

  it('opens an app with only tab pages on canopy in a new tab, saying where its pages open', () => {
    const { onOpen, onOpenCanopy } = draw()
    const row = screen.getByRole('link', { name: 'Open CRM on Canopy' })
    expect(row.textContent).toContain('Opens beside mail.google.com')
    expect(row.getAttribute('target')).toBe('_blank')
    fireEvent.click(row)
    expect(onOpen).not.toHaveBeenCalled()
    expect(onOpenCanopy).toHaveBeenCalledWith(`${window.location.origin}/w/dimagi/apps/crm`)
  })

  it('says nothing opens on the tab when nothing matched, naming the site', () => {
    draw({ tabHost: 'example.com' })
    expect(screen.getByTestId('no-match').textContent).toContain('Nothing opens on example.com by itself')
  })

  it('shows no such line when the person asked for the list, and offers the way back', () => {
    const onBack = vi.fn()
    draw({ noMatch: false, back: { label: 'Sales', onBack } })
    expect(screen.queryByTestId('no-match')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Back to Sales' }))
    expect(onBack).toHaveBeenCalled()
  })

  it('with no apps, is still not a dead end: canopy\'s apps and settings open in a new tab', () => {
    const { onOpenCanopy } = draw({ apps: [] })
    expect(screen.getByTestId('no-apps')).toBeTruthy()
    fireEvent.click(screen.getByRole('link', { name: 'All apps on Canopy' }))
    expect(onOpenCanopy).toHaveBeenLastCalledWith(`${window.location.origin}/apps`)
    fireEvent.click(screen.getByRole('link', { name: 'Settings' }))
    expect(onOpenCanopy).toHaveBeenLastCalledWith(`${window.location.origin}/settings`)
  })

  it('names the workspace only when the apps come from more than one', () => {
    draw()
    expect(screen.queryByText(/Dimagi ·/)).toBeNull()
    cleanup()
    draw({ apps: [SALES, { ...CRM, workspace: 'other', workspace_name: 'Other' }] })
    expect(screen.getByText('Dimagi · Today')).toBeTruthy()
  })
})
