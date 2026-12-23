import { useState } from 'react'
import { Switch } from 'canopy-ui/ui'
import { setAgentGeneralPurpose } from '@/api/agents'

// Whether the agent is offered when someone starts a new chat or session
// (NewChatMenu, via offeredForNewSessions). Off for a specialist people reach
// another way — by email, a team address or a link. Its admins flip it.
export function GeneralPurposeToggle({
  agentSlug,
  initialEnabled,
  canEdit,
}: {
  agentSlug: string
  initialEnabled: boolean
  canEdit: boolean
}) {
  const [enabled, setEnabled] = useState(initialEnabled)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const flip = async (next: boolean) => {
    if (next === enabled || busy) return
    setBusy(true)
    setError(null)
    setEnabled(next)
    try {
      setEnabled(await setAgentGeneralPurpose(agentSlug, next))
    } catch (e: unknown) {
      setEnabled(!next)
      setError(e instanceof Error ? e.message : 'Could not change it')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div>
      <Switch label="General purpose" checked={enabled} disabled={busy || !canEdit} onCheckedChange={(on) => void flip(on)} data-testid="general-purpose" />
      {error && <p className="mt-1 text-[11px] text-destructive">{error}</p>}
    </div>
  )
}
