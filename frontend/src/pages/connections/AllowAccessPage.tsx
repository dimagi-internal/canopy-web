import { useEffect, useState, type JSX } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { getCsrfToken } from '@/api/base'
import { connectionStartAction, listMyConnections } from '@/api/connections'
import { safeReturnTo } from './ShareConnectionPage'

/**
 * The lengths offered, as three big choices. `minutes` is what the start receives (apps/connections/views.py).
 * A week is chosen unless the person picks another: an hour meant a rep was asked again every hour.
 */
export const GRANT_CHOICES: readonly { label: string; minutes: number }[] = [
  { label: '1 day', minutes: 24 * 60 },
  { label: '7 days', minutes: 7 * 24 * 60 },
  { label: '30 days', minutes: 30 * 24 * 60 },
]
export const DEFAULT_GRANT_MINUTES = 7 * 24 * 60
/** The server's limits (`apps/connections/temporary.py::SHORTEST_GRANT`, `LONGEST_GRANT`), which it checks again. */
export const SHORTEST_GRANT_MINUTES = 5
export const LONGEST_GRANT_MINUTES = 30 * 24 * 60

/** "Saturday, December 5": the day a grant of `minutes` from `now` ends, in the viewer's own time. */
export function endsAt(minutes: number, now: Date = new Date()): string {
  return new Date(now.getTime() + minutes * 60_000).toLocaleString(undefined, {
    weekday: 'long', month: 'long', day: 'numeric', ...(minutes < 24 * 60 ? { hour: 'numeric', minute: '2-digit' } : {}),
  })
}

function titleOf(provider: string): string {
  return provider ? provider[0].toUpperCase() + provider.slice(1) : 'the account'
}

/**
 * "Use your Salesforce here" (`/w/:workspace/connections/:provider/allow`): where a person allows their own
 * account for their screens and apps in this workspace, for a length they choose. canopy's start of such a
 * grant sends any link here (apps/connections/views.py), and only this page's form, a CSRF-checked POST,
 * starts one; the provider's own sign-in comes next and lands back on `return_to`.
 *
 * Built for a phone first: one sentence, three big choices, one full-width button. What canopy does with
 * the sign-in is stated in full under "How this works" (folded, never removed).
 */
export function AllowAccessPage(): JSX.Element {
  const { workspace = '', provider = '' } = useParams()
  const [params] = useSearchParams()
  const returnTo = safeReturnTo(params.get('return_to'))
  const [title, setTitle] = useState(titleOf(provider))
  const [minutes, setMinutes] = useState<number>(DEFAULT_GRANT_MINUTES)

  useEffect(() => {
    let cancelled = false
    listMyConnections()
      .then((v) => {
        const known = v.providers.find((p) => p.name === provider)
        if (!cancelled && known) setTitle(known.title)
      })
      .catch(() => { /* the name from the address will do */ })
    return () => { cancelled = true }
  }, [provider])

  return (
    // pb-28: room under the page for the site-wide floating "Canopy AI" button, so it never covers the form
    <div className="mx-auto max-w-md space-y-5 pb-28" data-testid="allow-access">
      <div className="space-y-1.5">
        <h1 className="text-xl font-semibold text-foreground">Use your {title} here</h1>
        <p className="text-sm text-foreground-secondary">
          Sign in to {title} once, and the pages and apps in this workspace read it as you.
        </p>
      </div>
      <form method="post" action={connectionStartAction(provider, workspace)} className="space-y-5">
        <input type="hidden" name="csrfmiddlewaretoken" value={getCsrfToken()} />
        <input type="hidden" name="temporary" value="1" />
        <input type="hidden" name="for_screens" value="1" />
        <input type="hidden" name="return_to" value={returnTo} />
        <input type="hidden" name="minutes" value={String(minutes)} />
        <fieldset className="space-y-2">
          <legend className="mb-2 text-sm font-medium text-foreground">For how long?</legend>
          <div className="grid grid-cols-3 gap-2">
            {GRANT_CHOICES.map((c) => (
              <label key={c.minutes}
                className={`flex cursor-pointer items-center justify-center rounded-lg border px-2 py-3 text-sm font-medium transition-colors ${
                  minutes === c.minutes ? 'border-primary bg-primary/10 text-foreground' : 'border-border bg-card text-foreground-secondary hover:bg-muted'
                }`}>
                <input type="radio" name="length" className="sr-only" checked={minutes === c.minutes}
                  onChange={() => setMinutes(c.minutes)} />
                {c.label}
              </label>
            ))}
          </div>
          <p className="text-[13px] text-muted-foreground">Until {endsAt(minutes)}. You can end it sooner in Settings → Connections.</p>
        </fieldset>
        <div className="space-y-3">
          <button type="submit"
            className="w-full rounded-lg bg-primary px-4 py-3 text-sm font-semibold text-primary-foreground hover:bg-primary/90">
            Continue to {title}
          </button>
          <Link to={returnTo} className="block text-center text-sm text-muted-foreground hover:text-foreground">Not now</Link>
        </div>
      </form>
      <details className="text-[13px] text-muted-foreground">
        <summary className="cursor-pointer select-none">How this works</summary>
        <p className="mt-2">
          Until then canopy holds your {title} sign-in and can use it; it uses it only for the pages and apps
          you open here. When the time is up, canopy ends it at {title} and deletes it. You can end it sooner
          in Settings → Connections.
        </p>
      </details>
    </div>
  )
}
