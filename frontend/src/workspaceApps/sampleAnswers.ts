/**
 * What a page on a TEST COPY is told where the live app would ask a connected account or the project's tasks: the
 * app's own made-up answers (its manifest's `samples`; the shape and the rules are `apps/workspace_apps/samples.py`).
 * Nothing here makes a request. A page's calls still pass `ConnectionCalls` first (what the app declared, the click a
 * write needs, its lease), so what works here is what the live page may do; this only stands in for the server.
 */
import { ConnectionRefusal, matches, type CallBody, type CallResult, type ConnectionClient } from '@/dynamicViews/connectionCalls'
import { asRows, type AppOp, type AppTaskFilters } from '@/dynamicViews/protocol'

export interface ConnectionSample {
  provider: string
  method: string
  path: string
  query?: Record<string, string>
  contains?: string
  answer?: CallResult
  refuse?: string
}
export type SampleTask = Record<string, unknown> & { key: string; title: string; status: string }
export interface AppSamples {
  connections?: ConnectionSample[]
  tasks?: SampleTask[]
}

/** `*` is any text, over the whole value. */
function fits(glob: string, value: unknown): boolean {
  const parts = glob.split('*').map((p) => p.replace(/[.+?^${}()|[\]\\]/g, '\\$&'))
  return new RegExp(`^${parts.join('[\\s\\S]*')}$`).test(Array.isArray(value) ? value.join(',') : String(value ?? ''))
}

function sampleFor(samples: readonly ConnectionSample[], provider: string, body: CallBody): ConnectionSample | undefined {
  return samples.find((s) => s.provider === provider && matches(s, body.method, body.path)
    && Object.entries(s.query ?? {}).every(([k, glob]) => fits(glob, body.query?.[k]))
    && (!s.contains || JSON.stringify(body.body ?? null).includes(s.contains)))
}

/** The connections a test copy has: the declared answers, and nothing behind them. */
export function sampleConnections(samples: AppSamples | null | undefined): ConnectionClient {
  return {
    async request(provider, body) {
      const s = sampleFor(samples?.connections ?? [], provider, body)
      if (!s) {
        throw new ConnectionRefusal(`This is a test copy, so nothing is asked of ${provider}, and the app declares no made-up answer `
          + `for ${body.method} ${body.path}. Add one to "samples" in its manifest.`)
      }
      if (s.refuse) throw new ConnectionRefusal(s.refuse)
      return structuredClone(s.answer ?? { status: 200 })
    },
    async openOperation() {
      const at = (seconds: number) => new Date(Date.now() + seconds * 1000).toISOString()
      return { operation_id: 'test-copy', expires_at: at(120), hard_limit_at: at(600), writes: [] }
    },
  }
}

type TaskOp = Extract<AppOp, { op: 'tasks_query' | 'tasks_act' }>
interface TaskActions { read?: string; actions?: Record<string, { role: string; do: string; fields: string[] }> }

/** What a live task's category is, by its status (`AgentTask.CATEGORY`): never set, always worked out. */
const CATEGORY: Record<string, string> = {
  suggested: 'triage', backlog: 'backlog', todo: 'unstarted', in_progress: 'started', done: 'completed', declined: 'canceled',
}

function categorised(t: SampleTask): SampleTask {
  t.category = CATEGORY[t.status] ?? t.category
  return t
}

/** One test copy's made-up tasks, in this tab's memory: a page's actions change these and nothing else. */
export class SampleTasks {
  private rows: SampleTask[]
  private made = 0

  constructor(rows: readonly SampleTask[]) {
    const at = new Date().toISOString()
    this.rows = structuredClone([...rows]).map((t) => categorised({
      notes: '', category: '', due: null, priority: 0, labels: [], assignee: null, recurrence: null, template: null,
      last_done: null, done_by: null, comments: [], url: '', created_at: at, updated_at: at, ...t,
    }))
  }

  async run(op: TaskOp, declared: TaskActions | null | undefined, roles: readonly string[], me: string): Promise<unknown> {
    if (!declared) throw new Error('this app acts on no tasks')
    if (op.op === 'tasks_query') {
      if (declared.read && !roles.includes(declared.read)) throw new Error(`reading this app's tasks needs the '${declared.read}' role`)
      const after = op.filters?.after
      const found = this.query(op.filters ?? {}).filter((t) => !after || this.place(t) > this.placeOf(after))
      const limit = Math.max(1, Math.min(op.filters?.limit ?? 100, 200))  // the most tasks one read returns
      const page = found.slice(0, limit)
      const more = found.length > limit
      return asRows(structuredClone(page), { more, next: more ? this.place(page[page.length - 1]) : null })
    }
    const spec = declared.actions?.[op.name]
    if (!spec) throw new Error(`no task action '${op.name}'`)
    if (!roles.includes(spec.role)) throw new Error(`'${op.name}' needs the '${spec.role}' role`)
    const input = op.input ?? {}
    const takes = spec.do === 'comment' ? ['body'] : spec.do === 'spawn' ? ['due'] : spec.fields
    const extra = Object.keys(input).filter((k) => !takes.includes(k))
    if (extra.length) throw new Error(`'${op.name}' does not take: ${extra.join(', ')}`)
    const now = new Date().toISOString()
    if (spec.do === 'create') return structuredClone(this.add(input, now))
    const t = this.rows.find((r) => r.key.toLowerCase() === String(op.key ?? '').trim().toLowerCase())
    if (!t) throw new Error(`no task ${op.key || '(none named)'} in this app`)
    if (spec.do === 'spawn') {
      const { title, notes, priority, labels, assignee } = t
      return structuredClone(Object.assign(this.add({ title, notes, priority, labels, due: input.due }, now, t.key), { assignee }))
    }
    if (spec.do === 'done') Object.assign(t, { status: 'done', done_by: { name: me, at: now }, last_done: now })
    else if (spec.do === 'reopen') Object.assign(t, { status: 'todo', done_by: null })
    else if (spec.do === 'comment') t.comments = [...(t.comments as unknown[]), { body: String(input.body ?? ''), by: me, at: now }].slice(-3)
    else this.set(t, input)
    t.updated_at = now
    return structuredClone(categorised(t))
  }

  private set(t: SampleTask, input: Record<string, unknown>) {
    const { assignee_email, ...fields } = input
    Object.assign(t, fields, assignee_email === undefined ? {} : { assignee: assignee_email || null })
  }

  private add(input: Record<string, unknown>, now: string, template: string | null = null): SampleTask {
    const title = String(input.title ?? '').trim()
    if (!title) throw new Error('title is required')
    const [t] = new SampleTasks([{ key: `SAMPLE-NEW-${++this.made}`, title, status: 'todo', template, created_at: now, updated_at: now }]).rows
    this.set(t, { ...input, title })
    this.rows.push(t)
    return t
  }

  /** Where a task is in a read, as text that sorts: its due date (none last), then when it was made. Rows are only ever
   *  added at the end, so a place holds while others come. */
  private place(t: SampleTask): string {
    return `${String(t.due ?? '') || '9999'}|${String(this.rows.indexOf(t)).padStart(9, '0')}`
  }

  private placeOf(after: string): string {
    if (!/^[^|]+\|\d{9}$/.test(after)) throw new Error('after must be the `next` of the page before, unchanged')
    return after
  }

  private query(f: AppTaskFilters): SampleTask[] {
    const some = (list: string | undefined, value: unknown) => !list || list.split(',').map((x) => x.trim()).includes(String(value ?? ''))
    const due = (t: SampleTask) => String(t.due ?? '')
    const q = (f.q ?? '').toLowerCase()
    return this.rows.filter((t) => some(f.status, t.status) && some(f.category, t.category)
      && (!f.template || t.template === f.template)
      && (!f.recurring || (f.recurring === 'true') === !!t.recurrence)
      && (!f.due_after || (due(t) !== '' && due(t) >= f.due_after)) && (!f.due_before || (due(t) !== '' && due(t) <= f.due_before))
      && (!q || `${t.title} ${String(t.notes)}`.toLowerCase().includes(q)))
      .map((t) => [this.place(t), t] as const).sort(([a], [b]) => (a < b ? -1 : 1)).map(([, t]) => t)
  }
}

const copies = new Map<string, SampleTasks>()

/** The tasks of one test copy, kept while this tab is open so a change survives moving between the app's pages. */
export function sampleTasks(copy: string, samples: AppSamples | null | undefined): SampleTasks {
  let tasks = copies.get(copy)
  if (!tasks) copies.set(copy, tasks = new SampleTasks(samples?.tasks ?? []))
  return tasks
}
