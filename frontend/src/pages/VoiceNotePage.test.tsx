// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ListenDeps } from '@/listen/controller'
import { memoryStore, socketFactory } from '@/listen/testing'
import type { Pairing } from '@/listen/store'
import type { NoteView, VoiceNote } from '@/listen/voiceNote'
import { SentButUndelivered } from '@/lib/startSession'
import { NoteScreen, VoiceNotePage, type NoteSender } from './VoiceNotePage'

afterEach(() => cleanup())

const PAIRING: Pairing = { runner_id: 'runner-1', laptop_pub: 'BA3MdkjHijEY8mEoZv6D7xn0AwT2IzmeEhGhDys9HAXPMOgCdne8uRKUPpn_cRQOqbwkcTvht1wx_0BUckxPnQA', laptop_name: "Jonathan's MacBook" }

function deps(pairing: Pairing | null = PAIRING): ListenDeps {
  return {
    openSession: vi.fn(async () => 'sid'),
    endSession: vi.fn(async () => undefined),
    listRunners: vi.fn(async () => []),
    store: memoryStore(pairing),
    socket: socketFactory().make,
    wsUrl: (p) => `wss://x/${p}`,
    label: 'iPhone',
    startMic: vi.fn(async () => ({ stop: () => undefined, resume: async () => true })),
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (h) => clearTimeout(h as ReturnType<typeof setTimeout>),
  }
}

const sender: NoteSender = {
  send: vi.fn(async () => ({ id: 's-1', workspace: 'jonathan' })),
  resend: vi.fn(async () => undefined),
  agentName: vi.fn(async () => 'Hal'),
}

function show(d: ListenDeps, url = '/listen/voice?agent=hal&workspace=jonathan') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/listen/voice" element={<VoiceNotePage deps={d} sender={sender} />} />
        <Route path="/listen" element={<p>Listen home</p>} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('VoiceNotePage', () => {
  it('names the agent and starts the microphone from the tap', async () => {
    const d = deps()
    show(d)
    expect(await screen.findByRole('heading', { name: 'Talk to Hal' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Start recording' }))
    expect(d.startMic).toHaveBeenCalledTimes(1)
    expect(await screen.findByRole('button', { name: /Done/ })).toBeTruthy()
    await vi.waitFor(() => expect(d.openSession).toHaveBeenCalledWith('runner-1', 'meeting', expect.anything()))
  })

  it('sends an unpaired phone to pair first', async () => {
    show(deps(null))
    fireEvent.click(await screen.findByRole('link', { name: 'Pair with your laptop' }))
    expect(await screen.findByText('Listen home')).toBeTruthy()
  })

  it('asks for an agent when opened without one', async () => {
    show(deps(), '/listen/voice')
    expect(await screen.findByText(/Pick an agent from your account menu/)).toBeTruthy()
  })
})

describe('NoteScreen sending', () => {
  const VIEW: NoteView = {
    status: 'done', laptopName: 'MacBook', text: 'Book the venue for Friday',
    laptopSlow: false, reconnecting: false, micPaused: false, level: 0,
  }
  const doneNote = () => ({ view: VIEW, subscribe: () => () => undefined, dispose: () => undefined }) as unknown as VoiceNote

  function showNote(s: NoteSender) {
    return render(
      <MemoryRouter initialEntries={['/listen/voice']}>
        <Routes>
          <Route
            path="/listen/voice"
            element={<NoteScreen note={doneNote()} agent={{ slug: 'hal', workspace: 'jonathan' }} agentName="Hal" sender={s} onAgain={() => undefined} onRepair={() => undefined} />}
          />
          <Route path="/w/:workspace/sessions/:id" element={<p>Session page</p>} />
        </Routes>
      </MemoryRouter>,
    )
  }

  it('retries an undelivered note into the session it made, not a new one', async () => {
    const made = { id: 's-9', workspace: 'jonathan' }
    const s: NoteSender = {
      send: vi.fn(async () => { throw new SentButUndelivered(made, new Error('network down')) }),
      resend: vi.fn(async () => undefined),
      agentName: vi.fn(async () => 'Hal'),
    }
    showNote(s)
    fireEvent.click(await screen.findByRole('button', { name: /Send to Hal/ }))
    expect(await screen.findByText('network down')).toBeTruthy()
    const open = screen.getByRole('link', { name: 'Open the session' })
    expect(open.getAttribute('href')).toBe('/w/jonathan/sessions/s-9')

    fireEvent.click(screen.getByRole('button', { name: /Send to Hal/ }))
    expect(await screen.findByText('Session page')).toBeTruthy()
    expect(s.send).toHaveBeenCalledTimes(1)
    expect(s.resend).toHaveBeenCalledWith(made, 'Book the venue for Friday')
  })

  it('starts a fresh send again when the session itself was never made', async () => {
    const s: NoteSender = {
      send: vi.fn()
        .mockRejectedValueOnce(new Error('could not create'))
        .mockResolvedValueOnce({ id: 's-2', workspace: 'jonathan' }),
      resend: vi.fn(async () => undefined),
      agentName: vi.fn(async () => 'Hal'),
    }
    showNote(s)
    fireEvent.click(await screen.findByRole('button', { name: /Send to Hal/ }))
    expect(await screen.findByText('could not create')).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Open the session' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /Send to Hal/ }))
    expect(await screen.findByText('Session page')).toBeTruthy()
    expect(s.send).toHaveBeenCalledTimes(2)
    expect(s.resend).not.toHaveBeenCalled()
  })
})
