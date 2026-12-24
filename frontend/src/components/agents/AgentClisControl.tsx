import { useState } from 'react'

import { Button } from 'canopy-ui/ui'
import { setAgentClis } from '@/api/agents'
import { CLIS, type Cli, cliLabel } from '@/lib/clis'
import { Td, Th, Tr } from '@/components/DataTable'

/** Which agent CLIs the agent is set up for, its default first, and the model each
 *  starts on (blank = the runner's own default). A new chat or schedule may pick any
 *  of them; one that picks none runs on the first its runner has signed in and can
 *  confine it on, and a conversation keeps the one it runs on (`apps/harness/clis.py`).
 *  The server refuses a CLI no runner here has, and taking off one a schedule still
 *  runs on — its reason is shown as it comes. */
export function AgentClisControl({ slug, initialClis, initialModels, canEdit }: {
  slug: string
  initialClis: readonly string[]
  initialModels: Readonly<Record<string, string>>
  canEdit: boolean
}) {
  const [saved, setSaved] = useState({ clis: [...initialClis], models: { ...initialModels } })
  const [order, setOrder] = useState<string[]>([...initialClis])
  const [models, setModels] = useState<Record<string, string>>({ ...initialModels })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [done, setDone] = useState(false)

  const cleanModels = Object.fromEntries(
    Object.entries(models).map(([k, v]) => [k, v.trim()]).filter(([k, v]) => v && order.includes(k)),
  )
  const dirty = order.join() !== saved.clis.join() || JSON.stringify(cleanModels) !== JSON.stringify(saved.models)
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
      const a = await setAgentClis(slug, order as Cli[], cleanModels)
      setSaved({ clis: a.clis, models: a.cli_models })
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
          </li>
        ))}
      </ol>
    )
  }
  const rows = [...order, ...CLIS.filter((c) => !order.includes(c))]
  return (
    <div data-testid="agent-clis">
      <div className="overflow-x-auto">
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
                           className="w-48 font-mono" />
                  </Td>
                  <Td density="cozy" align="right">
                    {on && rank > 0 && (
                      <Button onClick={() => prefer(cli)}
                              variant="outline" size="xs">
                        Prefer {cliLabel(cli)}
                      </Button>
                    )}
                  </Td>
                </Tr>
              )
            })}
          </tbody>
        </table>
      </div>
      <div className="mt-2 flex items-center gap-2">
        <Button onClick={save} disabled={!dirty || busy || order.length === 0}
                variant="outline" size="sm">
          {busy ? 'Saving…' : 'Save'}
        </Button>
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
