import { useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Switch } from 'canopy-ui/ui'
import { setAgentSlackEnabled } from '@/api/agents'
import { scopedPath } from '../../lib/scopedLinks'

// Owner-only switch for Slack access (apps/slack). Off by default: turning it
// on opens the agent to everyone in the connected Slack who has linked their
// canopy account, so it is a deliberate act, not repo config.
export function SlackAccessToggle({
  agentSlug,
  initialEnabled,
}: {
  agentSlug: string
  initialEnabled: boolean
}) {
  const [enabled, setEnabled] = useState(initialEnabled)
  const { workspace = '' } = useParams()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // What the flip did to the agent's `/<slug>` command in Slack, said out loud:
  // a switch that left the command unregistered would otherwise look exactly
  // like one that worked, until somebody typed it.
  const [command, setCommand] = useState<{ ok: boolean; text: string } | null>(null)

  const flip = async (next: boolean) => {
    if (next === enabled || busy) return
    setBusy(true)
    setError(null)
    setEnabled(next)
    try {
      const r = await setAgentSlackEnabled(agentSlug, next)
      setCommand(r.command_detail ? { ok: r.command_status === 'synced', text: r.command_detail } : null)
    } catch (e: unknown) {
      setEnabled(!next)
      setError(e instanceof Error ? e.message : 'Failed to change Slack access')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div>
      <Switch label="Slack access" checked={enabled} disabled={busy} onCheckedChange={(on) => void flip(on)} data-testid="slack-access" />
      {error && <p className="mt-1 text-[11px] text-destructive">{error}</p>}
      {command && (
        <p className={`mt-1 text-[11px] ${command.ok ? 'text-success' : 'text-warning'}`} data-testid="slack-command-note">
          {command.text}{' '}
          {!command.ok && <Link to={scopedPath(workspace, '/settings/slack')} className="underline">Slack settings</Link>}
        </p>
      )}
    </div>
  )
}
