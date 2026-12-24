import { useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'

import {
  addTarget,
  removeTarget,
  runTargetNow,
  setProjectLearningAudience,
  setTargetBudget,
  setTargetOperator,
  type BrainState,
  type BrainTarget,
  type BrainTargetBudgetIn,
} from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { relativeAge } from '@/lib/relativeAge'
import { Empty, messageOf, Section, Table } from './parts'

// Where each learner runs, on what schedule, by which agent and within what budget.

/** Where learners run: each target a workspace (with the ones below it) or a workspace project, on a schedule of its own
 *  (a normal canopy schedule on the operator that runs it, one of the learner's operators living there or above, listed
 *  beside its other schedules). Its owners and admins (or an
 *  ancestor's) add targets here, run one now (its schedule's own Run now) or take one away. A learner with no target
 *  does not run. */
export function Targets({ ws, state, reads, onChanged }: {
  ws: string; state: BrainState; reads: boolean; onChanged: () => void
}): JSX.Element {
  const aimable = state.learners.filter((l) => l.runnable)
  const [learner, setLearner] = useState(aimable[0]?.slug ?? '')
  const [where, setWhere] = useState(ws)
  const [project, setProject] = useState('')
  const [group, setGroup] = useState('')
  const [cron, setCron] = useState('0 6 * * *')
  const [tz, setTz] = useState('UTC')
  const [operator, setOperator] = useState('')
  const operatorsOf = (slug: string) => state.learners.find((l) => l.slug === slug)?.operators ?? []
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const act = async <T,>(what: () => Promise<T>, done: (r: T) => string, after: () => void) => {
    setBusy(true)
    setNote('')
    try {
      setNote(done(await what()))
      after()
    } catch (e) {
      setNote(messageOf(e, 'Could not do that'))
    } finally {
      setBusy(false)
    }
  }
  const targets: readonly BrainTarget[] = state.targets ?? []
  // The target whose budget form is open, by id (0: none).
  const [budgetFor, setBudgetFor] = useState(0)
  const editing = targets.find((t) => t.id === budgetFor)
  return (
    <Section
      title="Targets"
      note="Where each learner runs, on its own schedule. A learner with no target does not run; a run reads only its target's sessions that everyone in them agreed to."
    >
      {targets.length === 0 ? (
        <Empty>No learner is aimed here or below.</Empty>
      ) : (
        <Table>
          <thead>
            <Tr head="label">
              <Th>Learner</Th>
              <Th>Target</Th>
              <Th hideBelow="sm">Schedule</Th>
              <Th hideBelow="md">Operator</Th>
              <Th>Last run</Th>
              <Th hideBelow="md">Budget</Th>
              <Th srOnly>Manage</Th>
            </Tr>
          </thead>
          <tbody>
            {targets.map((t) => (
              <Tr key={t.id} rule="bottom-last">
                <Td>{t.learner}</Td>
                <Td>{t.label}{t.group && <span className="text-muted-foreground"> (learning group)</span>}
                  {t.project && (t.can_manage ? (
                    <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
                      <input type="checkbox" checked={t.people_only ?? false} disabled={busy}
                             onChange={(e) => {
                               const only = e.target.checked
                               void act(() => setProjectLearningAudience(ws, t.workspace, t.project ?? '', only),
                                        () => only ? `Only the people on ${t.project} see what is learned about it`
                                          : `Everyone who sees ${t.project} sees what is learned about it`, onChanged)
                             }} />
                      Only its people see what is learned
                    </label>
                  ) : t.people_only && <span className="block text-xs text-muted-foreground">Only its people see what is learned</span>)}
                </Td>
                <Td hideBelow="sm" tone="muted">
                  <span className="font-mono">{t.cron}</span> {t.timezone}{t.enabled ? '' : ' (paused)'}
                </Td>
                <Td hideBelow="md" tone="muted">
                  {t.can_manage && operatorsOf(t.learner).length > 1 ? (
                    <select aria-label={`Operator of ${t.label}`} value={t.agent} disabled={busy}
                            onChange={(e) => {
                              const to = e.target.value
                              void act(() => setTargetOperator(ws, t.id, to), () => `${to} now runs ${t.label}`,
                                       onChanged)
                            }}>
                      {[...new Set([t.agent, ...operatorsOf(t.learner)])].map((a) => <option key={a} value={a}>{a}</option>)}
                    </select>
                  ) : t.agent}
                </Td>
                <Td tone="muted">
                  {t.last_run ? `${t.last_run.state}, ${relativeAge(t.last_run.created_at, undefined, { seconds: false })}` : 'never'}
                </Td>
                <Td hideBelow="md" tone="muted">{t.budget && budgetLine(t.budget)}</Td>
                <Td>
                  {t.can_manage && (
                    <span className="flex flex-wrap items-center gap-1.5">
                      <Button size="sm" variant="ghost" disabled={busy}
                              onClick={() => setBudgetFor(budgetFor === t.id ? 0 : t.id)}>
                        Budget…
                      </Button>
                      <Button size="sm" variant="outline" disabled={busy}
                              title={reads ? undefined : 'Learning reads are off here; the server will say so'}
                              onClick={() => void act(() => runTargetNow(ws, t.id), (r) => `Run ${r.id} started`, onChanged)}>
                        Run now
                      </Button>
                      <Button size="sm" variant="ghost" disabled={busy}
                              onClick={() => void act(() => removeTarget(ws, t.id), () => `Took ${t.label} away`, onChanged)}>
                        Remove
                      </Button>
                    </span>
                  )}
                </Td>
              </Tr>
            ))}
          </tbody>
        </Table>
      )}
      {editing?.budget && (
        <BudgetForm key={editing.id} target={editing} busy={busy}
                    onSave={(body) => void act(() => setTargetBudget(ws, editing.id, body), () => 'Budget saved', () => {
                      setBudgetFor(0)
                      onChanged()
                    })} />
      )}
      {state.can_manage && aimable.length > 0 && (
        <form
          aria-label="Add a target"
          className="flex flex-wrap items-center gap-2 text-xs"
          onSubmit={(e) => {
            e.preventDefault()
            void act(() => addTarget(ws, { learner, workspace: where.trim(), project: project.trim(), cron: cron.trim(),
                                             timezone: tz.trim(), operator: operator.trim(),
                                             group: group.trim(), about_agent: '', about_person: '' }),
                                 () => 'Target added',
                     onChanged)
          }}
        >
          <select aria-label="Learner" value={learner} onChange={(e) => setLearner(e.target.value)}>
            {aimable.map((l) => <option key={l.slug} value={l.slug}>{l.slug}</option>)}
          </select>
          <input aria-label="Workspace" placeholder="workspace" value={where} onChange={(e) => setWhere(e.target.value)}
                 className="w-24" />
          <input aria-label="Project" placeholder="project (optional)" value={project}
                 onChange={(e) => setProject(e.target.value)} className="w-32" />
          <input aria-label="Learning group" placeholder="or group (optional)" value={group}
                 title="A learning group of that workspace: its runs read every project in it, to find what spans them"
                 onChange={(e) => setGroup(e.target.value)} className="w-32" />
          <input aria-label="Cron" value={cron} onChange={(e) => setCron(e.target.value)} className="w-24 font-mono" />
          <input aria-label="Time zone" value={tz} onChange={(e) => setTz(e.target.value)} className="w-32" />
          <input aria-label="Operator" placeholder="operator (optional)" value={operator}
                 onChange={(e) => setOperator(e.target.value)} className="w-32" />
          <Button size="sm" variant="outline" type="submit" disabled={busy || !learner}>Add target</Button>
        </form>
      )}
      {note && <p role="status" className="text-xs text-muted-foreground">{note}</p>}
    </Section>
  )
}

type TargetBudget = NonNullable<BrainTarget['budget']>

/** A target's budget and what it spent today (UTC), in one line. */
function budgetLine(b: TargetBudget): string {
  const tokens = b.max_tokens_per_day == null ? `${b.today.tokens} tokens` : `${b.today.tokens}/${b.max_tokens_per_day} tokens`
  const window = b.lookback_days ? ` from the last ${b.lookback_days} days` : ''
  return `≤${b.max_sources_per_run} sessions${window}, ≤${b.max_outputs_per_run} outputs a run · today ${b.today.runs}/${b.max_runs_per_day} runs, ` +
    `${b.today.outputs}/${b.max_outputs_per_day} outputs, ${tokens} · findings fade after ${b.fade_days ?? 21} days unseen ` +
    `(by type: ${windowsLine(b.fade_windows ?? {})}) · a dismissed one stays dismissed ${b.dismiss_cooldown_days ?? 60} days`
}

/** `{friction: 21, design: 90}` as "friction 21, design 90", shortest first. */
function windowsLine(w: Record<string, number>): string {
  const parts = Object.entries(w).sort((a, b) => a[1] - b[1] || a[0].localeCompare(b[0])).map(([k, d]) => `${k} ${d}`)
  return parts.length ? parts.join(', ') : 'none'
}

/** "design=120, friction=14" → {design: 120, friction: 14}; null when a part is not word=number. */
function parseWindows(text: string): Record<string, number> | null {
  const out: Record<string, number> = {}
  for (const part of text.split(',').map((p) => p.trim()).filter(Boolean)) {
    const m = /^([a-z0-9_]+)\s*[=:]\s*(\d+)$/i.exec(part)
    if (!m) return null
    out[m[1].toLowerCase()] = Number(m[2])
  }
  return out
}

/** Change one target's budget. A run stops cleanly at a cap; a daily cap stops the next fire. */
function BudgetForm({ target, busy, onSave }: {
  target: BrainTarget; busy: boolean; onSave: (body: BrainTargetBudgetIn) => void
}): JSX.Element {
  const b = target.budget as TargetBudget
  const [v, setV] = useState({
    max_sources_per_run: String(b.max_sources_per_run), max_outputs_per_run: String(b.max_outputs_per_run),
    max_runs_per_day: String(b.max_runs_per_day), max_outputs_per_day: String(b.max_outputs_per_day),
    max_tokens_per_day: b.max_tokens_per_day == null ? '' : String(b.max_tokens_per_day),
    lookback_days: String(b.lookback_days ?? ''), fade_days: String(b.fade_days ?? 21),
    dismiss_cooldown_days: String(b.dismiss_cooldown_days ?? 60),
  })
  const [byType, setByType] = useState(Object.entries(b.fade_days_by_type ?? {}).map(([k, d]) => `${k}=${d}`).join(', '))
  const windows = parseWindows(byType)
  const field = `w-20 `
  const labels: [keyof typeof v, string][] = [
    ['max_sources_per_run', 'sessions a run'], ['max_outputs_per_run', 'outputs a run'],
    ['max_runs_per_day', 'runs a day'], ['max_outputs_per_day', 'outputs a day'],
    ['max_tokens_per_day', 'tokens a day (empty: no cap)'],
    ['lookback_days', 'days back a run reads'], ['fade_days', 'days before an unseen finding fades'],
    ['dismiss_cooldown_days', 'days a dismissed finding stays dismissed'],
  ]
  return (
    <form
      aria-label={`Budget of ${target.label}`}
      className="flex flex-wrap items-center gap-2 text-xs"
      onSubmit={(e) => {
        e.preventDefault()
        const tokens = v.max_tokens_per_day.trim()
        onSave({
          max_sources_per_run: Number(v.max_sources_per_run), max_outputs_per_run: Number(v.max_outputs_per_run),
          max_runs_per_day: Number(v.max_runs_per_day), max_outputs_per_day: Number(v.max_outputs_per_day),
          ...(tokens ? { max_tokens_per_day: Number(tokens) } : {}), clear_tokens: !tokens,
          ...(v.lookback_days.trim() ? { lookback_days: Number(v.lookback_days) } : {}),
          ...(v.fade_days.trim() ? { fade_days: Number(v.fade_days) } : {}),
          ...(v.dismiss_cooldown_days.trim() ? { dismiss_cooldown_days: Number(v.dismiss_cooldown_days) } : {}),
          ...(windows ? { fade_days_by_type: windows } : {}),
        })
      }}
    >
      <span className="text-muted-foreground">Budget of {target.label}:</span>
      {labels.map(([k, label]) => (
        <label key={k} className="flex items-center gap-1">
          <input aria-label={label} inputMode="numeric" value={v[k]} className={field}
                 onChange={(e) => setV({ ...v, [k]: e.target.value })} />
          <span className="text-muted-foreground">{label}</span>
        </label>
      ))}
      <label className="flex items-center gap-1">
        <input aria-label="fade days by finding type" value={byType} placeholder="design=120, friction=14"
               className="w-48"
               onChange={(e) => setByType(e.target.value)} />
        <span className={windows ? 'text-muted-foreground' : 'text-destructive'}>
          {windows ? 'fade days by type, over the defaults' : 'write type=days, comma separated'}
        </span>
      </label>
      <Button size="sm" variant="outline" type="submit" disabled={busy || !windows}>Save budget</Button>
    </form>
  )
}
