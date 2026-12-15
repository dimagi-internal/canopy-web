import { useCallback, useEffect, useState, type FormEvent, type JSX } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { Button, Input } from 'canopy-ui/ui'

import {
  getTeam,
  getTeamGoogleLend,
  lendTeamGoogle,
  withdrawTeamLent,
  type TeamLentCredentialOut,
  type TeamPageOut,
} from '@/api/workspaces'
import { PageHeader } from '@/components/PageHeader'
import { DELEGATED_SERVICES, servicesFrom } from '@/pages/agents/ConnectGooglePage'
import { followMint } from '@/pages/agents/googleMint'
import { scopedPath } from '@/lib/scopedLinks'

const LABEL: Record<string, string> = {
  gmail: 'Gmail', calendar: 'Calendar', drive: 'Drive', docs: 'Docs', sheets: 'Sheets', slides: 'Slides', forms: 'Forms',
}

/** How lending to the team ended, in the lender's terms (`?google=` on the way back from Google). */
export function lendOutcome(status: string | null): { ok: boolean; text: string } | null {
  switch (status) {
    case null:
    case '':
      return null
    case 'ok':
      return { ok: true, text: 'Lent. Every agent in the team can use the account, including agents added later, until it is withdrawn.' }
    case 'pending':
      return { ok: true, text: 'Google answered. A runner is finishing the sign-in…' }
    case 'wrong-account':
      return { ok: false, text: 'Google signed in as a different account from the one you named. Nothing was stored.' }
    case 'not-admin':
      return { ok: false, text: 'You are no longer an owner or admin of the team, so nothing was stored.' }
    case 'not-the-lenders-owner':
      return { ok: false, text: 'That Google account belongs to an agent you do not own, so nothing was stored.' }
    case 'taken':
      return { ok: false, text: 'Someone else already lent that account to the team. Nothing was stored.' }
    case 'denied':
      return { ok: false, text: 'The sign-in was cancelled on Google’s side.' }
    default:
      return { ok: false, text: `The sign-in did not finish (${status}). Try again.` }
  }
}

function LentRow({ row, onWithdraw }: { row: TeamLentCredentialOut; onWithdraw: () => void }) {
  return (
    <li className="flex flex-wrap items-start gap-x-4 gap-y-1 px-4 py-3 text-[13px]" data-testid="team-lent">
      <div className="min-w-0 flex-1">
        <p className="font-medium text-foreground">{row.account || row.name}</p>
        <p className="text-muted-foreground">
          {(row.services ?? []).map((s) => LABEL[s] ?? s).join(', ') || row.provider} · lent by{' '}
          {row.lent_by_name || row.lent_by_email}
          {!row.in_force && ' · not in force: its lender is no longer an owner or admin of the team'}
        </p>
        <p className="text-muted-foreground">
          {(row.machines ?? []).length ? `Opens on ${(row.machines ?? []).join(', ')}` : 'No machine can open it yet'}
          {(row.waiting ?? []).length > 0 && ` · waiting for ${(row.waiting ?? []).join(', ')}`}
        </p>
      </div>
      {row.can_withdraw && (
        <Button variant="outline" size="sm" onClick={onWithdraw}>Withdraw</Button>
      )}
    </li>
  )
}

/** One team, as its members see it: who is in it, the machines its agents run on, and the
 *  accounts lent to it. An owner or admin lends a Google account to every agent at once. */
export function TeamPage(): JSX.Element | null {
  const { workspace: slug = '' } = useParams()
  const [params] = useSearchParams()
  const [team, setTeam] = useState<TeamPageOut | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [account, setAccount] = useState('')
  const [services, setServices] = useState<string[]>(() => servicesFrom('drive,docs,sheets,slides'))
  const [busy, setBusy] = useState(false)
  const [progress, setProgress] = useState<string | null>(null)
  const [status, setStatus] = useState<string | null>(params.get('google'))

  const load = useCallback(() => {
    if (!slug) return
    getTeam(slug).then(setTeam).catch((e: unknown) => setError(e instanceof Error ? e.message : 'Failed to load the team'))
  }, [slug])
  useEffect(load, [load])

  // Back from Google: the runner finishes after this, so follow it, then show the account.
  const returned = params.get('mint')
  useEffect(() => {
    if (!slug || !returned || params.get('google') !== 'pending') return
    let live = true
    void followMint(() => getTeamGoogleLend(slug, returned), (m) => m.status === 'done' || m.status === 'failed')
      .then((end) => {
        if (!live) return
        setStatus(end ? end.outcome || (end.status === 'done' ? 'ok' : 'expired') : 'pending')
        load()
      })
      .catch(() => undefined)
    return () => { live = false }
  }, [slug, returned, params, load])

  if (!slug) return null

  const lend = async (e: FormEvent) => {
    e.preventDefault()
    if (busy || !account.trim()) return
    setBusy(true)
    setError(null)
    try {
      const mint = await lendTeamGoogle(slug, account.trim(), services)
      setProgress(`Asking ${mint.runner || 'a runner'} to prepare the Google sign-in…`)
      const ready = await followMint(() => getTeamGoogleLend(slug, mint.id),
        (m) => Boolean(m.authorize_url) || m.status === 'failed')
      if (!ready?.authorize_url) {
        setProgress(null)
        setError(ready?.detail || 'The runner did not prepare the sign-in in time. Try again.')
        setBusy(false)
        return
      }
      window.location.assign(ready.authorize_url)
    } catch (err) {
      setProgress(null)
      setError(err instanceof Error ? err.message : 'Could not start the Google sign-in')
      setBusy(false)
    }
  }

  const withdraw = async (row: TeamLentCredentialOut) => {
    if (!window.confirm(`Withdraw ${row.account || row.name} from the team? Also remove canopy’s access at myaccount.google.com/connections to be sure no copy is used.`)) return
    try {
      await withdrawTeamLent(slug, row.id)
      load()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not withdraw it')
    }
  }

  const outcome = lendOutcome(status)
  const toggle = (s: string) => setServices((prev) => (prev.includes(s) ? prev.filter((x) => x !== s) : [...prev, s]))

  return (
    <div className="max-w-3xl space-y-6" data-testid="team-page">
      <PageHeader title={team?.name ?? 'Team'} />
      <p className="text-[13px] text-muted-foreground">
        A team is closed: nobody outside it can see into it, including the owners of the workspace it is in.
      </p>
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      {outcome && (
        <p className={`text-sm ${outcome.ok ? 'text-success' : 'text-destructive'}`} data-testid="team-lend-outcome">{outcome.text}</p>
      )}
      {team === null ? (
        !error && <div className="h-16 animate-pulse rounded-lg bg-muted" />
      ) : (
        <>
          <section>
            <h2 className="mb-2 text-sm font-semibold text-foreground">People</h2>
            <ul className="divide-y divide-border rounded-lg border border-border text-[13px]">
              {(team.people ?? []).map((p) => (
                <li key={p.user_id} className="flex gap-4 px-4 py-2">
                  <span className="min-w-0 flex-1 text-foreground">{p.name || p.email}</span>
                  <span className="text-muted-foreground">{p.role}</span>
                </li>
              ))}
            </ul>
            {team.can_manage && (
              <Link to={scopedPath(slug, '/settings/members')} className="mt-1 inline-block text-[13px] text-primary hover:underline">
                Add or remove people and agents
              </Link>
            )}
          </section>
          <section>
            <h2 className="mb-2 text-sm font-semibold text-foreground">Agents</h2>
            {(team.agents ?? []).length === 0 ? (
              <p className="text-[13px] text-muted-foreground">No agents yet.</p>
            ) : (
              <ul className="divide-y divide-border rounded-lg border border-border text-[13px]">
                {(team.agents ?? []).map((a) => (
                  <li key={a.slug} className="flex gap-4 px-4 py-2">
                    <Link to={scopedPath(slug, `/agents/${a.slug}`)} className="min-w-0 flex-1 text-foreground hover:text-primary">{a.name}</Link>
                    <span className="text-muted-foreground">{a.email}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>
          <section>
            <h2 className="mb-2 text-sm font-semibold text-foreground">Machines its agents run on</h2>
            {(team.machines ?? []).length === 0 ? (
              <p className="text-[13px] text-muted-foreground">No machine runs this team’s agents yet.</p>
            ) : (
              <ul className="divide-y divide-border rounded-lg border border-border text-[13px]" data-testid="team-machines">
                {(team.machines ?? []).map((m) => (
                  <li key={m.name} className="flex flex-wrap gap-x-4 px-4 py-2">
                    <span className="min-w-0 flex-1 text-foreground">{m.name}</span>
                    <span className="text-muted-foreground">{m.online ? 'online' : 'offline'} · {m.owner_name}</span>
                    <span className="w-full text-muted-foreground">Runs {(m.agents ?? []).join(', ')}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>
          <section id="lent">
            <h2 className="mb-1 text-sm font-semibold text-foreground">Accounts lent to the team</h2>
            <p className="mb-2 text-[13px] text-muted-foreground">
              Every agent in the team can use these, including agents added later. Only the machines that run the
              team’s agents can open them; nobody can read them in canopy, their lender included.
            </p>
            {(team.lent ?? []).length === 0 ? (
              <p className="text-[13px] text-muted-foreground">Nothing is lent to the team.</p>
            ) : (
              <ul className="divide-y divide-border rounded-lg border border-border">
                {(team.lent ?? []).map((row) => <LentRow key={row.id} row={row} onWithdraw={() => void withdraw(row)} />)}
              </ul>
            )}
            {team.can_manage && (
              <form onSubmit={(e) => void lend(e)} className="mt-4 rounded-lg border border-border bg-card p-5" data-testid="team-lend">
                <label htmlFor="lend-account" className="mb-1 block text-sm font-semibold text-foreground">Lend a Google account</label>
                <p className="mb-3 text-[13px] text-muted-foreground">
                  Your own account, or the account of an agent you own. You sign in to Google yourself.
                </p>
                <Input id="lend-account" type="email" required value={account} onChange={(e) => setAccount(e.target.value)}
                  placeholder="you@example.com" className="mb-3" />
                <div className="mb-3 flex flex-wrap gap-3 text-[13px]">
                  {DELEGATED_SERVICES.map((s) => (
                    <label key={s} className="flex items-center gap-1">
                      <input type="checkbox" checked={services.includes(s)} onChange={() => toggle(s)} /> {LABEL[s]}
                    </label>
                  ))}
                </div>
                {progress && <p className="mb-2 text-[13px] text-muted-foreground">{progress}</p>}
                <Button type="submit" disabled={busy || !account.trim() || services.length === 0}>
                  {busy ? 'Starting…' : 'Sign in to Google'}
                </Button>
              </form>
            )}
          </section>
        </>
      )}
    </div>
  )
}
