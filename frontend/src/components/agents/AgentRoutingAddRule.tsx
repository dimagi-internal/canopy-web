// The add-a-rule row of the routing table (`AgentRouting`).
import { useState, } from 'react'
import { Button } from 'canopy-ui/ui'
import { type RoutableSource } from '@/api/agents'
import { type RunnerOut } from '@/api/harness'
import {
  ACTORLESS_SOURCES,
  ROUTABLE_SOURCES,
  hasRule,
  type GroupedRule,
  } from '@/components/agents/RunnerSourceRules'
import { ruleSourceLabel } from '@/lib/vocabulary'

import { GRID, Cell } from './AgentRoutingRules'

export function AddRuleRow({
  fleet, rules, onAdd, onCancel,
}: {
  fleet: readonly RunnerOut[]
  rules: readonly GroupedRule[]
  onAdd: (source: string, actor: string, runnerId: string) => void
  onCancel: () => void
}) {
  const [source, setSource] = useState<RoutableSource>('email')
  const [actor, setActor] = useState('')
  const [runnerId, setRunnerId] = useState(fleet[0]?.id ?? '')
  const actorless = ACTORLESS_SOURCES.has(source)
  const who = actorless ? '' : actor.trim()
  const duplicate = hasRule(rules, source, who)
  const label = ruleSourceLabel(source)

  const submit = () => {
    if (duplicate || !runnerId) return
    onAdd(source, who, runnerId)
  }

  return (
    <div role="row" className="bg-primary/5 px-2 py-2" data-testid="routing-add-row">
      <form
        className={`flex flex-col gap-1.5 ${GRID}`}
        onSubmit={(e) => {
          e.preventDefault()
          submit()
        }}
      >
        <Cell label="Work">
          <select
            value={source}
            onChange={(e) => setSource(e.target.value as RoutableSource)}
            aria-label="Work"
            className="w-full font-mono"
          >
            {ROUTABLE_SOURCES.map((s) => (
              <option key={s} value={s} title={s}>
                {ruleSourceLabel(s)}
              </option>
            ))}
          </select>
        </Cell>
        <Cell label="From">
          {actorless ? (
            <span className="text-[11px] text-muted-foreground">—</span>
          ) : (
            <input
              type="text"
              value={actor}
              onChange={(e) => setActor(e.target.value)}
              placeholder="anyone, or an address"
              aria-label="Sender"
              autoFocus
              className="w-full font-mono"
            />
          )}
        </Cell>
        <Cell label="Runs on">
          <select
            value={runnerId}
            onChange={(e) => setRunnerId(e.target.value)}
            aria-label="Runner"
          >
            {fleet.map((f) => (
              <option key={f.id} value={f.id}>
                {f.name}
              </option>
            ))}
          </select>
        </Cell>
        <Cell label="If all down">
          <span className="text-[11px] text-muted-foreground">Fall back</span>
        </Cell>
        <span />
      </form>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <Button
          onClick={submit}
          disabled={duplicate || !runnerId}
          size="xs"
          data-testid="routing-add-submit"
        >
          Add rule
        </Button>
        <Button
          onClick={onCancel}
          variant="link-muted" size="inline" className="text-[12px] px-2"
        >
          Cancel
        </Button>
        {duplicate && (
          <span className="text-[11px] text-warning">
            {label} from {who || 'anyone'} already has a row. Edit it above.
          </span>
        )}
      </div>
    </div>
  )
}
