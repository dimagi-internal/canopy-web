// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'

import type { MemberOut, InviteOut, WorkspaceOut } from '@/api/workspaces'
import { ApiError } from '@/api/problem'
import { makeMe, makeWorkspace } from '@/testing/factories'

// vi.mock is hoisted above these declarations, but the factories aren't invoked
// until the dynamic `import('./WorkspaceMembersPage')` below actually pulls in
// '@/api/workspaces' — same pattern as
// RunnerAssignments.test.tsx / ChatSessionsPanel.test.tsx.
const listMembers = vi.fn<(slug: string) => Promise<MemberOut[]>>()
const removeMember = vi.fn<(slug: string, userId: number) => Promise<void>>()
const setMemberRole = vi.fn<(slug: string, userId: number, role: string) => Promise<MemberOut>>()
const listInvites = vi.fn<(slug: string) => Promise<InviteOut[]>>()
const createInvite = vi.fn<(slug: string, email: string, role: string) => Promise<InviteOut>>()
const revokeInvite = vi.fn<(slug: string, inviteId: number) => Promise<void>>()
const listTeamCandidates = vi.fn<(slug: string) => Promise<unknown[]>>()
const addTreeMember = vi.fn<(slug: string, userId: number, role: string) => Promise<MemberOut>>()
const reissueInvite = vi.fn<(slug: string, inviteId: number) => Promise<InviteOut>>()

vi.mock('@/api/workspaces', () => ({
  listMembers,
  removeMember,
  setMemberRole,
  listInvites,
  createInvite,
  revokeInvite,
  reissueInvite,
  listTeamCandidates,
  addTreeMember,
}))

let mockKind: WorkspaceOut['kind'] = 'workspace'
let mockRole: string | undefined = 'owner'
const mockRefresh = vi.fn<() => Promise<void>>()

vi.mock('@/components/people/MemberLearningMode', () => ({
  MemberLearningModeSection: () => <div data-testid="learning-mode-stub" />,
}))

vi.mock('@/components/people/WorkspaceCoaches', () => ({
  WorkspaceCoachesSection: ({ canManage }: { canManage: boolean }) => (
    <div data-testid="coaches-stub">{canManage ? 'manage' : 'view'}</div>
  ),
}))

vi.mock('@/components/agents/WorkspaceAgentDefaults', () => ({
  WorkspaceAgentDefaults: ({ workspace }: { workspace: string }) => (
    <div data-testid="agent-defaults-stub">{workspace}</div>
  ),
}))

const { WorkspaceMembersPage } = await import('./WorkspaceMembersPage')
const { renderApp } = await import('@/testing/render')

// The page needs to know "is the row I just changed MY OWN membership" to
// decide whether to refresh the (otherwise-stale) cached workspace list —
// see the self-demotion test below. `alice@dimagi.com` is the default
// `member()` fixture's email, so it doubles as "the signed-in user" here.
const asCaller = (at: string) => ({
  at,
  me: makeMe({ email: 'alice@dimagi.com', name: 'Alice' }),
  workspaces: mockRole ? [makeWorkspace({ slug: 'acme', display_name: 'Acme', role: mockRole, kind: mockKind })] : [],
  active: 'acme',
  refreshWorkspaces: mockRefresh,
})

function member(overrides: Partial<MemberOut> = {}): MemberOut {
  return {
    user_id: 1,
    email: 'alice@dimagi.com',
    display_name: 'Alice',
    role: 'owner',
    joined_at: '2026-01-01T00:00:00Z',
    inherited: false,
    scope: {},
    label: '',
    agent_slug: '',
    is_test: false,
    ...overrides,
  }
}

function invite(overrides: Partial<InviteOut> = {}): InviteOut {
  return {
    id: 1,
    email: 'bob@example.com',
    role: 'editor',
    scope: {},
    token: 'tok-123',
    expires_at: new Date(Date.now() + 86_400_000).toISOString(),
    accepted_at: null,
    revoked_at: null,
    ...overrides,
  }
}

function renderPage(initialEntry = '/w/acme/settings/members') {
  return renderApp(
    <Routes>
      <Route path="/w/:workspace/settings/members" element={<WorkspaceMembersPage />} />
      <Route path="/" element={<div>HOME</div>} />
    </Routes>,
    asCaller(initialEntry),
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  mockRole = 'owner'
})

describe('WorkspaceMembersPage', () => {
  it('stops loading when the members cannot be read, and says why', async () => {
    listMembers.mockRejectedValue(new Error('The server is busy.'))
    listInvites.mockResolvedValue([])
    renderPage()
    expect(await screen.findByText('The server is busy.')).toBeTruthy()
    expect(screen.queryByText('Loading…')).toBeNull()
  })

  it('lists members with roles and pending invites', async () => {
    listMembers.mockResolvedValue([
      member({ user_id: 1, email: 'alice@dimagi.com', role: 'owner' }),
      member({ user_id: 2, email: 'carol@dimagi.com', role: 'viewer' }),
    ])
    listInvites.mockResolvedValue([invite({ email: 'bob@example.com', role: 'editor' })])

    renderPage()

    expect(await screen.findByText('alice@dimagi.com')).toBeTruthy()
    expect(screen.getByText('carol@dimagi.com')).toBeTruthy()
    expect(screen.getByText('bob@example.com')).toBeTruthy()
  })

  it('names each member, tags an agent, and searches and sorts the list', async () => {
    listMembers.mockResolvedValue([
      member({ user_id: 1, email: 'alice@dimagi.com', display_name: 'Alice Ames', role: 'owner' }),
      member({ user_id: 2, email: 'zed@dimagi.com', display_name: 'Zed Zane', role: 'admin' }),
      member({ user_id: 3, email: 'carol@dimagi.com', display_name: 'Carol Cole', role: 'viewer' }),
      member({ user_id: 4, email: 'dan@dimagi.com', display_name: 'Dan Dole', role: 'editor' }),
      member({ user_id: 5, email: 'erin@dimagi.com', display_name: 'Erin Eto', role: 'editor' }),
      member({ user_id: 6, email: 'hal@dimagi-ai.com', display_name: 'Hal', role: 'editor', agent_slug: 'hal' }),
    ])
    listInvites.mockResolvedValue([])
    renderPage()
    await screen.findByText('Alice Ames')
    const names = () => Array.from(document.querySelectorAll('tr [data-kind] .truncate')).map((c) => c.textContent)
    // Name order by default; the agent carries its tag, a person does not.
    expect(names()).toEqual(['Alice Ames', 'Carol Cole', 'Dan Dole', 'Erin Eto', 'Hal', 'Zed Zane'])
    expect(document.querySelectorAll('[data-kind="agent"]')).toHaveLength(1)
    expect(screen.getByText('Agent')).toBeTruthy()
    expect(screen.getByText('hal@dimagi-ai.com')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Sort members'), { target: { value: 'role' } })
    expect(names()).toEqual(['Alice Ames', 'Zed Zane', 'Dan Dole', 'Erin Eto', 'Hal', 'Carol Cole'])
    fireEvent.change(screen.getByLabelText('Search members'), { target: { value: 'cole' } })
    expect(names()).toEqual(['Carol Cole'])
  })

  it('labels a test person "Test"', async () => {
    listMembers.mockResolvedValue([
      member({ user_id: 1, email: 'alice@dimagi.com', role: 'owner' }),
      member({ user_id: 7, email: 'house-test@family.example', display_name: '', role: 'app_member',
               label: 'App member: Home (household)', is_test: true }),
    ])
    listInvites.mockResolvedValue([])
    renderPage()
    expect(await screen.findByText('Test · App member: Home (household)')).toBeTruthy()
  })

  it('says what each role can do as a table read off the role mirror', async () => {
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([])
    renderPage()
    const table = within(await screen.findByTestId('workspace-role-help')).getByRole('table')
    const row = (label: RegExp) => within(table).getByText(label).closest('tr') as HTMLElement
    const marks = (tr: HTMLElement) => within(tr).getAllByLabelText(/yes|no/).map((c) => c.getAttribute('aria-label'))
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual(['Permission', 'Viewer', 'Editor', 'Admin', 'Owner', 'Superuser'])
    expect(marks(row(/^Read the workspace/))).toEqual(['yes', 'yes', 'yes', 'yes', 'yes'])
    expect(marks(row(/^Every log/))).toEqual(['no', 'no', 'yes', 'yes', 'yes'])
    expect(marks(row(/^The shared vault/))).toEqual(['no', 'no', 'no', 'yes', 'yes'])
    // The key rule is a row, not a footnote.
    const outbound = [...screen.getByTestId('role-outbound').querySelectorAll('td')].map((c) => c.textContent)
    expect(outbound.slice(1)).toEqual(['Answers only', 'Wait for approval', 'Wait for approval', 'Run', 'Run'])
  })

  it('shows the default access for agents for this workspace; what the caller may change is the server\'s to say', async () => {
    listMembers.mockResolvedValue([member({})])
    listInvites.mockResolvedValue([])
    renderPage()
    expect((await screen.findByTestId('agent-defaults-stub')).textContent).toBeTruthy()
  })

  it('puts the invite form directly under the members list, above pending invites', async () => {
    listMembers.mockResolvedValue([member({ user_id: 1, email: 'alice@dimagi.com', role: 'owner' })])
    listInvites.mockResolvedValue([])

    renderPage()

    await screen.findByText('alice@dimagi.com')
    const invite = screen.getByText('Invite someone')
    const after = (a: Node, b: Node) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)
    expect(after(screen.getByText('alice@dimagi.com'), invite)).toBe(true)
    expect(after(invite, screen.getByText('Pending invites'))).toBe(true)
    expect(after(invite, screen.getByTestId('workspace-role-help'))).toBe(true)
  })

  it('shows an owner of a parent workspace without controls, and lets the direct owner step down', async () => {
    listMembers.mockResolvedValue([
      member({ user_id: 1, email: 'alice@dimagi.com', role: 'owner' }),
      member({ user_id: 9, email: 'boss@dimagi.com', role: 'owner', inherited: true }),
    ])
    listInvites.mockResolvedValue([])

    renderPage()

    expect(await screen.findByText('boss@dimagi.com')).toBeTruthy()
    expect(screen.getByText(/via parent workspace/i)).toBeTruthy()
    // The inherited owner has no row here to change or remove.
    expect(screen.queryByLabelText('Remove boss@dimagi.com')).toBeNull()
    expect(screen.queryByLabelText('Change role for boss@dimagi.com')).toBeNull()
    // And alice is not the "only owner": the parent's owner still owns this.
    const select = screen.getByLabelText('Change role for alice@dimagi.com') as HTMLSelectElement
    expect(select.disabled).toBe(false)
  })

  it('does not show an accepted or revoked invite, but keeps an expired one', async () => {
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([
      invite({ id: 2, email: 'accepted@example.com', accepted_at: new Date().toISOString() }),
      invite({ id: 3, email: 'revoked@example.com', revoked_at: new Date().toISOString() }),
      invite({ id: 4, email: 'expired@example.com', expires_at: new Date(Date.now() - 1000).toISOString() }),
      invite({ id: 5, email: 'pending@example.com' }),
    ])

    renderPage()

    expect(await screen.findByText('pending@example.com')).toBeTruthy()
    expect(screen.queryByText('accepted@example.com')).toBeNull()
    expect(screen.queryByText('revoked@example.com')).toBeNull()
    // Expired is still outstanding: nobody acted on it, and "New link" revives it.
    expect(screen.getByText('expired@example.com')).toBeTruthy()
    expect(screen.getByText(/expired today/i)).toBeTruthy()
  })

  it('an expired invite offers resend but not a copy of the dead link', async () => {
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([
      invite({ id: 4, email: 'late@example.com', expires_at: new Date(Date.now() - 3 * 86_400_000).toISOString() }),
    ])

    renderPage()
    await screen.findByText('late@example.com')

    expect(screen.getByText(/expired 3 days ago/i)).toBeTruthy()
    expect(screen.queryByLabelText(/copy invite link for late@example.com/i)).toBeNull()
    expect(screen.getByLabelText(/resend invite to late@example.com/i)).toBeTruthy()
  })

  it('copy link on a pending invite copies its accept URL', async () => {
    const writeText = vi.fn<(t: string) => Promise<void>>().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([invite({ id: 3, email: 'bob@example.com', token: 'tok-abc' })])

    renderPage()
    await screen.findByText('bob@example.com')
    fireEvent.click(screen.getByLabelText(/copy invite link for bob@example.com/i))

    await waitFor(() => expect(writeText).toHaveBeenCalledWith(expect.stringMatching(/\/invite\/tok-abc$/)))
    expect(await screen.findByText('Copied!')).toBeTruthy()
  })

  it('resend reissues the invite, emails it, and shows the fresh URL', async () => {
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockRejectedValue(new Error('blocked')) } })
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([
      invite({ id: 4, email: 'late@example.com', token: 'old-tok', expires_at: new Date(Date.now() - 86_400_000).toISOString() }),
    ])
    reissueInvite.mockResolvedValue(
      invite({ id: 4, email: 'late@example.com', token: 'fresh-tok', email_status: 'sent' }),
    )

    renderPage()
    await screen.findByText('late@example.com')
    fireEvent.click(screen.getByLabelText(/resend invite to late@example.com/i))

    await waitFor(() => expect(reissueInvite).toHaveBeenCalledWith('acme', 4))
    expect(await screen.findByText(/fresh-tok/)).toBeTruthy()
    expect(screen.getByText(/previous one no longer works/i)).toBeTruthy()
    expect(screen.getByText(/emailed the invite to late@example.com/i)).toBeTruthy()
    // the row flipped from expired back to live
    expect(screen.getByLabelText(/copy invite link for late@example.com/i)).toBeTruthy()
  })

  it('a non-owner sees no link controls on invites', async () => {
    mockRole = 'viewer'
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([invite()])

    renderPage()
    await screen.findByText('bob@example.com')

    expect(screen.queryByLabelText(/copy invite link/i)).toBeNull()
    expect(screen.queryByLabelText(/resend invite/i)).toBeNull()
  })

  it('re-inviting an address with an outstanding invite does not duplicate the row', async () => {
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([invite({ id: 6, email: 'again@example.com' })])
    createInvite.mockResolvedValue(invite({ id: 6, email: 'again@example.com', token: 'rearmed' }))

    renderPage()
    await screen.findByText('again@example.com')
    fireEvent.change(screen.getByLabelText(/^email$/i), { target: { value: 'again@example.com' } })
    fireEvent.click(screen.getByRole('button', { name: /^send invite$/i }))

    await screen.findByText(/rearmed/)
    expect(screen.getAllByText('again@example.com')).toHaveLength(1)
  })

  it('an owner sees the invite form and revoke/remove controls', async () => {
    mockRole = 'owner'
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([invite()])

    renderPage()

    await screen.findByText('bob@example.com')
    expect(screen.getByLabelText(/remove alice@dimagi.com/i)).toBeTruthy()
    expect(screen.getByLabelText(/revoke invite to bob@example.com/i)).toBeTruthy()
    expect(screen.getByRole('button', { name: /^send invite$/i })).toBeTruthy()
  })

  it('a non-owner sees neither the invite form nor revoke/remove controls', async () => {
    mockRole = 'editor'
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([invite()])

    renderPage()

    await screen.findByText('bob@example.com')
    expect(screen.queryByLabelText(/remove alice@dimagi.com/i)).toBeNull()
    expect(screen.queryByLabelText(/revoke invite to bob@example.com/i)).toBeNull()
    expect(screen.queryByRole('button', { name: /^send invite$/i })).toBeNull()
  })

  it('creating an invite says it was emailed, and still shows the link to copy', async () => {
    mockRole = 'owner'
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([])
    createInvite.mockResolvedValue(
      invite({ id: 9, email: 'newperson@example.com', token: 'emailed-token', email_status: 'sent' }),
    )

    renderPage()
    await screen.findByText('alice@dimagi.com')
    fireEvent.change(screen.getByLabelText(/^email$/i), { target: { value: 'newperson@example.com' } })
    fireEvent.click(screen.getByRole('button', { name: /^send invite$/i }))

    expect(await screen.findByText(/emailed the invite to newperson@example.com/i)).toBeTruthy()
    expect(screen.getByText(/emailed-token/)).toBeTruthy()
    expect(screen.getByRole('button', { name: /copy link/i })).toBeTruthy()
  })

  it('when the email did not go out, the owner is told to send the link themselves', async () => {
    mockRole = 'owner'
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([])
    createInvite.mockResolvedValue(invite({ id: 9, email: 'newperson@example.com', token: 'brandnew-token' }))

    renderPage()
    await screen.findByText('alice@dimagi.com')

    fireEvent.change(screen.getByLabelText(/email/i), { target: { value: 'newperson@example.com' } })
    fireEvent.click(screen.getByRole('button', { name: /^send invite$/i }))

    await waitFor(() => expect(createInvite).toHaveBeenCalledWith('acme', 'newperson@example.com', 'viewer')) // invites default to viewer

    expect(await screen.findByText(/brandnew-token/)).toBeTruthy()
    expect(screen.getByRole('button', { name: /copy link/i })).toBeTruthy()
    expect(screen.getByText(/canopy didn't email this invite/i)).toBeTruthy()
  })

  it('revoke removes the invite row', async () => {
    mockRole = 'owner'
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([invite({ id: 7, email: 'gone-soon@example.com' })])
    revokeInvite.mockResolvedValue(undefined)

    renderPage()
    await screen.findByText('gone-soon@example.com')

    fireEvent.click(screen.getByLabelText(/revoke invite to gone-soon@example.com/i))

    await waitFor(() => expect(revokeInvite).toHaveBeenCalledWith('acme', 7))
    await waitFor(() => expect(screen.queryByText('gone-soon@example.com')).toBeNull())
  })

  it('removing a member removes the row', async () => {
    mockRole = 'owner'
    listMembers.mockResolvedValue([member({ user_id: 5, email: 'leaving@dimagi.com' })])
    listInvites.mockResolvedValue([])
    removeMember.mockResolvedValue(undefined)

    renderPage()
    await screen.findByText('leaving@dimagi.com')

    fireEvent.click(screen.getByLabelText(/remove leaving@dimagi.com/i))

    await waitFor(() => expect(removeMember).toHaveBeenCalledWith('acme', 5))
    await waitFor(() => expect(screen.queryByText('leaving@dimagi.com')).toBeNull())
  })

  it('an owner can change a role via the select, and the row updates', async () => {
    mockRole = 'owner'
    listMembers.mockResolvedValue([
      member({ user_id: 1, email: 'alice@dimagi.com', role: 'owner' }),
      member({ user_id: 2, email: 'carol@dimagi.com', role: 'viewer' }),
    ])
    listInvites.mockResolvedValue([])
    setMemberRole.mockResolvedValue(member({ user_id: 2, email: 'carol@dimagi.com', role: 'editor' }))

    renderPage()
    await screen.findByText('carol@dimagi.com')

    const select = screen.getByLabelText(/change role for carol@dimagi.com/i) as HTMLSelectElement
    fireEvent.change(select, { target: { value: 'editor' } })

    await waitFor(() => expect(setMemberRole).toHaveBeenCalledWith('acme', 2, 'editor'))
    await waitFor(() => expect((screen.getByLabelText(/change role for carol@dimagi.com/i) as HTMLSelectElement).value).toBe('editor'))
  })

  it('a non-owner sees static role text, not a select', async () => {
    mockRole = 'editor'
    listMembers.mockResolvedValue([member({ user_id: 2, email: 'carol@dimagi.com', role: 'viewer' })])
    listInvites.mockResolvedValue([])

    renderPage()
    await screen.findByText('carol@dimagi.com')

    expect(screen.queryByLabelText(/change role for carol@dimagi.com/i)).toBeNull()
    expect(screen.getByText('viewer')).toBeTruthy()
  })

  it('the sole owner\'s role select is disabled with a VISIBLE explanation (not mouse/hover-only)', async () => {
    mockRole = 'owner'
    listMembers.mockResolvedValue([member({ user_id: 1, email: 'alice@dimagi.com', role: 'owner' })])
    listInvites.mockResolvedValue([])

    renderPage()
    await screen.findByText('alice@dimagi.com')

    const select = screen.getByLabelText(/change role for alice@dimagi.com/i) as HTMLSelectElement
    expect(select.disabled).toBe(true)
    // A `title` attribute alone is mouse/hover-only — invisible to screen
    // readers and touch. There must be plain visible text explaining why,
    // wired to the control via aria-describedby.
    expect(screen.getByText(/only owner/i)).toBeTruthy()
    const describedBy = select.getAttribute('aria-describedby')
    expect(describedBy).toBeTruthy()
    expect(document.getElementById(describedBy as string)?.textContent).toMatch(/only owner/i)
  })

  it("refreshes the cached workspace list when the signed-in owner changes their OWN role (avoids a stale isOwner)", async () => {
    mockRole = 'owner'
    listMembers.mockResolvedValue([
      member({ user_id: 1, email: 'alice@dimagi.com', role: 'owner' }),
      member({ user_id: 2, email: 'bob@dimagi.com', role: 'owner' }),
    ])
    listInvites.mockResolvedValue([])
    setMemberRole.mockResolvedValue(member({ user_id: 1, email: 'alice@dimagi.com', role: 'editor' }))

    renderPage()
    await screen.findByText('alice@dimagi.com')

    const select = screen.getByLabelText(/change role for alice@dimagi.com/i) as HTMLSelectElement
    fireEvent.change(select, { target: { value: 'editor' } })

    await waitFor(() => expect(setMemberRole).toHaveBeenCalledWith('acme', 1, 'editor'))
    await waitFor(() => expect(mockRefresh).toHaveBeenCalled())
  })

  it("does not refresh the cached workspace list when changing SOMEONE ELSE's role", async () => {
    mockRole = 'owner'
    listMembers.mockResolvedValue([
      member({ user_id: 1, email: 'alice@dimagi.com', role: 'owner' }),
      member({ user_id: 2, email: 'bob@dimagi.com', role: 'owner' }),
    ])
    listInvites.mockResolvedValue([])
    setMemberRole.mockResolvedValue(member({ user_id: 2, email: 'bob@dimagi.com', role: 'editor' }))

    renderPage()
    await screen.findByText('bob@dimagi.com')

    const select = screen.getByLabelText(/change role for bob@dimagi.com/i) as HTMLSelectElement
    fireEvent.change(select, { target: { value: 'editor' } })

    await waitFor(() => expect(setMemberRole).toHaveBeenCalledWith('acme', 2, 'editor'))
    expect(mockRefresh).not.toHaveBeenCalled()
  })

  it('a role-change failure surfaces an error and leaves the row unchanged', async () => {
    mockRole = 'owner'
    listMembers.mockResolvedValue([
      member({ user_id: 1, email: 'alice@dimagi.com', role: 'owner' }),
      member({ user_id: 2, email: 'carol@dimagi.com', role: 'viewer' }),
    ])
    listInvites.mockResolvedValue([])
    setMemberRole.mockRejectedValue(new ApiError(400, 'cannot demote the last owner'))

    renderPage()
    await screen.findByText('carol@dimagi.com')

    const select = screen.getByLabelText(/change role for carol@dimagi.com/i) as HTMLSelectElement
    fireEvent.change(select, { target: { value: 'owner' } })

    await waitFor(() => expect(screen.getByText(/cannot demote the last owner/i)).toBeTruthy())
  })

  it('redirects to the workspace home on a 404 (non-member)', async () => {
    listMembers.mockRejectedValue(new ApiError(404, 'workspace not found'))
    listInvites.mockResolvedValue([])

    renderPage()

    expect(await screen.findByText('HOME')).toBeTruthy()
  })
})

describe('WorkspaceMembersPage of a team', () => {
  afterEach(() => { mockKind = 'workspace' })

  it('adds people and agents from the organisation and offers no invites', async () => {
    mockKind = 'team'
    mockRole = 'owner'
    listMembers.mockResolvedValue([member()])
    listInvites.mockResolvedValue([])
    listTeamCandidates.mockResolvedValue([
      { user_id: 7, email: 'ed@dimagi.com', display_name: 'Ed', agent_slug: '' },
      { user_id: 8, email: 'pg@dimagi-ai.com', display_name: 'PG', agent_slug: 'pg' },
    ])
    addTreeMember.mockResolvedValue(member({ user_id: 8, email: 'pg@dimagi-ai.com', display_name: 'PG', role: 'editor' }))
    renderApp(<WorkspaceMembersPage />, { ...asCaller('/w/acme/settings/members'), path: '/w/:workspace/settings/members' })
    const who = await screen.findByLabelText('Person or agent')
    await waitFor(() => expect(within(who).getByText('PG (pg)')).toBeTruthy())
    expect(screen.queryByText('Invite someone')).toBeNull()
    expect(screen.queryByText('Pending invites')).toBeNull()
    fireEvent.change(who, { target: { value: '8' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    await waitFor(() => expect(addTreeMember).toHaveBeenCalledWith('acme', 8, 'editor'))
    await waitFor(() => expect(within(who).queryByText('PG (pg)')).toBeNull())
  })
})
