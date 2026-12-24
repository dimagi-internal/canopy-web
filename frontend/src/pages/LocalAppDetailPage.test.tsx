// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, describe, expect, it, vi } from 'vitest'

const getApp = vi.fn<typeof LocalAppsApi.getLocalApp>()
const listMine = vi.fn<typeof LocalAppsApi.listMyLocalApps>()
const install = vi.fn<typeof LocalAppsApi.installLocalApp>()
const configure = vi.fn<typeof LocalAppsApi.configureLocalApp>()
const accept = vi.fn<typeof LocalAppsApi.acceptLocalAppChanges>()
const remove = vi.fn<typeof LocalAppsApi.removeLocalApp>()
vi.mock(import('@/api/localApps'), async (orig) => ({
  settingsSpecOf: (await orig()).settingsSpecOf,
  getLocalApp: (...a) => getApp(...a),
  listMyLocalApps: (...a) => listMine(...a),
  installLocalApp: (...a) => install(...a),
  configureLocalApp: (...a) => configure(...a),
  acceptLocalAppChanges: (...a) => accept(...a),
  removeLocalApp: (...a) => remove(...a),
  stopLocalAppRun: vi.fn<typeof LocalAppsApi.stopLocalAppRun>(),
}))

import { ApiError } from '@/api/problem'
import LocalAppDetailPage from './LocalAppDetailPage'
import type * as LocalAppsApi from '@/api/localApps'
import type { LocalAppDetail } from '@/api/localApps'
import { partial } from '@/testing/partial'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.clearAllMocks()
})

const SETTINGS = {
  agent: { type: 'agent', label: 'Which agent gives feedback', help: 'It gets the transcript.', required: true },
  brief: { type: 'longtext', label: 'What kind of feedback', help: '', required: false },
  title: { type: 'text', label: 'Session title', help: '', required: false, default: 'Meeting' },
  quiet: { type: 'bool', label: 'Stay quiet', help: '', required: false },
}
const APP = partial<LocalAppDetail>({
  key: 'meeting-assistant', name: 'Meeting assistant', description: 'Live feedback from an agent.', version: '0.2.0', publisher: 'canopy',
  notice: "What's said in this meeting leaves your Mac.", disclosure: { reads: ['the transcript'], sends: ['transcript text to a session'] },
  settings: SETTINGS, reviewed: true, digest: 'digest-1',
  agents: [{ slug: 'hal', name: 'Hal' }, { slug: 'ada', name: 'Ada' }],
  computers: [{ id: 'r1', name: 'Jon laptop' }],
  versions: [{ version: '0.2.0', released_at: '2026-11-03T10:00:00Z', changelog: 'Better batches.', revoked: false }],
})
const INSTALL = {
  id: 3, key: 'meeting-assistant', name: 'Meeting assistant', workspace: 'dimagi', computer: { id: 'r1', name: 'Jon laptop' },
  settings: { agent: 'hal', brief: 'be brief' }, settings_spec: SETTINGS, agents: APP.agents, version: '0.2.0',
  needs_acceptance: false, changes: [], digest: 'digest-1', refusal: null, last_run: null,
}

function open() {
  return renderWithRouter(
    <LocalAppDetailPage />,
    { at: '/w/dimagi/apps/personal/meeting-assistant', path: '/w/:workspace/apps/personal/:key' },
  )
}

describe('LocalAppDetailPage', () => {
  it('says what it does on your computer, and that the page cannot start it', async () => {
    getApp.mockResolvedValue(APP)
    listMine.mockResolvedValue([])
    open()
    const block = await screen.findByTestId('local-app-disclosure')
    expect(block.textContent).toContain("What's said in this meeting leaves your Mac.")
    expect(block.textContent).toContain('the transcript')
    expect(block.textContent).toContain('transcript text to a session')
    expect(block.textContent).toContain('Canopy reviewed this code')
    expect(block.textContent).toContain('can read what you can read')
    expect(block.textContent).toContain('Runs on your computer.')
    expect(screen.getByText(/start it from the menu bar/)).toBeTruthy()
    expect(screen.getByText('Better batches.')).toBeTruthy()
  })

  it('shows what it works with and its steps, naming no agent before one is picked', async () => {
    getApp.mockResolvedValue({
      ...APP,
      presentation: { uses: 'Superwhisper', steps: ['Start your meeting in Superwhisper.', '{agent} comments in a chat.'], states: {} },
    })
    listMine.mockResolvedValue([])
    open()
    const how = await screen.findByTestId('local-app-how')
    expect(how.textContent).toContain('Works with Superwhisper')
    expect(how.textContent).toContain('Start your meeting in Superwhisper.')
    expect(how.textContent).toContain('Your agent comments in a chat.')
    expect(how.textContent).not.toContain('{agent}')
  })

  it('has no steps section for an app that gives none', async () => {
    getApp.mockResolvedValue(APP)
    listMine.mockResolvedValue([])
    open()
    await screen.findByTestId('local-app-disclosure')
    expect(screen.queryByTestId('local-app-how')).toBeNull()
  })

  it('is drawn by the same layout as a store app, with its way back to the Personal tab', async () => {
    getApp.mockResolvedValue(APP)
    listMine.mockResolvedValue([])
    open()
    const page = await screen.findByTestId('app-detail')
    expect(page.textContent).toContain('What it does')
    expect(screen.getByRole('link', { name: 'Apps' }).getAttribute('href')).toBe('/w/dimagi/apps?tab=personal')
    expect(screen.getByRole('link', { name: 'Install' }).getAttribute('href')).toBe('#install')
  })

  it('sends the digest it showed and the settings by type, and shows the install once it lands', async () => {
    getApp.mockResolvedValue(APP)
    listMine.mockResolvedValueOnce([]).mockResolvedValue([INSTALL])
    install.mockResolvedValue(INSTALL)
    open()
    fireEvent.change(await screen.findByLabelText(/Which agent gives feedback/), { target: { value: 'ada' } })
    fireEvent.change(screen.getByLabelText(/What kind of feedback/), { target: { value: 'be kind' } })
    fireEvent.click(screen.getByLabelText('Stay quiet'))
    expect((screen.getByLabelText(/Session title/) as HTMLInputElement).value).toBe('Meeting')
    fireEvent.click(screen.getByRole('button', { name: 'Install' }))
    await waitFor(() => expect(install).toHaveBeenCalled())
    expect(install).toHaveBeenCalledWith('meeting-assistant', {
      runner_id: 'r1',
      accept_digest: 'digest-1',
      settings: { agent: 'ada', brief: 'be kind', title: 'Meeting', quiet: true },
    })
    expect(await screen.findByTestId('local-app-installed')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Configure' })).toBeTruthy()
    // That was the only computer, so there is nowhere left to install it.
    expect(screen.queryByRole('form', { name: 'Install' })).toBeNull()
  })

  it('leaves out a blank optional agent, which the server would read as an agent named ""', async () => {
    getApp.mockResolvedValue({
      ...APP,
      settings: { agent: { type: 'agent', label: 'Agent', help: '', required: false }, brief: SETTINGS.brief },
    })
    listMine.mockResolvedValue([])
    install.mockResolvedValue(INSTALL)
    open()
    await screen.findByLabelText(/^Agent/)
    fireEvent.click(screen.getByRole('button', { name: 'Install' }))
    await waitFor(() => expect(install).toHaveBeenCalled())
    expect(install.mock.calls[0][1].settings).toEqual({})
  })

  it('says how to get the runner when you have no computer, and offers no form', async () => {
    getApp.mockResolvedValue({ ...APP, computers: [] })
    listMine.mockResolvedValue([])
    open()
    const empty = await screen.findByTestId('local-app-no-computer')
    expect(empty.textContent).toContain('no computer')
    expect(screen.getByRole('link', { name: 'How to get the runner' }).getAttribute('href')).toBe('/get-started#runner')
    expect(screen.queryByRole('button', { name: 'Install' })).toBeNull()
  })

  it('shows a refusal in the words of the API and redraws what changed while they read', async () => {
    getApp.mockResolvedValueOnce(APP).mockResolvedValue({ ...APP, digest: 'digest-2', notice: 'Now it also reads your calendar.' })
    listMine.mockResolvedValue([])
    install.mockRejectedValueOnce(new ApiError(409, 'this app changed while you were reading. Read it again.'))
    install.mockResolvedValue(INSTALL)
    open()
    fireEvent.change(await screen.findByLabelText(/Which agent gives feedback/), { target: { value: 'ada' } })
    fireEvent.click(screen.getByRole('button', { name: 'Install' }))
    expect((await screen.findByRole('alert')).textContent).toBe('this app changed while you were reading. Read it again.')
    // The disclosure is already on the page; what changed arrives with the reread after the refusal.
    await waitFor(() =>
      expect(screen.getByTestId('local-app-disclosure').textContent).toContain('Now it also reads your calendar.'))
    expect((screen.getByLabelText(/Which agent gives feedback/) as HTMLSelectElement).value).toBe('ada')
    fireEvent.click(screen.getByRole('button', { name: 'Install' }))
    await waitFor(() => expect(install).toHaveBeenCalledTimes(2))
    expect(install.mock.calls[1][1].accept_digest).toBe('digest-2')
  })

  it('offers another computer once one has it, and never the one that has it', async () => {
    getApp.mockResolvedValue({ ...APP, computers: [...APP.computers, { id: 'r2', name: 'Spare laptop' }] })
    listMine.mockResolvedValue([INSTALL])
    open()
    const picker = (await screen.findByLabelText('Computer')) as HTMLSelectElement
    expect(Array.from(picker.options).map((o) => o.text)).toEqual(['Spare laptop'])
    expect(screen.getByText('Install on another computer')).toBeTruthy()
  })

  it('shows a copy whichever workspace its sessions land in, and offers no second install on that computer', async () => {
    getApp.mockResolvedValue(APP)
    listMine.mockResolvedValue([{ ...INSTALL, workspace: 'elsewhere' }])
    open()
    expect(await screen.findByTestId('local-app-installed')).toBeTruthy()
    expect(screen.queryByLabelText('Computer')).toBeNull()
  })

  it('says it is unreleased, and that nobody reviewed it when nobody did', async () => {
    getApp.mockResolvedValue({ ...APP, reviewed: false })
    listMine.mockResolvedValue([])
    const { container } = open()
    const block = await screen.findByTestId('local-app-disclosure')
    expect(block.textContent).toContain('Nobody at Canopy has reviewed this code.')
    expect(block.textContent).not.toContain('Canopy reviewed this code')
    expect(screen.getByText('Unreleased')).toBeTruthy()
    expect(container.textContent?.toLowerCase()).not.toContain('experimental')
  })

  it('with agents in two workspaces, groups them by workspace and names where the choice lands', async () => {
    getApp.mockResolvedValue({
      ...APP,
      agents: [{ slug: 'hal', name: 'Hal', workspace: 'dimagi' }, { slug: 'ace', name: 'ACE', workspace: 'connect' }],
    })
    listMine.mockResolvedValue([])
    install.mockResolvedValue(INSTALL)
    open()
    const picker = (await screen.findByLabelText(/Which agent gives feedback/)) as HTMLSelectElement
    const groups = Array.from(picker.querySelectorAll('optgroup'))
    expect(groups.map((g) => [g.label, g.textContent])).toEqual([['dimagi', 'Hal'], ['connect', 'ACE']])
    expect(screen.getByTestId('local-app-agent-workspace').textContent).toBe("Its sessions land in the agent's workspace.")
    fireEvent.change(picker, { target: { value: 'ace' } })
    expect(screen.getByTestId('local-app-agent-workspace').textContent).toBe('Its sessions land in connect.')
    fireEvent.click(screen.getByRole('button', { name: 'Install' }))
    await waitFor(() => expect(install).toHaveBeenCalled())
    expect(install.mock.calls[0][1].settings.agent).toBe('ace')
  })

  it('with agents in one workspace, keeps the picker plain', async () => {
    getApp.mockResolvedValue({
      ...APP,
      agents: [{ slug: 'hal', name: 'Hal', workspace: 'dimagi' }, { slug: 'ada', name: 'Ada', workspace: 'dimagi' }],
    })
    listMine.mockResolvedValue([])
    open()
    const picker = await screen.findByLabelText(/Which agent gives feedback/)
    expect(picker.querySelectorAll('optgroup').length).toBe(0)
    expect(screen.queryByTestId('local-app-agent-workspace')).toBeNull()
  })

  it('accepting a new version sends the digest it was shown, after showing what changed', async () => {
    getApp.mockResolvedValue(APP)
    listMine.mockResolvedValueOnce([{
      ...INSTALL, version: '0.1.0', needs_acceptance: true, digest: 'digest-new', changes: ['It now also sends your calendar'],
    }]).mockResolvedValue([INSTALL])
    accept.mockResolvedValue(INSTALL)
    open()
    const block = await screen.findByTestId('local-app-acceptance')
    expect(block.textContent).toContain('It now also sends your calendar')
    expect(block.textContent).toContain('stays on 0.1.0')
    fireEvent.click(screen.getByRole('button', { name: 'Accept' }))
    await waitFor(() => expect(accept).toHaveBeenCalledWith(3, 'digest-new'))
    await waitFor(() => expect(screen.queryByTestId('local-app-acceptance')).toBeNull())
  })

  it('configuring sends only what changed, so an agent the person lost does not block another setting', async () => {
    getApp.mockResolvedValue(APP)
    listMine.mockResolvedValue([{ ...INSTALL, settings: { agent: 'gone-agent', brief: 'be brief' }, refusal: "you can't use the agent 'gone-agent' in this workspace" }])
    configure.mockResolvedValue(INSTALL)
    open()
    expect((await screen.findByTestId('local-app-refusal')).textContent).toContain('gone-agent')
    fireEvent.click(screen.getByRole('button', { name: 'Configure' }))
    expect((screen.getByLabelText(/Which agent gives feedback/) as HTMLSelectElement).value).toBe('gone-agent')
    fireEvent.change(screen.getByLabelText(/What kind of feedback/), { target: { value: '' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(configure).toHaveBeenCalled())
    expect(configure.mock.calls[0][1]).toEqual({ brief: '', title: 'Meeting', quiet: false })
  })

  it('removes only after a yes', async () => {
    getApp.mockResolvedValue(APP)
    listMine.mockResolvedValue([INSTALL])
    remove.mockResolvedValue(undefined)
    open()
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    fireEvent.click(await screen.findByRole('button', { name: 'Remove' }))
    expect(remove).not.toHaveBeenCalled()
    confirm.mockReturnValue(true)
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }))
    await waitFor(() => expect(remove).toHaveBeenCalledWith(3))
  })

  it('shows the API words when the app cannot be read', async () => {
    getApp.mockRejectedValue(new ApiError(404, 'no such app'))
    listMine.mockResolvedValue([])
    open()
    expect(await screen.findByText('no such app')).toBeTruthy()
  })
})
