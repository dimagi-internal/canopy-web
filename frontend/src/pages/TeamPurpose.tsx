import { useState, type FormEvent, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'

import { setTeamPurpose, type TeamPageOut } from '@/api/workspaces'

const MAX = 600

/** What a team is for, in its people's words. Its agents are given it on every turn, with who else is in the team. */
export function TeamPurpose({ team, onSaved }: { team: TeamPageOut; onSaved: (team: TeamPageOut) => void }): JSX.Element | null {
  const purpose = team.purpose ?? ''
  const [draft, setDraft] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  if (!purpose && !team.can_manage) return null

  async function save(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      onSaved(await setTeamPurpose(team.slug, draft ?? ''))
      setDraft(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save it')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section data-testid="team-purpose">
      <h2 className="mb-2 text-sm font-semibold text-foreground">What this team is for</h2>
      {draft === null ? (
        <div className="space-y-1 text-[13px]">
          {purpose ? <p className="whitespace-pre-wrap text-foreground">{purpose}</p>
            : <p className="text-muted-foreground">Not set. Its agents are told this every time they start work.</p>}
          {team.can_manage && (
            <button type="button" className="text-primary hover:underline" onClick={() => setDraft(purpose)}>
              {purpose ? 'Edit' : 'Add it'}
            </button>
          )}
        </div>
      ) : (
        <form className="space-y-2" onSubmit={(e) => void save(e)}>
          <textarea
            aria-label="What this team is for"
            className="w-full rounded border border-border bg-background px-3 py-2 text-[13px] text-foreground"
            rows={4}
            maxLength={MAX}
            value={draft}
            disabled={busy}
            onChange={(e) => setDraft(e.target.value)}
          />
          {error && <p role="alert" className="text-[13px] text-destructive">{error}</p>}
          <div className="flex gap-2">
            <Button type="submit" size="sm" disabled={busy}>{busy ? 'Saving…' : 'Save'}</Button>
            <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => { setDraft(null); setError('') }}>Cancel</Button>
          </div>
        </form>
      )}
    </section>
  )
}
