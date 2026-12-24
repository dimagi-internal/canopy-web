// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { openMenu as openTrigger } from '@/testing/interact'
import { renderWithRouter } from '@/testing/render'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type * as WorkApi from '@/api/work'
import type * as LearningApi from '@/api/learning'

const getMySessionLearning = vi.fn<typeof LearningApi.getMySessionLearning>()
vi.mock(import('@/api/learning'), () => ({
  getMySessionLearning,
  removeMySession: vi.fn<typeof LearningApi.removeMySession>(),
  restoreMySession: vi.fn<typeof LearningApi.restoreMySession>(),
  declareMySessionProject: vi.fn<typeof LearningApi.declareMySessionProject>(),
  undeclareMySessionProject: vi.fn<typeof LearningApi.undeclareMySessionProject>(),
}))
vi.mock(import('@/api/work'), () => ({ listProjects: vi.fn<typeof WorkApi.listProjects>().mockResolvedValue([]) }))

const { ChatSessionMenu } = await import('./ChatSessionMenu')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const props = {
  sessionId: 's1',
  myRole: 'participant' as string | null,
  onToggleNotify: vi.fn(),
  onShare: vi.fn(async () => {}),
  onReset: vi.fn(),
  resetting: false,
  onClose: vi.fn(),
  closing: false,
}

async function openMenu() {
  await openTrigger(screen.getByTestId('chat-session-menu'))
  await waitFor(() => expect(screen.getByText('People…')).toBeTruthy())
}

describe('ChatSessionMenu — Learning…', () => {
  it('shows a participant the item, marked when removed, and opens the control', async () => {
    getMySessionLearning.mockResolvedValue({ session_id: 's1', excluded: true, elsewhere: false, projects: [] })
    renderWithRouter(<ChatSessionMenu {...props} />)
    await waitFor(() => expect(getMySessionLearning).toHaveBeenCalledWith('s1'))
    await openMenu()
    const item = await screen.findByTestId('session-learning')
    expect(item.textContent).toContain('removed')
    fireEvent.click(item)
    expect(await screen.findByText('Let learning use this again')).toBeTruthy()
  })

  it('hides it from anyone the route refuses (not in the session, or not a person)', async () => {
    getMySessionLearning.mockRejectedValue(new Error('Session not found'))
    renderWithRouter(<ChatSessionMenu {...props} />)
    await waitFor(() => expect(getMySessionLearning).toHaveBeenCalled())
    await openMenu()
    expect(screen.queryByTestId('session-learning')).toBeNull()
  })
})
