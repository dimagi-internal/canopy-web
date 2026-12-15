import { useEffect, useState, type JSX, type ReactNode } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'
import { useAuth } from '@/auth/AuthProvider'
import { inviteSignupHref, loginHref } from '@/auth/loginHref'
import { getCsrfToken } from '@/api/base'
import { acceptInvite, previewInvite, type InvitePreviewOut } from '@/api/workspaces'
import { scopedPath } from '../lib/scopedLinks'
import { memberRoleWord } from '@/lib/workspaceRoles'
import { ApiError } from '@/api/problem'

type ViewState =
  | { kind: 'loading' }
  | { kind: 'error'; message: string }
  | { kind: 'mismatch' }
  | { kind: 'preview'; preview: InvitePreviewOut }

const TERMINAL_MESSAGE: Record<string, string> = {
  expired: 'This invite link has expired. Ask the workspace owner to send you a new one.',
  revoked: 'This invite has been revoked.',
  accepted: 'This invite has already been accepted.',
}

function Centered({ children }: { children: ReactNode }): JSX.Element {
  return (
    <div className="flex min-h-[60vh] items-center justify-center px-6">
      <div className="max-w-md w-full rounded-xl border border-border bg-card p-8 text-center">
        {children}
      </div>
    </div>
  )
}

/** What the invite is to: the workspace at a role, or, for an app member, the apps they will use. */
function InvitedTo({ preview }: { preview: InvitePreviewOut }): JSX.Element {
  const apps = preview.apps ?? []
  if (apps.length > 0) {
    return (
      <>
        <h1 className="mb-2 text-lg font-semibold text-foreground">
          You&apos;ve been invited to use {apps.map((a) => a.label).join(', ')}
        </h1>
        <p className="mb-6 text-sm text-muted-foreground">
          in {preview.workspace_display_name} on Canopy. You will see {apps.length === 1 ? 'that app' : 'those apps'} and
          nothing else of the workspace.
        </p>
      </>
    )
  }
  return (
    <>
      <h1 className="mb-2 text-lg font-semibold text-foreground">
        You&apos;ve been invited to {preview.workspace_display_name}
      </h1>
      <p className="mb-6 text-sm text-muted-foreground">
        as <span className="capitalize">{memberRoleWord(preview.role)}</span>
      </p>
    </>
  )
}

export function InviteAcceptPage(): JSX.Element | null {
  const { token } = useParams()
  const auth = useAuth()
  const navigate = useNavigate()
  const [state, setState] = useState<ViewState>({ kind: 'loading' })
  const [accepting, setAccepting] = useState(false)

  useEffect(() => {
    if (!token) return
    let cancelled = false
    setState({ kind: 'loading' })
    previewInvite(token)
      .then((preview) => {
        if (!cancelled) setState({ kind: 'preview', preview })
      })
      .catch((e: unknown) => {
        if (cancelled) return
        setState({ kind: 'error', message: e instanceof Error ? e.message : 'This invite could not be found.' })
      })
    return () => {
      cancelled = true
    }
  }, [token])

  async function handleAccept() {
    if (!token) return
    setAccepting(true)
    try {
      const ws = await acceptInvite(token)
      // An app member of one app lands in it: it is all of the workspace they can open.
      const apps = state.kind === 'preview' ? (state.preview.apps ?? []) : []
      navigate(scopedPath(ws.slug, apps.length === 1 ? `/apps/${apps[0].key}` : ''), { replace: true })
    } catch (e) {
      if (e instanceof ApiError && e.status === 403) {
        setState({ kind: 'mismatch' })
      } else {
        setState({
          kind: 'error',
          message: e instanceof Error ? e.message : 'Failed to accept the invite.',
        })
      }
    } finally {
      setAccepting(false)
    }
  }

  if (!token) return null

  if (state.kind === 'loading') {
    return (
      <Centered>
        <p className="text-sm text-muted-foreground">Loading invite…</p>
      </Centered>
    )
  }

  if (state.kind === 'error') {
    return (
      <Centered>
        <h1 className="mb-2 text-lg font-semibold text-foreground">Invite not available</h1>
        <p className="text-sm text-muted-foreground">{state.message}</p>
      </Centered>
    )
  }

  if (state.kind === 'mismatch') {
    const signedInAs = auth.status === 'authenticated' ? auth.user.email : 'a different account'
    const csrfToken = getCsrfToken()
    return (
      <Centered>
        <h1 className="mb-2 text-lg font-semibold text-foreground">Different address</h1>
        <p className="text-sm text-muted-foreground">
          This invite is bound to a different email address than the one you&apos;re signed in
          as ({signedInAs}). Sign out and sign back in with the invited address to accept it.
        </p>
        <form method="post" action="/accounts/logout/" className="mt-4 inline-block">
          <input type="hidden" name="csrfmiddlewaretoken" value={csrfToken} />
          <Button type="submit">Sign out</Button>
        </form>
      </Centered>
    )
  }

  const { preview } = state

  if (preview.status !== 'pending') {
    return (
      <Centered>
        <h1 className="mb-2 text-lg font-semibold text-foreground">Invite not available</h1>
        <p className="text-sm text-muted-foreground">
          {TERMINAL_MESSAGE[preview.status] ?? 'This invite is no longer valid.'}
        </p>
      </Centered>
    )
  }

  const currentPath = `/invite/${token}`

  if (auth.status !== 'authenticated') {
    return (
      <Centered>
        <InvitedTo preview={preview} />
        <a
          href={loginHref(currentPath)}
          className="inline-block rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90"
        >
          Sign in to accept
        </a>
        <p className="mt-4 text-xs text-muted-foreground">
          No Google account?{' '}
          <a href={inviteSignupHref(token)} className="font-medium text-primary hover:underline">
            Create a password account
          </a>{' '}
          for {preview.email_hint} — it asks for a second factor too.
        </p>
      </Centered>
    )
  }

  return (
    <Centered>
      <InvitedTo preview={preview} />
      <Button onClick={() => void handleAccept()} disabled={accepting}>
        {accepting ? 'Accepting…' : 'Accept invite'}
      </Button>
    </Centered>
  )
}
