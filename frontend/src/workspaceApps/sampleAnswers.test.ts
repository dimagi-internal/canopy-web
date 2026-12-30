import { describe, expect, it, vi } from 'vitest'
import { CallQueue, ConnectionCalls, NEEDS_CLICK, type ConnectionClient } from '@/dynamicViews/connectionCalls'
import { SampleTasks, sampleConnections, type AppSamples } from './sampleAnswers'

const DECLARED = [{
  provider: 'salesforce', as: 'viewer', reads: [{ method: 'GET', path: 'query' }], writes: [{ method: 'PATCH', path: 'sobjects/Contact/*' }],
}]
const SAMPLES: AppSamples = {
  connections: [
    { provider: 'salesforce', method: 'GET', path: 'query', query: { q: '*FROM Contact*' }, answer: { status: 200, body: { records: [{ Name: 'Made Up' }] } } },
    { provider: 'salesforce', method: 'GET', path: 'query', query: { q: '*FROM Lead (x)*' }, refuse: 'You can’t read leads.' },
    { provider: 'salesforce', method: 'PATCH', path: 'sobjects/Contact/*', contains: 'Ann', answer: { status: 204 } },
  ],
}

function screen(clicked: boolean) {
  const real: ConnectionClient = { request: vi.fn(), openOperation: vi.fn() }
  const credentialFor = vi.fn()
  const calls = new ConnectionCalls(real, () => ({
    surface: { kind: 'app', workspace: 'w', key: 'a' }, declared: DECLARED, canConnect: true, draft: true, samples: sampleConnections(SAMPLES),
  }), { isActive: () => clicked, queue: new CallQueue(), credentials: { credentialFor } })
  const untouched = () => {
    expect(real.request).not.toHaveBeenCalled()
    expect(real.openOperation).not.toHaveBeenCalled()
    expect(credentialFor).not.toHaveBeenCalled()
  }
  return { calls, untouched }
}
const query = (q: string) => ({ provider: 'salesforce', method: 'GET', path: 'query', query: { q } })
const patch = (body: unknown) => ({ provider: 'salesforce', method: 'PATCH', path: 'sobjects/Contact/003', body })

describe("a test copy's connections", () => {
  it('answers from the declared samples, and asks nothing real', async () => {
    const { calls, untouched } = screen(true)
    expect(await calls.handle(query('SELECT Name\nFROM Contact LIMIT 1'))).toEqual({ status: 200, body: { records: [{ Name: 'Made Up' }] } })
    await expect(calls.handle(query('SELECT Id FROM Lead (x)'))).rejects.toThrow('You can’t read leads.')
    await expect(calls.handle(query('SELECT Id FROM Account'))).rejects.toThrow('no made-up answer for GET query')
    expect(await calls.handle(patch({ FirstName: 'Ann' }))).toEqual({ status: 204 })
    await expect(calls.handle(patch({ FirstName: 'Bo' }))).rejects.toThrow('Add one to "samples"')
    untouched()
  })

  it('keeps the live rules: a write needs a click, and an undeclared call is refused', async () => {
    const { calls, untouched } = screen(false)
    await expect(calls.handle(patch({ FirstName: 'Ann' }))).rejects.toThrow(NEEDS_CLICK)
    await expect(calls.handle({ provider: 'salesforce', method: 'GET', path: 'limits' })).rejects.toThrow("didn't declare")
    untouched()
  })
})

it("a test copy's tasks are all read a page at a time, however many share a day or have none", async () => {
  const rows = Array.from({ length: 450 }, (_, i) => ({ key: `S-${i}`, title: 't', status: 'todo', due: i % 2 ? '2026-01-01' : null }))
  const t = new SampleTasks(rows)
  const seen: string[] = []
  for (let after: string | null = ''; after !== null;) {
    const page = await t.run({ op: 'tasks_query', filters: { limit: 200, after } }, { actions: {} }, [], 'Me') as { key: string }[] & { more: boolean; next: string | null }
    seen.push(...page.map((r) => r.key))
    expect(page.more).toBe(page.next !== null)
    after = page.next
  }
  expect(seen).toHaveLength(450)
  expect(new Set(seen).size).toBe(450)
  expect(seen.slice(0, 2).concat(seen.slice(-1))).toEqual(['S-1', 'S-3', 'S-448'])
})

describe("a test copy's tasks", () => {
  const declared = { read: 'member', actions: {
    add: { role: 'member', do: 'create', fields: ['title', 'due'] }, finish: { role: 'member', do: 'done', fields: [] },
    say: { role: 'member', do: 'comment', fields: [] }, edit: { role: 'admin', do: 'patch', fields: ['due'] },
    again: { role: 'member', do: 'reopen', fields: [] }, week: { role: 'member', do: 'spawn', fields: [] },
  } }
  const open = () => new SampleTasks([{ key: 'S-1', title: 'Late', status: 'todo', due: '2026-02-01' }, { key: 'S-2', title: 'Soon', status: 'done', due: '2026-01-01' }])
  const keys = (rows: unknown) => (rows as { key: string }[]).map((r) => r.key)

  it('are read and changed in memory, by the rules the app declares', async () => {
    const t = open()
    const run = (op: Parameters<SampleTasks['run']>[0], roles = ['member']) => t.run(op, declared, roles, 'Me')
    expect(keys(await run({ op: 'tasks_query' }))).toEqual(['S-2', 'S-1'])
    expect(await run({ op: 'tasks_query', filters: { limit: 1 } })).toMatchObject({ length: 1, more: true })
    const first = await run({ op: 'tasks_query', filters: { limit: 1 } }) as { next: string }
    expect(keys(await run({ op: 'tasks_query', filters: { limit: 1, after: first.next } }))).toEqual(['S-1'])
    await expect(run({ op: 'tasks_query', filters: { after: 'x' } })).rejects.toThrow('unchanged')
    expect(keys(await run({ op: 'tasks_query', filters: { status: 'todo', due_after: '2026-01-15' } }))).toEqual(['S-1'])
    expect(await run({ op: 'tasks_act', name: 'finish', key: 's-1' })).toMatchObject({ status: 'done', done_by: { name: 'Me' } })
    expect(await run({ op: 'tasks_act', name: 'say', key: 'S-1', input: { body: 'ok' } })).toMatchObject({ comments: [{ body: 'ok', by: 'Me' }] })
    expect(await run({ op: 'tasks_act', name: 'add', input: { title: 'New' } })).toMatchObject({ title: 'New', status: 'todo', labels: [] })
    expect(keys(await run({ op: 'tasks_query' }))).toHaveLength(3)
    await expect(run({ op: 'tasks_act', name: 'add', input: { title: 'x', status: 'done' } })).rejects.toThrow('does not take: status')
    await expect(run({ op: 'tasks_act', name: 'edit', key: 'S-1', input: {} })).rejects.toThrow("needs the 'admin' role")
    await expect(run({ op: 'tasks_act', name: 'finish', key: 'S-9' })).rejects.toThrow('no task S-9')
    await expect(t.run({ op: 'tasks_query' }, null, ['member'], 'Me')).rejects.toThrow('acts on no tasks')
  })

  it('have the category their status gives them, new and changed ones too', async () => {
    const t = open()
    const act = (name: string, key?: string, input = {}) => t.run({ op: 'tasks_act', name, key, input }, declared, ['member'], 'Me')
    const of = async (category: string) => keys(await t.run({ op: 'tasks_query', filters: { category } }, declared, ['member'], 'Me'))
    expect(await act('add', undefined, { title: 'New' })).toMatchObject({ category: 'unstarted' })
    expect([await of('unstarted'), await of('completed')]).toEqual([['S-1', 'SAMPLE-NEW-1'], ['S-2']])
    await act('finish', 'S-1')
    expect([await of('unstarted'), await of('completed,canceled')]).toEqual([['SAMPLE-NEW-1'], ['S-2', 'S-1']])
    await act('again', 'S-2')
    expect(await of('unstarted')).toEqual(['S-2', 'SAMPLE-NEW-1'])
  })

  it('copy what a live one copies when made from a recurring task', async () => {
    const t = new SampleTasks([{ key: 'R', title: 'Bins', status: 'todo', notes: 'Both', priority: 2, labels: ['home'], assignee: 'a@example.org', recurrence: { every: 'week' } }])
    expect(await t.run({ op: 'tasks_act', name: 'week', key: 'R', input: { due: '2026-03-02' } }, declared, ['member'], 'Me')).toMatchObject({
      title: 'Bins', notes: 'Both', priority: 2, labels: ['home'], assignee: 'a@example.org', due: '2026-03-02', template: 'R',
      status: 'todo', category: 'unstarted', recurrence: null,
    })
  })
})
