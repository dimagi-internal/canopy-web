// Who a connection is shared with: the same "Shared with" section as a project's (`pages/work/ProjectShares.tsx`)
// and an app's. It is read from the server, so nothing is unlocked to look. Remove and what each may do apply at
// once with no passkey; adding a team or an agent asks for the passkey and shares at once
// (docs/architecture/vault-connections.md § Sharing a connection).
import type { JSX } from 'react'
import { Button } from 'canopy-ui/ui'
import { setGrantTools, setTeamTools, type ShareStateOut } from '@/api/connections'
import { Section } from '@/components/objectPage/settingsLayout'
import { SharedWithList, type SharedWithRow } from '@/components/sharing/SharedWithList'
import { ShareWithPicker, type ShareRecipient } from '@/components/sharing/ShareWithPicker'
import {
  agentCantUse, CANT_USE, confirmPrompt, confirmWarning, needsUpdateLead, needsUpdateNote, shareAgainPrompt, vaultSetUpWarning,
  type UnreachableReason,
} from '@/connections/reachWords'
import { presetOf, TOOL_PRESETS } from '@/connections/toolPresets'
import { fingerprint } from '@/vault/zk'
import type { ConnectionShare } from './useConnectionShare'

const ELSEWHERE = 'elsewhere'

/** Each row of who has it now, as the server says: its owner agent, the teams (with their agents), each agent
 *  lent on its own. A team or agent the viewer is not in is "elsewhere", and cannot be changed here. An agent no
 *  machine can receive it for (`unreachable`) says why beside its name, and its team counts them. */
export function sharedRows(state: ShareStateOut, opts: {
  tools?: (label: string, classes: readonly string[], change: (classes: string[]) => Promise<unknown>) => JSX.Element
  letIn?: (team: string, count: number) => JSX.Element
} = {}): SharedWithRow[] {
  const administered = new Set(state.agents.map((a) => a.id))
  const removed = new Set(state.removed ?? [])
  const granted = state.granted ?? []
  const nameOf = new Map([...state.agents.map((a) => [a.id, a.name] as const), ...granted.map((g) => [g.id, g.name] as const)])
  const owner = state.owner_agent
  const why = new Map((state.unreachable ?? []).map((u) => [u.agent, u.reason as UnreachableReason]))
  const cantUse = (slug: string) => (why.has(slug) ? CANT_USE[why.get(slug)!] : undefined)
  const notes = (...n: (string | undefined)[]) => n.filter(Boolean).join(' · ') || undefined
  return [
    ...(owner ? [{
      key: owner.id, kind: 'agent' as const, name: owner.name || owner.slug, note: notes('its owner', cantUse(owner.slug)),
      warn: why.has(owner.slug), fixed: true }] : []),
    ...(state.teams ?? []).filter((t) => t.shared).map((t): SharedWithRow => {
      const waiting = new Set(t.waiting ?? [])
      const cant = t.agents.filter((a) => !waiting.has(a.id) && why.has(a.slug)).length
      return {
        key: t.slug, kind: 'team', name: t.name,
        note: notes(
          waiting.size ? `${waiting.size} new ${waiting.size === 1 ? 'agent waits' : 'agents wait'} for your passkey` : undefined,
          cant ? `${cant} of ${t.agents.length} ${t.agents.length === 1 ? 'agent' : 'agents'} can't use it yet` : undefined),
        warn: waiting.size > 0 || cant > 0,
        control: (
          <>
            {waiting.size > 0 && opts.letIn?.(t.name, waiting.size)}
            {opts.tools?.(t.name, t.tool_classes, (c) => setTeamTools(state.id, t.slug, c))}
          </>
        ),
        members: [
          ...t.agents.map((a) => ({
            key: a.id, kind: 'agent' as const, name: a.name,
            note: waiting.has(a.id) ? (removed.has(a.id) ? 'taken off before; joins when you let them in' : 'joins when you let them in')
              : cantUse(a.slug),
            warn: waiting.has(a.id) || why.has(a.slug),
          })),
          ...(t.left ?? []).map((id) => ({
            key: id, kind: 'agent' as const, name: nameOf.get(id) ?? 'An agent', note: 'left the team: no longer has it', warn: true })),
        ],
      }
    }),
    ...Array.from({ length: state.teams_elsewhere ?? 0 }, (_, i): SharedWithRow => ({
      key: `${ELSEWHERE}-${i}`, kind: 'team', name: `a team ${ELSEWHERE}`, note: "you aren't in it", fixed: true })),
    ...granted.filter((g) => !g.via_team).map((g, i): SharedWithRow => ({
      key: g.id || `${ELSEWHERE}-agent-${i}`, kind: 'agent', name: g.name,
      note: notes(g.id && !administered.has(g.id) ? "you don't administer it" : undefined, g.slug ? cantUse(g.slug) : undefined),
      warn: !!g.slug && why.has(g.slug),
      fixed: !g.may_remove,
      control: g.id && administered.has(g.id) ? opts.tools?.(g.name, g.tool_classes ?? [], (c) => setGrantTools(state.id, g.slug, c)) : undefined,
    })),
  ]
}

/** What the picker offers: each team the owner may share it with that it is not shared with yet, and each agent
 *  they may lend it to that has it neither on its own nor through a team. */
export function shareChoices(state: ShareStateOut): ShareRecipient[] {
  const owner = state.owner_agent?.id
  const lent = new Set((state.granted ?? []).map((g) => g.id).filter(Boolean))
  const viaTeams = new Set((state.teams ?? []).filter((t) => t.shared).flatMap((t) => t.agents.map((a) => a.id)))
  return [
    ...(state.teams ?? []).filter((t) => !t.shared).map((t) => ({
      kind: 'team' as const, id: t.slug, name: t.name, group: 'Teams',
      detail: t.agents.length ? t.agents.map((a) => a.name).join(', ') : 'no agents yet',
    })),
    ...state.agents.filter((a) => a.id !== owner && !lent.has(a.id) && !viaTeams.has(a.id))
      .map((a) => ({ kind: 'agent' as const, id: a.id, name: a.name, group: 'Agents' })),
  ]
}

export function ConnectionShares({ share, workspace }: { share: ConnectionShare; workspace: string }): JSX.Element | null {
  const { state, busy } = share
  if (!state) return null
  const toolSelect = (label: string, classes: readonly string[], change: (classes: string[]) => Promise<unknown>) => {
    const at = presetOf(classes)
    return (
      <select
        aria-label={`What ${label} may do`}
        className="rounded border border-border bg-background px-1 py-0.5 text-[12px]"
        value={at}
        disabled={busy}
        onChange={(e) => void share.changeTools(() => change([...TOOL_PRESETS[Number(e.target.value)].classes]))}
      >
        {at < 0 && <option value={-1} disabled>{classes.join(', ') || 'Nothing'}</option>}
        {TOOL_PRESETS.map((p, i) => <option key={p.label} value={i}>{p.label}</option>)}
      </select>
    )
  }
  const letIn = (team: string, count: number) => (
    <Button size="sm" variant="outline" disabled={busy} onClick={() => void share.apply()} aria-label={`Let the new agents of ${team} in`}>
      Let {count === 1 ? 'it' : 'them'} in
    </Button>
  )
  const rows = sharedRows(state, { tools: toolSelect, letIn })
  const bySlug = new Map((state.granted ?? []).map((g) => [g.id, g.slug]))
  const add = (c: ShareRecipient) => void share.apply(c.kind === 'team' ? { addTeam: c.id } : { addAgents: [c.id] })
  const remove = (r: SharedWithRow) => {
    if (r.kind === 'team') void share.remove('team', r.key)
    else void share.remove('agent', bySlug.get(r.key) ?? r.key)
  }
  const reconnected = state.state === 'unshared' && !!state.statement
  // Only machines no charter covers are asked about ("Confirm computers"); those a charter of the owner's covers,
  // and agents' vaults with no key yet, need one more share (`share_again`, `vault_setup`).
  const unvouchedAgents = (state.unreachable ?? []).filter((u) => u.reason === 'unvouched')
  const shareAgainAgents = (state.unreachable ?? []).filter((u) => u.reason === 'share_again')
  const vaultSetup = state.vault_setup ?? []
  const oldRunners = state.needs_update ?? []
  return (
    <Section
      id="connection-shares"
      title="Shared with"
      description="The teams and agents that can use this account. Removing one, or changing what it may do, applies at once. Adding one asks for your passkey."
    >
      <div className="space-y-3">
        {reconnected && (
          <p data-testid="share-again" className="rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
            It was reconnected, so none of these can use it until you share it again.{' '}
            <Button size="sm" variant="outline" disabled={busy} onClick={() => void share.apply()}>Share again</Button>
          </p>
        )}
        {!reconnected && (shareAgainAgents.length > 0 || vaultSetup.length > 0) && (
          <div data-testid="share-again-prompt" className="flex flex-wrap items-center gap-2 rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
            <p>{shareAgainPrompt(shareAgainAgents.length, vaultSetup)}</p>
            <Button size="sm" disabled={busy || share.unsafe} onClick={() => void share.apply({}, true)}>Share again with your passkey</Button>
          </div>
        )}
        {!reconnected && oldRunners.length > 0 && (
          <div data-testid="needs-update" className="space-y-1 rounded border border-border bg-muted/40 p-3 text-[13px] text-foreground">
            <p>{needsUpdateLead(oldRunners.length, shareAgainAgents.length > 0)}</p>
            <ul className="list-disc pl-5">
              {oldRunners.map((m) => <li key={m.runner}>{needsUpdateNote(m)}</li>)}
            </ul>
          </div>
        )}
        {share.pendingSetUp && (
          <div data-testid="vault-setup-confirm" className="space-y-2 rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
            <p>{vaultSetUpWarning(share.pendingSetUp.slugs)}</p>
            <div className="flex flex-wrap gap-2">
              <Button size="sm" disabled={busy} onClick={() => void share.confirmSetUp()}>Continue with your passkey</Button>
              <Button size="sm" variant="outline" disabled={busy} onClick={share.cancelSetUp}>Cancel</Button>
            </div>
          </div>
        )}
        {share.confirming ? <ConfirmComputers share={share} />
          : unvouchedAgents.length > 0 && (
            <div data-testid="confirm-prompt" className="flex flex-wrap items-center gap-2 rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
              <p>{confirmPrompt(unvouchedAgents.length)}</p>
              <Button size="sm" disabled={busy || share.unsafe} onClick={() => void share.startConfirm()}>Confirm runners</Button>
            </div>
          )}
        <SharedWithList rows={rows} onRemove={remove} disabled={busy} empty="No agent can use it yet." />
        <ShareWithPicker
          choices={shareChoices(state)}
          onAdd={add}
          disabled={busy}
          label="Share with"
          placeholder="Choose a team or an agent"
          empty={state.agents.length === 0 && (state.teams ?? []).length === 0
            ? `You administer no agents in the ${workspace} workspace. A connection is lent only to agents you `
              + 'administer in the workspace it was made in: for an agent in another workspace, connect again from '
              + "that workspace; for one you don't administer, ask its admin."
            : 'Everyone you could share it with already has it.'}
          testId="share-with"
        />
        <p className="text-[12px] text-muted-foreground">
          Sharing with a team lends it to every agent in the team. An agent that joins the team later waits until you
          let it in with your passkey; one that leaves stops at once.
        </p>
      </div>
    </Section>
  )
}

/** The machines to confirm, by name and fingerprint, once the key is unlocked: one press vouches for them and shares
 *  again, with the key already in hand (`useConnectionShare.vouch`). */
function ConfirmComputers({ share }: { share: ConnectionShare }): JSX.Element {
  const { unvouched: machines, busy } = share
  if (machines.length === 0) {
    const left = (share.state?.unreachable ?? []).map((u) => agentCantUse(u.agent, u.reason as UnreachableReason))
    return (
      <div data-testid="confirm-computers" className="space-y-2 rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
        <p>
          This browser finds no runner it can confirm for them, so nothing was saved.
          {left.length > 0 && <> {left.join(' ')}</>} See Manage, below, for each runner left out and why.
        </p>
        <Button size="sm" variant="outline" disabled={busy} onClick={share.stopConfirm}>Close</Button>
      </div>
    )
  }
  return (
    <div data-testid="confirm-computers" className="space-y-2 rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
      <p className="font-medium">Confirm the runners these agents run on</p>
      <ul className="space-y-1">
        {machines.map((m) => (
          <li key={`${m.agentId}:${m.target}`}>
            {m.runnerName || 'A runner'}{' '}
            <span className="font-mono text-[12px] text-muted-foreground">{fingerprint(m.target)}</span>{' '}
            runs {m.agentName || 'an agent'}
          </li>
        ))}
      </ul>
      <p className="text-muted-foreground">{confirmWarning(machines.map((m) => m.agentName))}</p>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={busy} onClick={() => void share.vouch(machines)}>
          Confirm {machines.length === 1 ? 'this runner' : `these ${machines.length} runners`}
        </Button>
        <Button size="sm" variant="outline" disabled={busy} onClick={share.stopConfirm}>Not now</Button>
      </div>
    </div>
  )
}
