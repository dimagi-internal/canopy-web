import { useState } from 'react'

import { setAgentClis } from '@/api/agents'
import { CLIS, type Cli, cliLabel } from '@/lib/clis'
import { Td, Th, Tr } from '@/components/DataTable'

/** Which agent CLIs the agent is set up for, its default first, and the model each
 *  starts on (blank = the runner's own default). A new chat or schedule may pick any
 *  of them; one that picks none runs on the first its runner has signed in and can
 *  confine it on, and a conversation keeps the one it runs on (`apps/harness/clis.py`).
 *  The server refuses a CLI no runner here has, and taking off one a schedule still
 *  runs on — its reason is shown as it comes. */
export function AgentClisControl({ slug, initialClis, initialModels, initialFeatures = {}, canEdit }: {
  slug: string
  initialClis: readonly string[]
  initialModels: Readonly<Record<string, string>>
  /** Optional features per CLI (`apps/harness/clis.py` FEATURES): today Claude Code's artifacts. */
  initialFeatures?: Readonly<Record<string, readonly string[]>>
  canEdit: boolean
}) {
  const hasArtifacts = (f: Readonly<Record<string, readonly string[]>>) => (f['claude-code'] ?? []).includes('artifacts')
  const [saved, setSaved] = useState({ clis: [...initialClis], models: { ...initialModels },
                                       artifacts: hasArtifacts(initialFeatures) })
  const [artifacts, setArtifacts] = useState(hasArtifacts(initialFeatures))
  const [order, setOrder] = useState<string[]>([...initialClis])
  const [models, setModels] = useState<Record<string, string>>({ ...initialModels })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [done, setDone] = useState(false)

  const cleanModels = Object.fromEntries(
    Object.entries(models).map(([k, v]) => [k, v.trim()]).filter(([k, v]) => v && order.includes(k)),
  )
  const artifactsOn = artifacts && order.includes('claude-code')
  const dirty = order.join() !== saved.clis.join() || JSON.stringify(cleanModels) !== JSON.stringify(saved.models)
    || artifactsOn !== saved.artifacts
  const touch = () => { setDone(false); setError('') }
  const toggle = (cli: string) => {
    touch()
    setOrder((o) => (o.includes(cli) ? o.filter((c) => c !== cli) : [...o, cli]))
  }
  const prefer = (cli: string) => {
    touch()
    setOrder((o) => [cli, ...o.filter((c) => c !== cli)])
  }

  const save = async () => {
    if (!dirty || busy || order.length === 0) return
    setBusy(true)
    setError('')
    try {
      const a = await setAgentClis(slug, order as Cli[], cleanModels,
                                   artifactsOn ? { 'claude-code': ['artifacts'] } : {})
      setSaved({ clis: a.clis, models: a.cli_models, artifacts: hasArtifacts(a.cli_features ?? {}) })
      setArtifacts(hasArtifacts(a.cli_features ?? {}))
      setOrder(a.clis)
      setModels(a.cli_models)
      setDone(true)
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Could not save the agent CLIs')
    } finally {
      setBusy(false)
    }
  }

  if (!canEdit) {
    return (
      <ol className="text-[13px] text-foreground" data-testid="agent-clis">
        {saved.clis.map((cli, i) => (
          <li key={cli}>
            {i + 1}. {cliLabel(cli)}
            {saved.models[cli] && <span className="ml-2 font-mono text-[12px] text-muted-foreground">{saved.models[cli]}</span>}
            {cli === 'claude-code' && saved.artifacts && <span className="ml-2 text-[12px] text-muted-foreground">with Claude artifacts</span>}
          </li>
        ))}
      </ol>
    )
  }
  const rows = [...order, ...CLIS.filter((c) => !order.includes(c))]
  return (
    <div data-testid="agent-clis">
      <table className="w-full text-[13px]">
        <thead>
          <Tr head="label">
            <Th weight="normal" className="w-8">On</Th>
            <Th weight="normal">CLI</Th>
            <Th weight="normal">Model (blank = its default)</Th>
            <Th weight="inherit" />
          </Tr>
        </thead>
        <tbody>
          {rows.map((cli) => {
            const on = order.includes(cli)
            const rank = order.indexOf(cli)
            return (
              <Tr rule="top" key={cli}>
                <Td density="cozy">
                  <input type="checkbox" checked={on} onChange={() => toggle(cli)} aria-label={`Run on ${cliLabel(cli)}`} />
                </Td>
                <Td density="cozy" tone="foreground">{on ? `${rank + 1}. ` : ''}{cliLabel(cli)}</Td>
                <Td density="cozy">
                  <input value={models[cli] ?? ''} disabled={!on} aria-label={`${cliLabel(cli)} model`}
                         onChange={(e) => { touch(); setModels((m) => ({ ...m, [cli]: e.target.value })) }}
                         className="min-h-8 w-48 rounded-md border border-border bg-input px-2 font-mono text-[12px] disabled:opacity-50" />
                </Td>
                <Td density="cozy" align="right">
                  {on && rank > 0 && (
                    <button type="button" onClick={() => prefer(cli)}
                            className="rounded border border-border px-2 py-0.5 text-[12px] text-foreground hover:bg-muted">
                      Prefer {cliLabel(cli)}
                    </button>
                  )}
                </Td>
              </Tr>
            )
          })}
        </tbody>
      </table>
      <label className="mt-2 flex items-start gap-2 text-[13px] text-foreground">
        <input type="checkbox" checked={artifactsOn} disabled={!order.includes('claude-code')}
               onChange={(e) => { touch(); setArtifacts(e.target.checked) }}
               aria-label="Claude artifacts in this agent's turns" className="mt-0.5" />
        <span>
          Claude artifacts in this agent&rsquo;s turns (Slides, Design System, Docs, Sheets…).
          <span className="block text-[12px] text-muted-foreground">
            What it makes belongs to the claude.ai account behind the runner&rsquo;s Claude
            credential, private to that account. Never in a turn that answers a caller.
          </span>
        </span>
      </label>
      <div className="mt-2 flex items-center gap-2">
        <button type="button" onClick={save} disabled={!dirty || busy || order.length === 0}
                className="min-h-8 rounded-md border border-border px-3 text-[13px] text-foreground disabled:opacity-50">
          {busy ? 'Saving…' : 'Save'}
        </button>
        {done && <span className="text-[12px] text-success">Saved. New runs follow it; a session keeps the CLI it runs on.</span>}
        {error && <span className="text-[12px] text-destructive" data-testid="agent-clis-error">{error}</span>}
      </div>
      <p className="mt-2 text-[12px] text-muted-foreground" data-testid="agent-clis-model-note">
        A model applies to the sessions canopy starts on cloud runners and on laptops running
        headless or in the Claude desktop app. A session emdash opens uses emdash&rsquo;s own model.
      </p>
    </div>
  )
}
