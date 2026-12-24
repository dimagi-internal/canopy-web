import { useState } from 'react'

import { Button } from 'canopy-ui/ui'
import { grantAgentAdmin, revokeAgentAdmin, type AgentAccessRowOut } from '@/api/agents'
import { roleAllows } from '@/lib/workspaceRoles'
import { Td } from '@/components/DataTable'

// WHO IS THIS AGENT'S OWNER AND WHICH PEOPLE ARE ITS AGENT ADMINS.
//
// An agent's owner and its agent admins are not lines on the access list (an agent admin
// holds the agent's credentials, so it is granted by hand); this is where they are named,
// and where an agent admin is made or revoked. Who may grant and revoke is unchanged:
// `canManage` comes from the server. The roster rows come from the parent, which re-reads
// them (`onChanged`) after a change, since making someone an agent admin changes their access.
export function AgentAdmins({
  agentSlug,
  agentName,
  members,
  canManage,
  onChanged,
}: {
  agentSlug: string
  agentName: string
  members: readonly AgentAccessRowOut[]
  canManage: boolean
  onChanged: () => Promise<unknown> | void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [adding, setAdding] = useState('')

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true)
    setError(null)
    try {
      await fn()
      await onChanged()
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Could not change agent admins')
    } finally {
      setBusy(false)
    }
  }

  // The agent's owner, and the workspace's owners (agent admins implicitly), are fixed.
  const isFixed = (r: AgentAccessRowOut) => r.agent_role === 'owner' || roleAllows(r.workspace_role, 'own')
  const owner = members.find((r) => r.agent_role === 'owner') ?? null
  const granted = members.filter((r) => r.agent_role === 'admin' && !isFixed(r))
  const grantable = members.filter((r) => r.agent_role === 'member')

  return (
    <div data-testid="agent-admins">
      <h4 className="m-0 text-[12px] font-medium text-foreground">Owner and agent admins of {agentName}</h4>
      <div className="overflow-x-auto">
        <table className="mt-1 ml-3 text-[12px]">
          <tbody>
            <tr data-testid="agent-admin-row">
              <Td density="flush" tone="secondary" className="w-24">Owner</Td>
              <Td density="hair" tone="foreground">{owner ? owner.name : 'No owner'}</Td>
              <td />
            </tr>
            {granted.map((r) => (
              <tr key={r.user_id} data-testid="agent-admin-row">
                <Td density="flush" tone="secondary" className="w-24">Agent admin</Td>
                <Td density="hair" tone="foreground">
                  {r.name}
                  {r.basis && <span className="text-muted-foreground"> · {r.basis}</span>}
                </Td>
                <Td density="hair" className="pl-3">
                  {canManage && (
                    <Button
                      disabled={busy}
                      onClick={() => void act(() => revokeAgentAdmin(agentSlug, r.user_id))}
                      aria-label={`Remove ${r.email} as agent admin`}
                      variant="destructive" size="xs"
                    >
                      Remove
                    </Button>
                  )}
                </Td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {canManage && grantable.length > 0 && (
        <div className="mt-1 ml-3 flex flex-wrap items-center gap-2">
          <select
            value={adding}
            onChange={(e) => setAdding(e.target.value)}
            aria-label="Make an agent admin"
          >
            <option value="">+ Make an agent admin…</option>
            {grantable.map((r) => (
              <option key={r.user_id} value={String(r.user_id)}>
                {r.email}
              </option>
            ))}
          </select>
          {adding && (
            <Button
              disabled={busy}
              onClick={() => {
                const id = Number(adding)
                setAdding('')
                void act(() => grantAgentAdmin(agentSlug, id))
              }}
              size="xs"
            >
              Make agent admin
            </Button>
          )}
        </div>
      )}
      {error && (
        <p role="alert" className="m-0 mt-1 text-[12px] text-destructive">
          {error}
        </p>
      )}
    </div>
  )
}
