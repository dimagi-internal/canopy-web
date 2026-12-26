// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

vi.mock(import('@/api/appEmail'), async (orig) => ({ ...(await orig()), actOnAppEmails: vi.fn<typeof Api.actOnAppEmails>() }))

import * as Api from '@/api/appEmail'
import { ApiError } from '@/api/problem'
import { EmailNotice, outcomesOf, summary, useEmailAsk } from './appEmail'

const asked = () => ApiError.from(409, {
  type: 'https://canopy-web.dimagi.com/problems/confirm-email', title: 'Confirm this email', detail: 'x',
  extras: { token: 'T', count: 2, to: ['a@b.dev', 'c@d.dev'], name: 'Not moving forward', held: 1,
    sample: { to: 'a@b.dev', subject: 'Your application', body: 'Hi Ada' } },
}, 'x')

afterEach(cleanup)

function Press({ call, said }: { call: (t?: string) => Promise<unknown>; said: (x: unknown) => void }) {
  const { ask, confirmed } = useEmailAsk('Hiring')
  return <>{ask}<button onClick={() => { confirmed(call).then(said, (e: Error) => said(e.message)) }}>Reject</button></>
}

describe('canopy asks before an email the person has not seen', () => {
  it('shows who and what, and runs it again with their yes', async () => {
    const call = vi.fn<(t?: string) => Promise<string>>().mockRejectedValueOnce(asked()).mockResolvedValueOnce('done')
    const said = vi.fn<(x: unknown) => void>()
    render(<Press call={call} said={said} />)
    fireEvent.click(screen.getByText('Reject'))
    expect(await screen.findByText('Email 2 people?')).toBeTruthy()
    expect(screen.getByText('Hi Ada')).toBeTruthy()
    fireEvent.click(screen.getByText('Send 2 emails'))
    await waitFor(() => expect(said).toHaveBeenCalledWith('done'))
    expect(call.mock.calls).toEqual([[], ['T']])
  })

  it('does nothing on no, and says so', async () => {
    const call = vi.fn<(t?: string) => Promise<string>>().mockRejectedValue(asked())
    const said = vi.fn<(x: unknown) => void>()
    render(<Press call={call} said={said} />)
    fireEvent.click(screen.getByText('Reject'))
    fireEvent.click(await screen.findByText("Don't do this"))
    await waitFor(() => expect(said).toHaveBeenCalledWith('Nothing was done: the email was not confirmed.'))
    expect(call).toHaveBeenCalledTimes(1)
  })

  it('leaves any other refusal to the page', async () => {
    const said = vi.fn<(x: unknown) => void>()
    render(<Press call={() => Promise.reject(new Error('no'))} said={said} />)
    fireEvent.click(screen.getByText('Reject'))
    await waitFor(() => expect(said).toHaveBeenCalledWith('no'))
  })
})

describe('what became of the emails', () => {
  const rows = outcomesOf({ _effects: [
    { type: 'email', id: 1, to: 'a@b.dev', state: 'queued', status: 'queued — goes at 10:00 UTC' }, { type: 'job' },
    { type: 'email', id: 2, to: 'c@d.dev', state: 'held', status: 'held — the greeting has a missing name' }] })

  it('says it in one line', () => {
    expect(rows).toHaveLength(2)
    expect(summary(rows)).toBe('An email to a@b.dev is queued — goes at 10:00 UTC. The email to c@d.dev is held: the greeting has a missing name.')
    expect(summary([{ type: 'email', state: 'refused', status: 'not sent — email is off for this app' }]))
      .toBe('An email was not sent: email is off for this app.')
    expect(outcomesOf(null)).toEqual([])
  })

  it('stops only what has not gone', async () => {
    const calls: unknown[] = []
    vi.mocked(Api.actOnAppEmails).mockImplementation((...args) => {
      calls.push(args)
      return Promise.resolve([{ id: 1, ok: true, status: 'not sent' }])
    })
    render(<EmailNotice workspace="w" app="hiring" rows={rows} onClose={() => {}} />)
    fireEvent.click(screen.getByText("Don't send"))
    expect(await screen.findByText(/Stopped: 1 email will not be sent/)).toBeTruthy()
    expect(calls).toEqual([['w', 'hiring', [1], 'discard']])
  })
})
