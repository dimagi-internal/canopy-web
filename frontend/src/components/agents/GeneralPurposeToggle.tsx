import { useState } from 'react'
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

  const options: { value: boolean; label: string }[] = [
    { value: false, label: 'Off' },
    { value: true, label: 'On' },
  ]

  return (
    <div>
      <div className="inline-flex rounded-md border border-border bg-input p-0.5" role="radiogroup" aria-label="General purpose">
        {options.map((o) => (
          <button
            key={o.label}
            type="button"
            role="radio"
            aria-checked={enabled === o.value}
            disabled={busy || !canEdit}
            onClick={() => void flip(o.value)}
            data-testid={`general-purpose-${o.label.toLowerCase()}`}
            className={`rounded px-3 py-1 text-[12px] font-medium transition-colors disabled:opacity-60 ${
              enabled === o.value
                ? 'bg-primary text-primary-foreground'
                : 'text-muted-foreground hover:text-foreground'
            }`}
          >
            {o.label}
          </button>
        ))}
      </div>
      {error && <p className="mt-1 text-[11px] text-destructive">{error}</p>}
    </div>
  )
}
