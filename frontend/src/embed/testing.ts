/** What the embedded panel's tests share. Only tests import this. */
import type { ActionSpec, HostInit, HostLink } from './hostLink'

/** A host page that answers everything and asks for nothing. */
export function fakeLink({ init, ...overrides }: Partial<HostLink> & { init?: Partial<HostInit> } = {}): HostLink {
  return {
    waitForInit: async () => ({ token: 'tok', actions: [], ...init }),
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

/** One request the frame made. */
export type Call = { url: string; init?: RequestInit }

/** The Authorization header a request carried. */
export const bearer = (c?: Call) => (c?.init?.headers as Record<string, string> | undefined)?.Authorization
