import { describe, expect, it, vi } from 'vitest'

const GET = vi.fn(async () => ({ data: [], error: undefined, response: new Response() }))
const POST = vi.fn(async () => ({
  data: { task: {}, action: {}, turn_ids: [] },
  error: undefined,
  response: new Response(),
}))
vi.mock('./client.v2', () => ({ apiV2: { GET, POST }, WORKSPACE_HEADER: 'X-Workspace' }))
const { actOnTask } = await import('./agents')
const { ApiError: AgentApiError } = await import('./problem')

describe('task client', () => {
  it('a failed act carries the HTTP status and detail (409 → the card refetches)', async () => {
    POST.mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'This ask is already closed.' },
      response: new Response(null, { status: 409 }),
    } as never)
    const err = await actOnTask('eva', 'T2', 'approve').catch((e: unknown) => e)
    expect(err).toBeInstanceOf(AgentApiError)
    expect(err).toMatchObject({ status: 409, detail: 'This ask is already closed.' })
  })
  it('a validation 422 (detail is a list) surfaces the first msg', async () => {
    POST.mockResolvedValueOnce({
      data: undefined,
      error: { detail: [{ loc: ['body', 'comment'], msg: 'A reply needs text.', type: 'value_error' }] },
      response: new Response(null, { status: 422 }),
    } as never)
    const err = await actOnTask('eva', 'T2', 'reply', '').catch((e: unknown) => e)
    expect(err).toMatchObject({ status: 422, detail: 'A reply needs text.' })
  })
})
