// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const authState = vi.hoisted(() => ({ value: { status: 'anonymous', user: null } as { status: string; user: unknown } }))
const listAgents = vi.hoisted(() => vi.fn())
vi.mock('@/auth/AuthProvider', () => ({ useAuth: () => authState.value }))
vi.mock('@/api/agents', () => ({ listAgents }))
const getRunnerDownloads = vi.hoisted(() => vi.fn())
vi.mock('@/api/runnerPairings', () => ({ getRunnerDownloads, RunnerPairingError: class extends Error {} }))
const active = vi.hoisted(() => ({ value: null as string | null }))
const memberships = vi.hoisted(() => ({ value: [] as { slug: string; role: string }[] }))
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useActiveWorkspace: () => active.value,
  useWorkspaceList: () => memberships.value,
}))

const { GetStartedPage } = await import('./GetStartedPage')

function renderPage(entry = '/get-started') {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <GetStartedPage />
    </MemoryRouter>,
  )
}

// The agent commands; the runner's pairing command (#runner) names a base URL, not an agent.
const commands = () =>
  screen.getAllByRole('code').map((c) => c.textContent).filter((c) => !c?.includes('install-runner.sh'))

function agent(slug: string, workspace: string, description = '', plugin: string | null = slug) {
  return {
    slug, name: slug.toUpperCase(), description, workspace,
    plugin: plugin ? { repo: `dimagi-internal/${plugin}`, name: plugin } : null,
  }
}

beforeEach(() => {
  authState.value = { status: 'anonymous', user: null }
  active.value = null
  memberships.value = []
  listAgents.mockReset()
  getRunnerDownloads.mockReset()
  getRunnerDownloads.mockResolvedValue({ sha: '', downloads: [] })
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('GetStartedPage', () => {
  it('leads with asking an agent in canopy, then Use from Claude Code', () => {
    renderPage()
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual([
      'Ask an agent in canopy',
      'Use from Claude Code',
    ])
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('Get started with canopy agents')
  })

  it('signed in with a workspace, the web steps link to its Agents', () => {
    authState.value = { status: 'authenticated', user: { email: 'a@dimagi.com' } }
    active.value = 'dimagi'
    listAgents.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 200 })
    renderPage()
    expect(screen.getByRole('link', { name: 'Agents' }).getAttribute('href')).toBe('/w/dimagi/agents')
  })

  it('shows the three Claude Code steps in order', () => {
    renderPage()
    const headings = screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent)
      .filter((t) => t?.startsWith('Step '))
    expect(headings).toEqual([
      'Step 1: Install canopy',
      'Step 2: Install an agent',
      'Step 3: Set up the agent',
    ])
    expect(screen.getByText('Before you start')).toBeTruthy()
    expect(screen.getByText('Then just ask')).toBeTruthy()
    expect(screen.getByText('The canopy-web connector is separate')).toBeTruthy()
  })

  it('signed out, shows the canopy install and the ACE example from canopy-agents', () => {
    renderPage()
    expect(commands()).toEqual(
      expect.arrayContaining([
        '/plugin marketplace add dimagi-internal/canopy',
        '/plugin install canopy@canopy',
        '/canopy:setup',
        '/plugin install ace@canopy-agents',
        '/ace:setup',
      ]),
    )
    expect(listAgents).not.toHaveBeenCalled()
    expect(screen.getByText(/read access to each agent's GitHub repo/)).toBeTruthy()
    expect(screen.getByText(/access to the agent's Canopy vault/)).toBeTruthy()
    expect(screen.queryByText(/with no logins/)).toBeNull()
  })

  it('signed in, lists the agents of every workspace, all from canopy-agents', async () => {
    authState.value = { status: 'authenticated', user: { email: 'a@dimagi.com' } }
    listAgents.mockResolvedValue({
      items: [agent('eva', 'dimagi', 'Chief of staff'), agent('ace', 'connect'), agent('echo', 'connect')],
      total: 3, offset: 0, limit: 200,
    })
    renderPage()
    const list = await screen.findByRole('list', { name: 'Agents you can install' })
    expect(within(list).getAllByRole('code').map((c) => c.textContent)).toEqual([
      '/plugin install eva@canopy-agents',
      '/plugin install ace@canopy-agents',
      '/plugin install echo@canopy-agents',
    ])
    expect(commands()).toEqual(expect.arrayContaining(['/eva:setup', '/ace:setup', '/echo:setup']))
    expect(commands().some((c) => c?.includes('canopy-dimagi') || c?.includes('canopy-connect'))).toBe(false)
  })

  it('installs by plugin name, once per plugin, and skips agents with no plugin', async () => {
    authState.value = { status: 'authenticated', user: { email: 'a@dimagi.com' } }
    listAgents.mockResolvedValue({
      items: [
        agent('ace', 'connect', 'Connect opportunities', 'connect-ace'),
        agent('ace-family', 'family', '', 'connect-ace'),
        agent('local', 'dimagi', '', null),
      ],
      total: 3, offset: 0, limit: 200,
    })
    renderPage()
    const list = await screen.findByRole('list', { name: 'Agents you can install' })
    expect(within(list).getAllByRole('code').map((c) => c.textContent)).toEqual([
      '/plugin install connect-ace@canopy-agents',
    ])
    expect(commands()).toContain('/connect-ace:setup')
    expect(commands().filter((c) => c?.endsWith(':setup') && c !== '/canopy:setup')).toEqual(['/connect-ace:setup'])
    expect(commands().some((c) => c?.includes('local') || c?.includes('ace-family'))).toBe(false)
  })

  it('says agents run on your machine, set up from the agent vault', () => {
    renderPage()
    expect(screen.getByText(/run on your machine, in your own Claude Code, set up from the agent's Canopy vault/)).toBeTruthy()
    expect(screen.queryByText(/with your own logins/)).toBeNull()
  })

  it('signed in, falls back to the example when the agents cannot be read', async () => {
    authState.value = { status: 'authenticated', user: { email: 'a@dimagi.com' } }
    listAgents.mockRejectedValue(new Error('offline'))
    renderPage()
    await waitFor(() => expect(listAgents).toHaveBeenCalled())
    expect(commands()).toContain('/plugin install ace@canopy-agents')
  })

  it('the Copy button puts the command on the clipboard and says Copied', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
    renderPage()
    fireEvent.click(screen.getByRole('button', { name: 'Copy /canopy:setup' }))
    expect(writeText).toHaveBeenCalledWith('/canopy:setup')
    expect(await screen.findByRole('button', { name: 'Copied /canopy:setup' })).toBeTruthy()
  })

  it('without a clipboard, Copy selects the command instead', () => {
    vi.stubGlobal('navigator', { ...navigator, clipboard: undefined })
    renderPage()
    fireEvent.click(screen.getByRole('button', { name: 'Copy /canopy:setup' }))
    expect(window.getSelection()?.toString()).toBe('/canopy:setup')
  })

  it('signed in with a workspace, links to creating an agent there', async () => {
    authState.value = { status: 'authenticated', user: { email: 'a@dimagi.com' } }
    active.value = 'marshellis'
    listAgents.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 200 })
    renderPage()
    expect(screen.getByRole('link', { name: 'Create an agent' }).getAttribute('href')).toBe('/w/marshellis/agents/new')
    await waitFor(() => expect(listAgents).toHaveBeenCalled())
  })

  it('signed out, says where creating an agent happens instead of linking', () => {
    renderPage()
    expect(screen.queryByRole('link', { name: 'Create an agent' })).toBeNull()
    expect(screen.getByText(/Sign in and open a workspace to create one/)).toBeTruthy()
  })

  it('has a #runner section, closed and marked advanced: download Canopy Runner, with the developer command kept aside', async () => {
    authState.value = { status: 'authenticated', user: { email: 'a@dimagi.com' } }
    active.value = 'marshellis'
    memberships.value = [{ slug: 'marshellis', role: 'editor' }]
    listAgents.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 200 })
    const { container } = renderPage()
    const runner = container.querySelector('#runner') as HTMLDetailsElement
    expect(runner.tagName).toBe('DETAILS')
    expect(runner.open).toBe(false)
    expect(runner.querySelector('summary')?.textContent?.trim()).toBe('Run agents on your own computer (advanced)')
    // It sits under Use from Claude Code.
    expect(container.querySelector('section[aria-labelledby="use-from-claude-code"]')?.contains(runner)).toBe(true)
    expect(runner?.textContent).toContain('Download Canopy Runner')
    await waitFor(() => expect(getRunnerDownloads).toHaveBeenCalled())
    expect(runner?.querySelector('details')?.textContent).toContain('Developers')
    expect(within(runner as HTMLElement).getAllByRole('code').map((c) => c.textContent)).toEqual(
      expect.arrayContaining([expect.stringMatching(/install-runner\.sh --workspace marshellis/)]),
    )
    expect(within(runner as HTMLElement).getByRole('link', { name: 'cloud runner guide' }).getAttribute('href')).toContain(
      'runner/ec2/README.md',
    )
    await waitFor(() => expect(listAgents).toHaveBeenCalled())
  })

  it('is not shown to someone who cannot pair a runner: signed out, or only a viewer', () => {
    const { container, unmount } = renderPage()
    expect(container.querySelector('#runner')).toBeNull()
    expect(screen.queryByText(/Unsigned build/)).toBeNull()
    unmount()
    authState.value = { status: 'authenticated', user: { email: 'a@dimagi.com' } }
    memberships.value = [{ slug: 'marshellis', role: 'viewer' }]
    listAgents.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 200 })
    expect(renderPage().container.querySelector('#runner')).toBeNull()
    expect(getRunnerDownloads).not.toHaveBeenCalled()
  })

  it('opened at #runner, scrolls to the runner section and opens it', () => {
    const scrolled: string[] = []
    const spy = vi.fn(function (this: HTMLElement) {
      scrolled.push(this.id)
    })
    Element.prototype.scrollIntoView = spy as unknown as Element['scrollIntoView']
    try {
      authState.value = { status: 'authenticated', user: { email: 'a@dimagi.com' } }
      memberships.value = [{ slug: 'marshellis', role: 'editor' }]
      listAgents.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 200 })
      const { container } = renderPage('/get-started#runner')
      expect(scrolled).toContain('runner')
      // A link to #runner (an agent's setup checklist) opens it.
      expect((container.querySelector('#runner') as HTMLDetailsElement).open).toBe(true)
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView
    }
  })
})
