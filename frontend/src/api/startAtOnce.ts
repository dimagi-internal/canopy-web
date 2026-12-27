/**
 * Which of your agents may start work for another while you talk to them (`apps/approvals/live_yes.py`),
 * and stopping work a request of yours started.
 */
import { apiV2 } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'

export type StartAtOncePair = components['schemas']['StartAtOnceOut']

export async function listStartAtOnce(): Promise<StartAtOncePair[]> {
  const res = await apiV2.GET('/api/me/start-at-once/')
  return Array.from(unwrap(res, 'listStartAtOnce')) as StartAtOncePair[]
}

/** Turning a pair on asks for a passkey (the client's step-up); turning it off does not. */
export async function setStartAtOnce(pair: StartAtOncePair, on: boolean): Promise<StartAtOncePair> {
  const body = { from_agent: pair.from_agent, to_agent: pair.to_agent }
  const res = on
    ? await apiV2.POST('/api/me/start-at-once/', { body })
    : await apiV2.POST('/api/me/start-at-once/off', { body })
  return unwrap(res, 'setStartAtOnce') as StartAtOncePair
}

export async function stopWorkRequest(id: number): Promise<void> {
  const res = await apiV2.POST('/api/me/work-requests/{request_id}/stop', { params: { path: { request_id: id } } })
  unwrap(res, 'stopWorkRequest')
}
