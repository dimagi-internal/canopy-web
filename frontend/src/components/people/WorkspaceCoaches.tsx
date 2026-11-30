import { useEffect, useState } from 'react'
import { Button, Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from 'canopy-ui/ui'

import { addCoach, listCoaches, listWorkspaceAgents, removeCoach, type Coach } from '@/api/coaching'

/** The members page: who coaches this workspace and the ones below it — what a person agrees to when they opt in to
 *  coaching. Every member sees the list; an owner names a coach (an agent of this workspace's tree, or a member by
 *  email) and stops one. A coach reads nobody until that person opts in (Settings → Account, or Learning mode below). */
export function WorkspaceCoachesSection({ slug, canManage }: { slug: string; canManage: boolean }) {
  const [coaches, setCoaches] = useState<Coach[] | null>(null)
  const [agents, setAgents] = useState<{ slug: string; name: string }[]>([])
  const [agent, setAgent] = useState('')
  const [email, setEmail] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    listCoaches(slug)
      .then(setCoaches)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : 'Could not load the coaches'))
    if (canManage) {
      listWorkspaceAgents(slug).then(setAgents).catch(() => setAgents([]))
    }
  }, [slug, canManage])

  const coachingAgents = new Set((coaches ?? []).filter((c) => c.kind === 'agent').map((c) => c.slug))
  const choices = agents.filter((a) => !coachingAgents.has(a.slug))

  const act = async (what: () => Promise<void>) => {
    setBusy(true)
    setError('')
    try {
      await what()
      setCoaches(await listCoaches(slug))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not change the coaches')
    } finally {
      setBusy(false)
    }
  }

  const add = (body: { agent?: string; email?: string }) =>
    act(async () => {
      await addCoach(slug, { agent: body.agent ?? '', email: body.email ?? '' })
      setAgent('')
      setEmail('')
    })

  const field = 'rounded-md border border-input bg-background px-2 py-1 text-[13px] text-foreground'
  return (
    <div className="rounded-lg border border-border bg-card p-5" data-testid="workspace-coaches">
      <h2 className="mb-1 text-sm font-semibold text-foreground">Coaches</h2>
      <p className="mb-3 text-[12px] text-muted-foreground">
        Who coaches the people in this workspace and the workspaces below it. A coach reads someone&apos;s sessions,
        read-only and never a sensitive one, only after that person opts in to coaching; it can then send them short
        notes on how they work.{canManage ? ' Only owners change this list.' : ''}
      </p>
      {error && <p role="alert" className="mb-2 text-[12px] text-destructive">{error}</p>}
      {coaches === null ? (
        <div className="h-12 animate-pulse rounded-lg bg-muted" />
      ) : coaches.length === 0 ? (
        <p className="mb-3 text-[13px] text-muted-foreground">Nobody coaches this workspace yet.</p>
      ) : (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Coach</TableHead>
              <TableHead>Kind</TableHead>
              {canManage && <TableHead className="sr-only">Manage</TableHead>}
            </TableRow>
          </TableHeader>
          <TableBody>
            {coaches.map((c) => (
              <TableRow key={c.id}>
                <TableCell className="whitespace-normal text-foreground">{c.name}</TableCell>
                <TableCell className="text-muted-foreground">{c.kind === 'agent' ? 'Agent' : 'Person'}</TableCell>
                {canManage && (
                  <TableCell>
                    <Button size="sm" variant="ghost" disabled={busy} aria-label={`Stop ${c.name} coaching`}
                            onClick={() => void act(() => removeCoach(slug, c.id))}>
                      Remove
                    </Button>
                  </TableCell>
                )}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      {canManage && (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <form aria-label="Add an agent as a coach" className="flex items-center gap-2"
                onSubmit={(e) => { e.preventDefault(); if (agent) void add({ agent }) }}>
            <select aria-label="Agent to coach" value={agent} onChange={(e) => setAgent(e.target.value)}
                    className={field}>
              <option value="">Choose an agent…</option>
              {choices.map((a) => <option key={a.slug} value={a.slug}>{a.name}</option>)}
            </select>
            <Button size="sm" variant="outline" type="submit" disabled={busy || !agent}>Add agent</Button>
          </form>
          <form aria-label="Add a person as a coach" className="flex items-center gap-2"
                onSubmit={(e) => { e.preventDefault(); if (email.trim()) void add({ email: email.trim() }) }}>
            <input aria-label="Coach's email" type="email" placeholder="or a member's email" value={email}
                   onChange={(e) => setEmail(e.target.value)} className={`w-52 ${field}`} />
            <Button size="sm" variant="outline" type="submit" disabled={busy || !email.trim()}>Add person</Button>
          </form>
        </div>
      )}
    </div>
  )
}
