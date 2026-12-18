// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { EmbedApp } from './EmbedApp'

/** The real socket hook, with its options kept so a test can deliver a canopy frame
 *  (`onUnknownEvent`) as the conversation's socket would. */
let socketOpts: { onUnknownEvent?: (f: { event: string; data?: unknown }) => void } = {}
vi.mock('canopy-ui/chat', async (orig) => {
  const real = await orig<typeof import('canopy-ui/chat')>()
  return {
    ...real,
    useSessionSocket: (opts: Parameters<typeof real.useSessionSocket>[0]) => {
      socketOpts = opts as typeof socketOpts
      return real.useSessionSocket(opts)
    },
  }
})
import type { ActionSpec, HostInit, HostLink } from './hostLink'

/**
 * What the frame asks canopy for, and where.
 *
 * These are URL-and-payload assertions rather than a rendering test, because
 * the bug they exist for is invisible in the DOM: the frame asked the right
 * question of the wrong tenant, and the only witness is the request it made.
 */

const AGENTS = [
  { slug: 'echo', name: 'Echo', description: '', avatar_url: '', workspace: 'connect' },
  { slug: 'hal', name: 'Hal', description: '', avatar_url: '', workspace: 'dimagi' },
]

function fakeLink(overrides: Partial<HostLink> = {}): HostLink {
  const init: HostInit = { token: 'tok', actions: [] }
  return {
    waitForInit: async () => init,
    requestToken: async () => ({ token: 'tok', expiresAt: '' }),
    requestContext: async () => ({ route: '/w/connect/agents/echo/inbox' }),
    runAction: async () => undefined,
    actions: (): ActionSpec[] => [],
    onActionsChanged: () => () => undefined,
    // `null`, not `{}`: a host that does not use the state channel must not be
    // read as one declaring the user's screen blank.
    pageState: () => null,
    onPageStateChanged: () => () => undefined,
    onThemeChanged: () => () => undefined,
    onAsk: () => () => undefined,
    onOpenSession: () => () => undefined,
    reportSession: () => undefined,
    invalidate: () => undefined,
    requestClose: () => undefined,
    reportSignOff: () => undefined,
    onParams: () => () => undefined,
    emitAppEvent: () => false,
    reportUnavailable: () => undefined,
    requestHeight: () => undefined,
    requestExpand: () => undefined,
    isExpanded: () => false,
    onDisplayChanged: () => () => undefined,
    requestSnap: () => undefined,
    isSnapped: () => false,
    onSnapChanged: () => () => undefined,
    dispose: () => undefined,
    ...overrides,
  }
}

/** Every request the frame made, in order. */
let calls: Array<{ url: string; init?: RequestInit }>

beforeEach(() => {
  calls = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url: String(url), init })
      if (String(url).includes('/api/embed/agents')) {
        return { ok: true, status: 200, json: async () => AGENTS } as Response
      }
      return { ok: true, status: 200, json: async () => ({ id: 'sess-1' }) } as Response
    }),
  )
})

afterEach(async () => {
  // UNMOUNT FIRST, and this is the fix for a real flake rather than tidiness.
  // Without it every component stays mounted for the rest of the file, and its
  // in-flight promises keep running: a previous test's session create would
  // resolve during a LATER test and fire its follow-up attach, which landed in
  // that test's freshly-reset `calls` array. Symptom, seen in CI on an
  // unrelated docs PR: "shows the picker rather than guessing" failing with a
  // captured POST to /api/canopy-sessions/sess-1/attach — a request the test
  // it was attributed to never made. This file was the only one in the repo
  // rendering components without cleanup.
  cleanup()
  // Unmounting does not stop what is already in flight, so wait for it: a send whose create
  // answers late (a loaded runner) would otherwise make its follow-up calls on the NEXT test's
  // `fetch`, into that test's `calls`.
  await requestsSettled()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

/** Wait until every request made through the current `fetch` mock has been answered and no new
 *  one has started for a macrotask: a create's follow-ups start in the microtasks after it. */
async function requestsSettled() {
  const f = globalThis.fetch as unknown as { mock?: { calls: unknown[]; settledResults: Array<{ type: string }> } }
  if (!f.mock) return
  const mock = f.mock
  for (;;) {
    const seen = mock.calls.length
    await vi.waitFor(() => expect(mock.settledResults.every((r) => r.type !== 'incomplete')).toBe(true))
    await new Promise((r) => setTimeout(r, 0))
    if (mock.calls.length === seen) return
  }
}

/**
 * The session-CREATE request, if one was made.
 *
 * Matches the collection endpoint specifically. Matching any POST containing
 * "canopy-sessions" also matched `POST /api/canopy-sessions/{id}/attach`, so
 * `expect(created()).toBeUndefined()` could fail on an attach — a request that
 * is not a create and that the failing test had not made. A helper named
 * `created` should not answer true for something else.
 */
/** The request that started a conversation, on EITHER surface.
 *
 *  A member's goes to `…/canopy-sessions/` and a contact's to
 *  `/api/contact/sessions`. Still anchored at the end so it cannot match a
 *  sub-resource like `…/sess-1/attach` — the property this regex
 *  exists for. */
/** Type a first message and send it — which is what now creates the session.
 *
 *  Nothing is created on mount any more (see the regression test below), so
 *  every assertion about the create call has to go through the composer, the
 *  same way a person does. */
async function say(text = 'hello') {
  // The start screen is the kit's SendBox now, the same composer the chat uses
  // once the session exists — so this drives it exactly as the chat is driven.
  const box = await screen.findByPlaceholderText(/^Type a message/)
  fireEvent.change(box, { target: { value: text } })
  fireEvent.click(screen.getByTestId('send'))
}

const created = () =>
  calls.find(
    (c) =>
      c.init?.method === 'POST' &&
      (/\/canopy-sessions\/$/.test(c.url) || /\/contact\/sessions$/.test(c.url)),
  )

describe('snapping the rail into the page', () => {
  it('offers snap only when the host allows it, and asks the host', async () => {
    const requestSnap = vi.fn()
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [], snappable: true }),
          requestSnap,
        })}
        app="canopy-web"
      />,
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Snap into the page' }))
    expect(requestSnap).toHaveBeenCalledWith(true)
  })

  it('offers to float it again once snapped', async () => {
    const requestSnap = vi.fn()
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [], snappable: true, snapped: true }),
          isSnapped: () => true,
          requestSnap,
        })}
        app="canopy-web"
      />,
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Float over the page' }))
    expect(requestSnap).toHaveBeenCalledWith(false)
  })

  it('has no snap control while expanded, or for a host that did not allow it', async () => {
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [], snappable: true, expandable: true }),
          isExpanded: () => true,
        })}
        app="canopy-web"
      />,
    )
    await screen.findByRole('button', { name: 'Collapse panel' })
    expect(screen.queryByRole('button', { name: 'Snap into the page' })).toBeNull()
  })
})

describe('expanding the panel', () => {
  it('offers expand only when the host allows it, and asks the host', async () => {
    const requestExpand = vi.fn()
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [], expandable: true }),
          requestExpand,
        })}
        app="canopy-web"
      />,
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Expand panel' }))
    expect(requestExpand).toHaveBeenCalledWith(true)
  })

  it('has no expand control for a host that did not allow it', async () => {
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }) })}
        app="canopy-web"
      />,
    )
    await screen.findByPlaceholderText(/^Type a message/)
    expect(screen.queryByRole('button', { name: 'Expand panel' })).toBeNull()
  })

  it('collapses on Esc while expanded', async () => {
    const requestExpand = vi.fn()
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [], expandable: true }),
          isExpanded: () => true,
          requestExpand,
        })}
        app="canopy-web"
      />,
    )
    await screen.findByRole('button', { name: 'Collapse panel' })
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(requestExpand).toHaveBeenCalledWith(false)
  })
})

describe('starting a conversation', () => {
  it('creates NOTHING until somebody actually says something', async () => {
    // The bug this exists for: the chrome sets the iframe `src` when it is
    // built, not when the panel is opened, so the frame boots on every page
    // view. Creating the session on mount therefore created one per page load
    // — three empty sessions turned up in a real list within an hour of the
    // widget being switched on, each with no runner, because no turn had ever
    // been enqueued.
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }) })}
        app="canopy-web"
      />,
    )

    // Wait until the frame has settled far enough to have created one.
    await screen.findByPlaceholderText(/^Type a message/)

    expect(created()).toBeUndefined()
    // The one POST it makes is the warm-up, which creates and starts nothing
    // (`POST /api/embed/prepare`): it lets the agent's runner get ready.
    const posts = calls.filter((c) => c.init?.method === 'POST')
    expect(posts.map((c) => new URL(c.url, 'http://x').pathname)).toEqual(
      posts.length ? ['/api/embed/prepare'] : [],
    )
  })

  it('asks the agent its runner to get ready as the panel opens, naming only the agent', async () => {
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }) })}
        app="canopy-web"
      />,
    )
    await screen.findByPlaceholderText(/^Type a message/)
    await waitFor(() =>
      expect(calls.some((c) => c.url.includes('/api/embed/prepare') && c.init?.method === 'POST')).toBe(true),
    )
    const prepare = calls.find((c) => c.url.includes('/api/embed/prepare'))!
    expect(JSON.parse(String(prepare.init?.body))).toEqual({ agent_slug: 'hal' })
    expect(created()).toBeUndefined()
  })

  it('sends the first message with the session it just created', async () => {
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }) })}
        app="canopy-web"
      />,
    )
    await say('what is stale here?')

    await waitFor(() =>
      expect(calls.some((c) => c.url.includes('/send'))).toBe(true),
    )
    const sent = calls.find((c) => c.url.includes('/send'))!
    expect(JSON.parse(String(sent.init!.body)).text).toContain('what is stale here?')
  })


  it('creates the session in the AGENT\'s workspace, not the caller\'s default', async () => {
    // THE bug. `/api/canopy-sessions/` resolves to the caller's default
    // workspace and `create_session` 404s an agent that is not in it — so an
    // agent in a second workspace was offered by the picker and refused on
    // click. Worse for a user with no unambiguous default: a 422 before it
    // even looks at the agent.
    render(<EmbedApp link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }) })} app="canopy-web" />)
    await say()

    await waitFor(() => expect(created()).toBeDefined())
    expect(created()!.url).toContain('/api/w/dimagi/canopy-sessions/')
  })

  it('uses the workspace of whichever agent was picked', async () => {
    render(<EmbedApp link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'echo', actions: [] }) })} app="canopy-web" />)
    await say()

    await waitFor(() => expect(created()).toBeDefined())
    expect(created()!.url).toContain('/api/w/connect/canopy-sessions/')
  })

  it('still refuses to send embed_app — canopy stamps it from the token', async () => {
    render(<EmbedApp link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }) })} app="canopy-web" />)
    await say()

    await waitFor(() => expect(created()).toBeDefined())
    expect(JSON.parse(String(created()!.init!.body))).not.toHaveProperty('embed_app')
  })

  it('shows the picker rather than guessing when several agents are on offer', async () => {
    render(<EmbedApp link={fakeLink()} app="canopy-web" />)

    expect(await screen.findByText('Echo')).toBeTruthy()
    expect(screen.getByText('Hal')).toBeTruthy()
    expect(created()).toBeUndefined()
  })
})

describe('a question the page asks (widget.ask)', () => {
  it('starts a conversation with it as the first message, without anyone typing', async () => {
    let deliver: ((text: string) => void) | null = null
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }),
          onAsk: (listener) => {
            deliver = listener
            return () => undefined
          },
        })}
        app="canopy-web"
      />,
    )
    await screen.findByPlaceholderText(/^Type a message/)
    expect(created()).toBeUndefined()

    deliver!('Explain the answer on this page.')

    await waitFor(() => expect(calls.some((c) => c.url.includes('/send'))).toBe(true))
    expect(created()).toBeDefined()
    const sent = calls.find((c) => c.url.includes('/send'))!
    expect(JSON.parse(String(sent.init!.body)).text).toContain('Explain the answer on this page.')
  })

  it('tries a failed start once more, and sends on the second try', async () => {
    let failures = 1
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url: String(url), init })
        if (String(url).includes('/api/embed/agents')) {
          return { ok: true, status: 200, json: async () => AGENTS } as Response
        }
        if (init?.method === 'POST' && /canopy-sessions\/$/.test(String(url)) && failures-- > 0) {
          return { ok: false, status: 403, json: async () => ({ detail: 'not yet' }) } as Response
        }
        return { ok: true, status: 200, json: async () => ({ id: 'sess-1' }) } as Response
      }),
    )
    let deliver: ((text: string) => void) | null = null
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }),
          onAsk: (listener) => {
            deliver = listener
            return () => undefined
          },
        })}
        app="canopy-web"
      />,
    )
    await screen.findByPlaceholderText(/^Type a message/)
    deliver!('Explain the answer on this page.')

    await waitFor(() => expect(calls.some((c) => c.url.includes('/send'))).toBe(true), { timeout: 4000 })
    const sent = calls.find((c) => c.url.includes('/send'))!
    expect(JSON.parse(String(sent.init!.body)).text).toContain('Explain the answer on this page.')
  })

  it('leaves the question in the composer, with the reason, when it cannot start at all', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url: String(url), init })
        if (String(url).includes('/api/embed/agents')) {
          return { ok: true, status: 200, json: async () => AGENTS } as Response
        }
        if (init?.method === 'POST') {
          return { ok: false, status: 403, json: async () => ({ detail: 'refused' }) } as Response
        }
        return { ok: true, status: 200, json: async () => [] } as Response
      }),
    )
    let deliver: ((text: string) => void) | null = null
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }),
          onAsk: (listener) => {
            deliver = listener
            return () => undefined
          },
        })}
        app="canopy-web"
      />,
    )
    await screen.findByPlaceholderText(/^Type a message/)
    deliver!('Explain the answer on this page.')

    const box = (await waitFor(
      () => {
        const b = screen.getByPlaceholderText(/^Type a message/) as HTMLTextAreaElement
        expect(b.value).toBe('Explain the answer on this page.')
        return b
      },
      { timeout: 4000 },
    )) as HTMLTextAreaElement
    expect(box).toBeTruthy()
    expect(calls.some((c) => c.url.includes('/send'))).toBe(false)
  })

  it('waits for the agent to be known when it arrives during start-up', async () => {
    let deliver: ((text: string) => void) | null = null
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }),
          onAsk: (listener) => {
            deliver = listener
            // Delivered at once, as a held question would be.
            listener('Why this schedule?')
            return () => undefined
          },
        })}
        app="canopy-web"
      />,
    )
    expect(deliver).not.toBeNull()

    await waitFor(() => expect(calls.some((c) => c.url.includes('/send'))).toBe(true))
    const sent = calls.find((c) => c.url.includes('/send'))!
    expect(JSON.parse(String(sent.init!.body)).text).toContain('Why this schedule?')
  })
})

describe('a contact behind the frame', () => {
  const ME: {
    contact_id: number
    display_name: string
    app: string
    agents: { slug: string; name: string; description: string }[]
  } = {
    contact_id: 7,
    display_name: 'Amina',
    app: 'connect-labs',
    agents: [{ slug: 'echo', name: 'Echo', description: '' }],
  }

  function asContact() {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url: String(url), init })
        const path = String(url)
        if (path.includes('/api/embed/agents')) {
          // What the login middleware answers a request with no user.
          return { ok: false, status: 401, json: async () => ({}) } as Response
        }
        if (path.includes('/api/contact/me')) {
          return { ok: true, status: 200, json: async () => ME } as Response
        }
        return { ok: true, status: 200, json: async () => ({ id: 'sess-c' }) } as Response
      }),
    )
  }

  it('starts its conversation on the contact surface, not the tenant one', async () => {
    // The tenant path would 401: a contact has no workspace and no membership,
    // so `/api/w/{ws}/canopy-sessions/` is not a route they can reach.
    asContact()
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'echo', actions: [] }) })}
        app="connect-labs"
      />,
    )
    await say()

    await waitFor(() => expect(created()).toBeDefined())
    expect(created()!.url).toContain('/api/contact/sessions')
    expect(created()!.url).not.toContain('/api/w/')
  })

  it('asks the embed surface first, so a user pays nothing for the probe', async () => {
    asContact()
    render(<EmbedApp link={fakeLink()} app="connect-labs" />)

    await waitFor(() => expect(calls.some((c) => c.url.includes('/api/contact/me'))).toBe(true))
    // First out is the user surface. The contact call comes after — with the
    // client's own one-shot 401 retry in between, which is why this asserts on
    // order rather than on an index.
    expect(calls[0].url).toContain('/api/embed/agents')
    const probe = calls.findIndex((c) => c.url.includes('/api/embed/agents'))
    const fallback = calls.findIndex((c) => c.url.includes('/api/contact/me'))
    expect(probe).toBeLessThan(fallback)
  })

  it('offers the agents the site vouched it may', async () => {
    // Two, because with exactly one the frame skips the picker and opens the
    // conversation — correct behaviour, and it made the one-agent version of
    // this test look broken.
    ME.agents = [
      { slug: 'echo', name: 'Echo', description: '' },
      { slug: 'hal', name: 'Hal', description: '' },
    ]
    asContact()
    render(<EmbedApp link={fakeLink()} app="connect-labs" />)

    expect(await screen.findByText('Echo')).toBeTruthy()
    expect(screen.getByText('Hal')).toBeTruthy()
  })

  it('tells the host to remove the launcher when canopy offers a contact no agent', async () => {
    // Every agent the site offers acts on it as the visitor, which a contact (no
    // passkey) can never permit, so canopy lists none: no panel at all.
    ME.agents = []
    asContact()
    const reportUnavailable = vi.fn()
    render(<EmbedApp link={fakeLink({ reportUnavailable })} app="connect-labs" />)
    await waitFor(() => expect(reportUnavailable).toHaveBeenCalledTimes(1))
  })

  it('never asks a contact to let the agent act as them', async () => {
    ME.agents = [{ slug: 'echo', name: 'Echo', description: '' }]
    asContact()
    const requestToken = vi.fn(async () => ({ token: 't2', expiresAt: '' }))
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'echo', actions: [] }), requestToken })}
        app="connect-labs"
      />,
    )
    await say()
    // The whole send, not just its create: nothing on the way asks for the permission.
    await waitFor(() => expect(calls.some((c) => c.url.includes('/send'))).toBe(true))
    expect(created()).toBeDefined()
    expect(requestToken).not.toHaveBeenCalledWith({ grant: true })
    expect(calls.some((c) => c.url.includes('host-grant'))).toBe(false)
    expect(screen.queryByTestId('page-grant-confirm')).toBeNull()
  })
})

describe('what the agent is asked, and what the conversation ends up called', () => {
  it('leads with what the person typed, not the page context', async () => {
    // The runner names an emdash task from the prompt's OPENING words. Leading
    // with the context block produced tasks called
    // `c-context-from-the-page-i-am-on-8e56` for somebody who typed "tell me
    // about this page" — they could not find their own conversation, on a real
    // deployment, which is how this was found.
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }),
          requestContext: async () => ({ surface: 'the supervisor inbox', path: '/supervisor' }),
        })}
        app="canopy-web"
      />,
    )
    await say('Tell me about this page')

    await waitFor(() => expect(calls.some((c) => c.url.includes('/send'))).toBe(true))
    const text = JSON.parse(String(calls.find((c) => c.url.includes('/send'))!.init!.body)).text

    expect(text.startsWith('Tell me about this page')).toBe(true)
    // The context still travels — it is moved, not dropped.
    expect(text).toContain('/supervisor')
  })

  it('sends the bare message when the host offers no context', async () => {
    render(
      <EmbedApp
        link={fakeLink({
          waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }),
          requestContext: async () => ({}),
        })}
        app="canopy-web"
      />,
    )
    await say('hello')

    await waitFor(() => expect(calls.some((c) => c.url.includes('/send'))).toBe(true))
    const text = JSON.parse(String(calls.find((c) => c.url.includes('/send'))!.init!.body)).text
    expect(text).toBe('hello')
  })
})

describe('the page is declared BEFORE the turn is queued', () => {
  /**
   * Found by driving the real widget on the real deployment. Observed order was
   *
   *     create → SEND → page-actions → page-state
   *
   * because both declarations lived in effects keyed on `sessionId`, which React
   * runs after the render that follows the send. So the FIRST message of a
   * conversation enqueued a turn describing a page that had not spoken yet, and
   * whether the agent could see the screen came down to whether a runner claimed
   * the turn before two more round-trips landed.
   *
   * It worked when I tried it. That is the point: the failing case is the
   * opening message — "close the ones I'm looking at" — and a slow runner hides
   * it every time a human checks by hand.
   */
  const withPage = () =>
    fakeLink({
      waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }),
      actions: () => [{ name: 'dismissItems' }] as never,
      pageState: () => ({ visible_ids: [1, 2, 3], backing_tool: 'list_fleet_tasks' }),
    })

  const order = () =>
    calls
      .map((c) => c.url)
      .filter((u) => /page-state|page-actions|\/send/.test(u))
      .map((u) => (u.includes('page-state') ? 'state' : u.includes('page-actions') ? 'actions' : 'send'))

  // `indexOf` alone is NOT enough, and getting this wrong nearly shipped: a
  // missing declaration returns -1, and -1 is less than every real index — so
  // the naive ordering assertion is satisfied by the thing being ABSENT. Both
  // tests below therefore assert PRESENCE first; verified by reverting the fix
  // and watching them go red.
  type Step = 'state' | 'actions' | 'send'
  const before = (first: Step, second: Step) => {
    const seq = order()
    expect(seq).toContain(first)
    expect(seq).toContain(second)
    expect(seq.indexOf(first)).toBeLessThan(seq.indexOf(second))
  }

  it('sends the person\'s words alone when the page has declared its state', async () => {
    // The declared state is not pasted under the first message: it would show
    // a JSON dump under the question the person typed. The agent learns the page exists
    // from the caller envelope (canopy-web `caller_context.build()["page"]`,
    // surfaced by the canopy plugin's UserPromptSubmit hook), outside the
    // person's words; the state itself is declared before the send (below).
    render(<EmbedApp link={withPage()} app="canopy-web" />)

    await say('what am I looking at?')

    await waitFor(() => expect(order()).toContain('send'))
    const sent = calls.find((c) => c.url.includes('/send'))
    const body = JSON.parse(String(sent!.init?.body))
    expect(body.text).toBe('what am I looking at?')
  })

  it('declares the state as it is at send time, not at mount', async () => {
    // `setPageState` pushes on every change, so a filter applied after the panel
    // opened must be what the agent can read.
    let state: Record<string, unknown> = { visible_ids: [1], backing_tool: 'list_fleet_tasks' }
    const link = fakeLink({
      waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }),
      pageState: () => state,
    })
    render(<EmbedApp link={link} app="canopy-web" />)
    state = { visible_ids: [7, 8, 9], backing_tool: 'list_fleet_tasks' }

    await say('and now?')

    await waitFor(() => expect(calls.some((c) => c.url.includes('/send'))).toBe(true))
    const declared = calls.find((c) => c.url.includes('/page-state'))
    expect(declared).toBeTruthy()
    expect(String(declared!.init?.body)).toContain('7')
  })

  it('declares what is on screen before sending', async () => {
    render(<EmbedApp link={withPage()} app="canopy-web" />)

    await say('close the ones I am looking at')

    await waitFor(() => expect(order()).toContain('send'))
    before('state', 'send')
  })

  it('declares what the page can do before sending', async () => {
    render(<EmbedApp link={withPage()} app="canopy-web" />)

    await say('close the ones I am looking at')

    await waitFor(() => expect(order()).toContain('send'))
    before('actions', 'send')
  })

  it('still sends when the host declares no state at all', async () => {
    // A host that does not use the channel must not have its chat blocked on a
    // declaration it will never make.
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }) })}
        app="canopy-web"
      />,
    )

    await say('hello')

    await waitFor(() => expect(calls.some((c) => c.url.includes('/send'))).toBe(true))
    // And it does NOT declare an empty screen on that host's behalf.
    expect(calls.some((c) => c.url.includes('page-state'))).toBe(false)
  })
})

/**
 * What the panel SAYS while it works.
 *
 * The complaint these exist for: the widget mounts the same `ChatPanel` as
 * canopy's chat page and looked visibly worse, because the host wired none of
 * the panel's feedback seams. The first message was the worst of it — sent
 * over HTTP before the chat component exists, so nothing on the socket ever
 * announced it and the person who typed it watched their own question vanish
 * into an empty box.
 */
describe('feedback while the agent works', () => {
  async function startChatting() {
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }) })}
        app="canopy-web"
      />,
    )
    await say('what changed in this skill?')
    await waitFor(() => expect(created()).toBeDefined())
  }

  it('shows the question you just asked, instead of an empty panel', async () => {
    await startChatting()
    // It is not a server row yet — it becomes one only when the agent's
    // transcript ships it back, which is seconds away at best and never if
    // the runner is offline.
    await waitFor(() =>
      expect(screen.getByText('what changed in this skill?')).toBeTruthy(),
    )
  })

  it('says something is happening from the first paint, without echoing the page-context block', async () => {
    await startChatting()
    // No socket frame has arrived; this is the client-side half, which is the
    // only thing that can answer before the turn is even enqueued.
    await waitFor(() => expect(screen.getByTestId('pending-reply')).toBeTruthy())
    // The context rides the first message so the agent can read it. Showing
    // it in the transcript would bury a one-line question under a JSON blob.
    expect(screen.queryByText(/agents\/echo\/inbox/)).toBeNull()
  })
})

describe('the agent and your earlier conversations', () => {
  const EARLIER = [
    { id: 'old-hal', agent_slug: 'hal', title: 'cw-old-thread', opening: 'Older question', created_at: '2026-09-20T10:00:00Z',
      last_activity_at: '2026-09-20T10:05:00Z' },
    { id: 'new-hal', agent_slug: 'hal', title: 'cw-new-thread', opening: 'Newer question', created_at: '2026-09-24T10:00:00Z',
      last_activity_at: '2026-09-24T10:05:00Z' },
    { id: 'echo-1', agent_slug: 'echo', title: 'cw-not-thread', opening: 'Not this agent', created_at: '2026-09-25T10:00:00Z',
      last_activity_at: '2026-09-25T10:05:00Z' },
  ]

  // The fixtures are dated; the start screen offers only the last week. Only
  // Date is faked, so the tests' own waits still run on real timers.
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-09-26T12:00:00Z'))
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  function withHistory() {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url: String(url), init })
        const u = String(url)
        if (u.includes('/api/embed/agents')) {
          return { ok: true, status: 200, json: async () => AGENTS } as Response
        }
        if (u.includes('/api/canopy-sessions/?') && (!init?.method || init.method === 'GET')) {
          return { ok: true, status: 200, json: async () => EARLIER } as Response
        }
        // A row is read as the visitor before it opens (the same check as the
        // page's openSession), so the detail of a listed chat is served.
        const row = EARLIER.find((r) => u.endsWith(`/api/canopy-sessions/${r.id}`))
        if (row && (!init?.method || init.method === 'GET')) {
          return { ok: true, status: 200, json: async () => row } as Response
        }
        return { ok: true, status: 200, json: async () => ({ id: 'sess-1' }) } as Response
      }),
    )
  }

  const hal = () =>
    fakeLink({ waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }) })

  it('lists only THIS agent’s earlier chats, newest first', async () => {
    withHistory()
    render(<EmbedApp link={hal()} app="connect-labs" />)

    const newer = await screen.findByText('Newer question')
    const older = screen.getByText('Older question')

    expect(screen.queryByText('Not this agent')).toBeNull()
    expect(newer.compareDocumentPosition(older) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    // Each row names the conversation it opens, so two "Private conversation" rows
    // can be told apart by a script.
    expect(newer.closest('button')?.getAttribute('data-session-id')).toBe('new-hal')
  })

  it('reopens an earlier chat without creating a new one, and names the agent', async () => {
    withHistory()
    render(<EmbedApp link={hal()} app="connect-labs" />)

    fireEvent.click(await screen.findByText('Newer question'))

    await waitFor(() => expect(screen.getByLabelText('All conversations')).toBeTruthy())
    expect(created()).toBeUndefined()
    expect(screen.getByText('Hal')).toBeTruthy()
    expect(screen.queryByText('Canopy')).toBeNull()
  })

  it('goes back to the list from a conversation', async () => {
    withHistory()
    render(<EmbedApp link={hal()} app="connect-labs" />)
    fireEvent.click(await screen.findByText('Newer question'))

    fireEvent.click(await screen.findByLabelText('All conversations'))

    expect(await screen.findByText('Older question')).toBeTruthy()
  })

  it('names an earlier chat by what was asked and when, never by canopy’s title', async () => {
    withHistory()
    render(<EmbedApp link={hal()} app="connect-labs" />)

    expect(await screen.findByText('Newer question')).toBeTruthy()
    expect(screen.queryByText(/-thread$/)).toBeNull()
    expect(screen.getAllByText(/Sep 2\d/).length).toBeGreaterThan(0)
  })

  it('leaves out a chat with nothing asked in it', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url: String(url), init })
        const u = String(url)
        if (u.includes('/api/embed/agents')) {
          return { ok: true, status: 200, json: async () => AGENTS } as Response
        }
        if (u.includes('/api/canopy-sessions/?')) {
          return {
            ok: true, status: 200,
            json: async () => [
              ...EARLIER,
              { id: 'empty-hal', agent_slug: 'hal', title: '', opening: '', created_at: '2026-09-25T11:00:00Z' },
            ],
          } as Response
        }
        return { ok: true, status: 200, json: async () => ({ id: 'sess-1' }) } as Response
      }),
    )
    render(<EmbedApp link={hal()} app="connect-labs" />)

    expect(await screen.findByText('Newer question')).toBeTruthy()
    expect(screen.queryByText('Conversation')).toBeNull()
  })

  it('asks only for conversations nobody put away', async () => {
    withHistory()
    render(<EmbedApp link={hal()} app="connect-labs" />)
    await screen.findByText('Newer question')

    const list = calls.find((c) => c.url.includes('/api/canopy-sessions/?'))
    expect(list?.url).toContain('state=active')
  })

  it('offers only the last week', async () => {
    vi.setSystemTime(new Date('2026-09-30T12:00:00Z'))
    withHistory()
    render(<EmbedApp link={hal()} app="connect-labs" />)

    expect(await screen.findByText('Newer question')).toBeTruthy()
    expect(screen.queryByText('Older question')).toBeNull()
  })

  it('× archives an earlier chat and takes it off the list', async () => {
    withHistory()
    render(<EmbedApp link={hal()} app="connect-labs" />)
    await screen.findByText('Newer question')

    fireEvent.click(screen.getAllByRole('button', { name: 'Remove from this list' })[0])

    await waitFor(() => expect(screen.queryByText('Newer question')).toBeNull())
    expect(screen.getByText('Older question')).toBeTruthy()
    const archive = calls.find((c) => c.url.endsWith('/api/canopy-sessions/new-hal/archive'))
    expect(archive?.init?.method).toBe('POST')
    expect(created()).toBeUndefined()
  })

  it('starts a new session from inside a conversation, in words not a chevron', async () => {
    withHistory()
    render(<EmbedApp link={hal()} app="connect-labs" />)
    fireEvent.click(await screen.findByText('Newer question'))

    fireEvent.click(await screen.findByRole('button', { name: 'New session' }))

    expect(await screen.findByText(/Ask Hal something new below/)).toBeTruthy()
    expect(created()).toBeUndefined()
  })
})

describe('agent memory in the conversation header', () => {
  const MEMORY = {
    session_id: 'sess-1',
    record: { available: true, default: true, override: null, effective: true, granted: true },
    use: { available: true, default: false, override: null, effective: false },
  }

  function serve(personStatus: number, session: Record<string, unknown> = { id: 'sess-1' }) {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url: String(url), init })
        const path = String(url)
        if (/\/canopy-sessions\/sess-1$/.test(path) && (!init?.method || init.method === 'GET')) {
          return { ok: true, status: 200, json: async () => session } as Response
        }
        if (path.includes('/api/embed/agents')) {
          return { ok: true, status: 200, json: async () => AGENTS } as Response
        }
        if (path.includes('/api/people/me/sessions/')) {
          return personStatus === 200
            ? ({ ok: true, status: 200, json: async () => MEMORY } as Response)
            : ({ ok: false, status: personStatus, json: async () => ({}) } as Response)
        }
        if (path.includes('/api/embed/sessions/')) {
          return {
            ok: true,
            status: 200,
            json: async () => ({ ...MEMORY, manage_path: '/w/connect/sessions/sess-1' }),
          } as Response
        }
        return { ok: true, status: 200, json: async () => ({ id: 'sess-1' }) } as Response
      }),
    )
  }

  const open = () =>
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'hal', actions: [] }) })}
        app="canopy-web"
      />,
    )

  it("canopy's own widget gets the real toggles", async () => {
    serve(200)
    open()
    await say()
    fireEvent.click(await screen.findByRole('button', { name: /Learn on, Use off/ }))
    expect(screen.getByRole('switch', { name: /Learn from me/ })).toBeTruthy()
    expect(screen.getByRole('switch', { name: /Use my memory/ }).getAttribute('aria-checked')).toBe('false')
    expect(screen.queryByText('Change in canopy')).toBeNull()
  })

  it('the memory popover opens inside the narrow panel, never off its left edge', async () => {
    serve(200)
    open()
    await say()
    fireEvent.click(await screen.findByRole('button', { name: /Learn on, Use off/ }))
    const dialog = screen.getByRole('dialog', { name: 'Your memory in this conversation' })
    await waitFor(() => expect(dialog.style.position).toBe('fixed'))
    expect(parseFloat(dialog.style.left)).toBeGreaterThanOrEqual(8)
    expect(parseFloat(dialog.style.left) + parseFloat(dialog.style.width)).toBeLessThanOrEqual(window.innerWidth - 8)
  })

  it('a private (sensitive) conversation offers no memory switches, and says it is private', async () => {
    serve(200, { id: 'sess-1', sensitive: true, sealed_key: null })
    open()
    await say()
    // One line says it; the sentences behind it are a click away.
    const facts = await screen.findByRole('button', { name: /^Private/ })
    await waitFor(() => expect(calls.some((c) => /\/canopy-sessions\/sess-1$/.test(c.url))).toBe(true))
    expect(screen.queryByRole('button', { name: /Learn on/ })).toBeNull()
    // Nothing sealed has arrived: no unlock banner on a fresh conversation.
    expect(screen.queryByTestId('sealed-banner')).toBeNull()
    expect(screen.queryByTestId('sensitive-details')).toBeNull()
    fireEvent.click(facts)
    expect(screen.getByTestId('sensitive-details').textContent).toMatch(
      /^Private — only the people in this conversation can read it\..*Memory is off in private conversations/)
  })

  it('a site acting for the person shows the state read-only, with a link to change it', async () => {
    serve(403)
    open()
    await say()
    fireEvent.click(await screen.findByRole('button', { name: /Learn on, Use off/ }))
    expect(screen.getByText('Change in canopy')).toBeTruthy()
    expect(screen.queryByRole('switch')).toBeNull()
    expect(calls.some((c) => c.url.includes('/api/embed/sessions/sess-1/agent-memory'))).toBe(true)
  })

  it('not the visitor\'s session: nothing is shown', async () => {
    serve(404)
    open()
    await say()
    await waitFor(() => expect(calls.some((c) => c.url.includes('/api/people/me/sessions/'))).toBe(true))
    expect(screen.queryByText(/Learn/)).toBeNull()
    expect(calls.some((c) => c.url.includes('/api/embed/sessions/'))).toBe(false)
  })
})

describe('starting a conversation, and the visitor\'s vault key', () => {
  // The panel offers a key pair made in this frame with every new chat, wrapped to the
  // visitor's vault key's PUBLIC half — so starting never asks for a passkey, private
  // or not. A key pinned here is used; one never seen here is trusted on first use
  // (pinned as unconfirmed, checked at the first unlock); a CHANGED one stops the
  // start. Whatever stops a start, what was typed stays, and the reason shows.
  let store: Map<string, string>
  beforeEach(() => {
    store = new Map<string, string>()
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, v),
      removeItem: (k: string) => void store.delete(k),
    })
  })

  type Pair = Awaited<ReturnType<typeof import('@/vault/zk').generateKeyPair>>

  /** canopy's answers: `named` is the vault key it says is the visitor's. */
  async function vaultServer(opts: { named: Pair | null; createFails?: boolean }) {
    const { jkt } = await import('@/vault/zk')
    const thumb = opts.named ? await jkt(opts.named.publicJwk) : ''
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url: String(url), init })
        const u = String(url)
        if (u.includes('/api/embed/agents')) return { ok: true, status: 200, json: async () => AGENTS } as Response
        if (u.endsWith('/my-vault-key')) {
          if (!opts.named) return { ok: false, status: 404, json: async () => ({ detail: 'you have no vault key' }) } as Response
          return {
            ok: true, status: 200,
            json: async () => ({
              user_id: '7', public_jwk: opts.named!.publicJwk, jkt: thumb,
              keyset: { user_id: '7', prf_input: 'AAAA', public_jwk: opts.named!.publicJwk,
                        seals: [{ alg: 'prf', cred: 'Y3JlZA' }] },
            }),
          } as Response
        }
        if (init?.method === 'POST' && /canopy-sessions\/$/.test(u) && opts.createFails) {
          return { ok: false, status: 403, json: async () => ({ detail: 'refused by canopy' }) } as Response
        }
        return { ok: true, status: 200, json: async () => ({ id: 'sess-1' }) } as Response
      }),
    )
    return thumb
  }

  const renderPanel = () =>
    render(<EmbedApp link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'echo', actions: [] }) })} app="canopy-web" />)

  const boxValue = () => (screen.getByPlaceholderText(/^Type a message/) as HTMLTextAreaElement).value
  const offered = () => JSON.parse(String(created()!.init!.body)).conversation_key
  const noPasskey = () => {
    const get = vi.fn(async () => { throw new Error('a passkey was asked for') })
    vi.stubGlobal('navigator', { ...navigator, credentials: { get } })
    return get
  }

  it('keeps the text, and says why, when canopy refuses to start it', async () => {
    const { generateKeyPair } = await import('@/vault/zk')
    await vaultServer({ named: await generateKeyPair(), createFails: true })
    renderPanel()
    await say('hello')
    await waitFor(() => expect(screen.getByTestId('sendbox-banner').textContent).toMatch(/refused by canopy/), { timeout: 4000 })
    // Put back by SendBox's effect, which runs just after the render that shows the reason.
    await waitFor(() => expect(boxValue()).toBe('hello'))
  })

  it('with no key pinned in this frame, asks for no passkey and starts with a key made here, trusted on first use', async () => {
    const { generateKeyPair } = await import('@/vault/zk')
    const get = noPasskey()
    const thumb = await vaultServer({ named: await generateKeyPair() })
    renderPanel()
    await say('hello')
    await waitFor(() => expect(created()).toBeDefined())
    expect(offered()).toMatchObject({ recipient_jkt: thumb })
    expect(get).not.toHaveBeenCalled()
    expect(screen.queryByTestId('vault-unlock')).toBeNull()
    const pin = JSON.parse(store.get('canopy-vault/v1/pins')!)['7']
    expect(pin).toMatchObject({ jkt: thumb, unconfirmed: true, conversations: [offered().conversation] })
  })

  it('starts when this frame cannot keep anything (storage blocked)', async () => {
    const { generateKeyPair } = await import('@/vault/zk')
    vi.stubGlobal('localStorage', {
      getItem: () => { throw new Error('blocked') },
      setItem: () => { throw new Error('blocked') },
      removeItem: () => { throw new Error('blocked') },
    })
    await vaultServer({ named: await generateKeyPair() })
    renderPanel()
    await say('hello')
    await waitFor(() => expect(created()).toBeDefined())
    expect(offered()).toBeTruthy()
  })

  it('offers a key made here, silently, when the visitor\'s key is pinned in this frame', async () => {
    const { generateKeyPair } = await import('@/vault/zk')
    const { pinPerson } = await import('@/vault/trust')
    const get = noPasskey()
    pinPerson('7', await vaultServer({ named: await generateKeyPair() }), '')
    renderPanel()
    await say('hello')
    await waitFor(() => expect(created()).toBeDefined())
    expect(offered()).toMatchObject({ recipient_jkt: expect.any(String) })
    expect(get).not.toHaveBeenCalled()
  })

  it('a visitor with no vault key starts with none', async () => {
    await vaultServer({ named: null })
    renderPanel()
    await say('hello')
    await waitFor(() => expect(created()).toBeDefined())
    expect(offered()).toBeUndefined()
  })

  it('starts, when the visitor replaced their key since this frame last saw it', async () => {
    const { generateKeyPair, jkt } = await import('@/vault/zk')
    const { pinPerson } = await import('@/vault/trust')
    const old = await generateKeyPair()
    pinPerson('7', await jkt(old.publicJwk), '')
    await vaultServer({ named: await generateKeyPair() })
    renderPanel()
    await say('hello')
    await waitFor(() => expect(created()).toBeDefined())
    expect(offered()).toBeDefined()
  })

  it('stops, keeps the text and says why, when an unlock here proved the named key is not theirs', async () => {
    const { generateKeyPair, jkt } = await import('@/vault/zk')
    const { rememberSelf, trustSelfOnFirstUse } = await import('@/vault/trust')
    const mine = await generateKeyPair()
    const named = await generateKeyPair()
    trustSelfOnFirstUse('7', await jkt(named.publicJwk), 'chat-earlier')
    await rememberSelf('7', mine.publicJwk, mine.scalar)
    await vaultServer({ named })
    renderPanel()
    await say('hello')
    await waitFor(() => expect(screen.getByTestId('sendbox-banner').textContent).toMatch(/already found is not yours/), { timeout: 4000 })
    // Put back by SendBox's effect, which runs just after the render that shows the reason.
    await waitFor(() => expect(boxValue()).toBe('hello'))
    expect(created()).toBeUndefined()
  })
})

describe('the default agent, and switching', () => {
  type Row = (typeof AGENTS)[number] & { default?: boolean; preferred?: boolean }
  function serving(agents: Row[]) {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url: String(url), init })
        if (String(url).includes('/api/embed/agents')) {
          return { ok: true, status: 200, json: async () => agents } as Response
        }
        if (String(url).includes('/api/embed/default-agent')) {
          return { ok: true, status: 200, json: async () => ({ agent: 'echo' }) } as Response
        }
        return { ok: true, status: 200, json: async () => ({}) } as Response
      }),
    )
  }

  it("opens on canopy's default, over the agent the host named", async () => {
    serving([AGENTS[0], { ...AGENTS[1], default: true }])
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 't', agent: 'echo', actions: [] }) })}
        app="connect-labs"
      />,
    )
    expect((await screen.findByRole('button', { name: 'Switch agent' })).textContent).toBe('Hal ▾')
  })

  it('switches back to the picker from the header', async () => {
    serving([{ ...AGENTS[0], default: true }, AGENTS[1]])
    render(<EmbedApp link={fakeLink()} app="connect-labs" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Switch agent' }))
    expect(await screen.findByText('Who would you like to ask?')).toBeTruthy()
    fireEvent.click(screen.getByText('Hal'))
    expect((await screen.findByRole('button', { name: 'Switch agent' })).textContent).toBe('Hal ▾')
  })

  it("makes the open agent the visitor's default", async () => {
    serving([{ ...AGENTS[0], default: true }, AGENTS[1]])
    render(<EmbedApp link={fakeLink()} app="connect-labs" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Make this my default' }))
    await waitFor(() => expect(calls.some((c) => c.url.includes('/api/embed/default-agent'))).toBe(true))
    const put = calls.find((c) => c.url.includes('/api/embed/default-agent'))!
    expect(put.init?.method).toBe('PUT')
    expect(JSON.parse(String(put.init!.body))).toEqual({ agent: 'echo' })
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Make this my default' })).toBeNull())
  })

  it('offers neither when only one agent is on offer', async () => {
    serving([AGENTS[0]])
    render(<EmbedApp link={fakeLink()} app="connect-labs" />)
    await screen.findByPlaceholderText(/^Type a message/)
    expect(screen.queryByRole('button', { name: 'Switch agent' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Make this my default' })).toBeNull()
  })

  it('does not offer to make it the default when it already is', async () => {
    serving([{ ...AGENTS[0], default: true, preferred: true }, AGENTS[1]])
    render(<EmbedApp link={fakeLink()} app="connect-labs" />)
    await screen.findByRole('button', { name: 'Switch agent' })
    expect(screen.queryByRole('button', { name: 'Make this my default' })).toBeNull()
  })
})

describe('the act-as-you permission', () => {
  function grantingWorld() {
    const asked: boolean[] = []
    const requestToken = vi.fn(async (options?: { grant?: boolean }) => {
      asked.push(options?.grant === true)
      return { token: options?.grant ? 'granted' : 'plain', expiresAt: '' }
    })
    let stopped = false
    let confirmed = false
    let requested = false
    const grantBody = () => ({
      id: 7, site: 'connect-labs', agent: '', agent_name: '', scope: 'marketplace:read',
      granted_at: '2026-10-26T15:12:00Z', expires_at: '2026-10-26T15:42:00Z', confirmed, requested,
      requested_reason: requested ? 'close the 3 sessions you picked' : '' })
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url: String(url), init })
        const auth = String((init?.headers as Record<string, string> | undefined)?.Authorization ?? '')
        if (String(url).includes('/api/embed/agents')) {
          return { ok: true, status: 200, json: async () => AGENTS } as Response
        }
        if (String(url).endsWith('/api/embed/host-grant/confirm/begin')) {
          return { ok: true, status: 200, json: async () => ({ options: { challenge: 'AAAA' } }) } as Response
        }
        if (String(url).endsWith('/api/embed/host-grant/confirm/finish')) {
          confirmed = true
          return { ok: true, status: 200, json: async () => ({ grant: grantBody() }) } as Response
        }
        if (String(url).endsWith('/api/embed/host-grant')) {
          if (init?.method === 'DELETE') stopped = true
          const live = auth.endsWith('granted') && !stopped && init?.method !== 'DELETE'
          return { ok: true, status: 200, json: async () => ({ grant: live ? grantBody() : null }) } as Response
        }
        return { ok: true, status: 200, json: async () => ({ id: 'sess-1' }) } as Response
      }),
    )
    const get = vi.fn(async () => ({
      id: 'cred', rawId: new Uint8Array([1]).buffer, type: 'public-key',
      response: { clientDataJSON: new Uint8Array([2]).buffer, authenticatorData: new Uint8Array([3]).buffer,
                  signature: new Uint8Array([4]).buffer },
      getClientExtensionResults: () => ({}),
    }))
    Object.defineProperty(navigator, 'credentials', { value: { get }, configurable: true })
    return { asked, requestToken, get, confirmElsewhere: () => { confirmed = true },
             // The agent's turn tried to act as the person (canopy's `host_grants.ask`).
             // and canopy pushed it down the conversation's socket.
             // Only once the conversation is open (the chat shows the message that started the
             // turn): before that there is no socket for canopy to push down.
             agentAsks: async () => {
               await screen.findByText('what am I looking at?')
               requested = true
               act(() => socketOpts.onUnknownEvent?.({ event: 'host_grant.requested', data: { grant_id: 7 } }))
             } }
  }

  function renderGranting(requestToken: ReturnType<typeof grantingWorld>['requestToken']) {
    render(
      <EmbedApp
        link={fakeLink({ waitForInit: async () => ({ token: 'tok', agent: 'hal', actions: [] }), requestToken })}
        app="connect-labs"
      />,
    )
  }

  it('is never asked for on load; a send goes at once, and the passkey is asked for only when the turn needs it', async () => {
    const { asked, requestToken, get, agentAsks } = grantingWorld()
    renderGranting(requestToken)
    await screen.findByPlaceholderText(/^Type a message/)
    expect(asked).not.toContain(true)
    expect(calls.some((c) => c.url.endsWith('/host-grant'))).toBe(false)

    await say('what am I looking at?')
    // The message goes without waiting, on the token that carries the grant.
    await waitFor(() => expect(created()).toBeDefined())
    expect(asked).toContain(true)
    expect(String((created()?.init?.headers as Record<string, string>).Authorization)).toBe('Bearer granted')
    // Most turns never act as the person: no prompt until one does.
    expect(screen.queryByTestId('page-grant-confirm')).toBeNull()

    await agentAsks()
    // Pushed, not polled: the prompt opens on the socket's frame, with the agent's reason.
    const prompt = await screen.findByTestId('page-grant-confirm')
    expect(prompt.textContent).toMatch(/Hal needs your permission to interact with this page and data on Connect Labs/)
    expect(screen.getByTestId('page-grant-reason').textContent).toBe('To close the 3 sessions you picked')
    expect(prompt.textContent).toMatch(/For 30 minutes/)
    expect(screen.queryByTestId('page-grant-line')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Confirm with passkey' }))
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1))

    const line = await screen.findByTestId('page-grant-line')
    expect(line.textContent).toMatch(/^Hal has your permission until .*·Stop$/)
    expect(screen.queryByTestId('page-grant-confirm')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Stop' }))
    await waitFor(() => expect(screen.queryByTestId('page-grant-line')).toBeNull())
    expect(calls.some((c) => c.url.endsWith('/api/embed/host-grant') && c.init?.method === 'DELETE')).toBe(true)
  })

  it('"Not now" stops the permission', async () => {
    const { requestToken, get, agentAsks } = grantingWorld()
    renderGranting(requestToken)
    await screen.findByPlaceholderText(/^Type a message/)
    await say('what am I looking at?')
    await waitFor(() => expect(created()).toBeDefined())
    await agentAsks()
    await screen.findByTestId('page-grant-confirm')

    fireEvent.click(screen.getByRole('button', { name: 'Not now' }))
    // The prompt goes once canopy has taken the permission back, not as the click lands.
    await waitFor(() => expect(screen.queryByTestId('page-grant-confirm')).toBeNull())
    expect(calls.some((c) => c.url.endsWith('/api/embed/host-grant') && c.init?.method === 'DELETE')).toBe(true)
    expect(get).not.toHaveBeenCalled()
    expect(screen.queryByTestId('page-grant-line')).toBeNull()
  })

  it('in the Runner app, confirms in the browser and the panel follows it', async () => {
    const { requestToken, get, confirmElsewhere, agentAsks } = grantingWorld()
    const ua = Object.getOwnPropertyDescriptor(Navigator.prototype, 'userAgent')
    Object.defineProperty(navigator, 'userAgent', { value: 'Mozilla/5.0 AppleWebKit/605.1.15 CanopyRunner/2.0', configurable: true })
    const winOpen = vi.fn()
    vi.stubGlobal('open', winOpen)
    try {
      renderGranting(requestToken)
      await screen.findByPlaceholderText(/^Type a message/)
      await say('what am I looking at?')
      await waitFor(() => expect(created()).toBeDefined())
      await agentAsks()
      await screen.findByTestId('page-grant-confirm')

      fireEvent.click(screen.getByRole('button', { name: 'Confirm in your browser' }))
      expect(winOpen).toHaveBeenCalledWith(`${window.location.origin}/confirm/page-permission/7`, '_blank', 'noopener')
      expect(get).not.toHaveBeenCalled()
      expect(await screen.findByTestId('page-grant-in-browser')).toBeTruthy()

      confirmElsewhere()
      window.dispatchEvent(new Event('focus'))
      await waitFor(() => expect(screen.queryByTestId('page-grant-confirm')).toBeNull())
      expect(await screen.findByTestId('page-grant-line')).toBeTruthy()
    } finally {
      delete (navigator as { userAgent?: string }).userAgent
      if (ua) Object.defineProperty(Navigator.prototype, 'userAgent', ua)
    }
  })

  it('after a failed passkey, offers to confirm in the browser instead', async () => {
    const { requestToken, get, agentAsks } = grantingWorld()
    get.mockRejectedValueOnce(Object.assign(new Error('nope'), { name: 'SecurityError' }))
    const winOpen = vi.fn()
    vi.stubGlobal('open', winOpen)
    renderGranting(requestToken)
    await screen.findByPlaceholderText(/^Type a message/)
    await say('what am I looking at?')
    await waitFor(() => expect(created()).toBeDefined())
    await agentAsks()
    await screen.findByTestId('page-grant-confirm')
    fireEvent.click(screen.getByRole('button', { name: 'Confirm with passkey' }))
    fireEvent.click(await screen.findByTestId('page-grant-try-browser'))
    expect(winOpen).toHaveBeenCalledWith(`${window.location.origin}/confirm/page-permission/7`, '_blank', 'noopener')
  })
})
