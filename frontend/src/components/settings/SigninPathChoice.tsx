import { useEffect, useState } from 'react'
import type { BrowserHomeApp } from '@/api/workspaceApps'
import { myChoices, type Choices, type SigninPath } from '@/connections/choices'
import { myExtension } from '@/connections/credentialSource'
import type { ExtensionClient } from '@/ext/extensionClient'
import { ExtensionSignins, installUrl } from './ExtensionSignins'

/** The two ways, said the same way wherever the choice is shown. */
export const SIGNIN_PATHS: Record<SigninPath, { label: string; hint: string }> = {
  canopy_web: {
    label: 'Through canopy-web',
    hint: 'Allow Google or Salesforce when an app asks. Works on any computer or phone.',
  },
  extension: {
    label: 'Through the Dimagi Canopy extension',
    hint: "Sign in once per computer, in the extension. canopy-web holds no sign-in of yours; a computer without the extension uses canopy-web's way.",
  },
}

/** Where the choice is made. Settings says this instead of offering it. */
export const CHANGE_IN_EXTENSION = "Change this in the Dimagi Canopy extension's side panel."

/**
 * "How your apps reach Google and Salesforce" (`signin_path`, kept on canopy-web in `connections/choices.ts`).
 *
 * The person chooses it explicitly, in the extension's side panel (`ext/ExtPanelPage.tsx`, `editable`): the
 * two ways, and with the extension chosen, this computer's sign-ins with Sign in / Sign out (`ExtensionSignins`).
 * Settings → Connections shows the same thing read-only (no radio, no buttons) and says where to change it,
 * with the install link when the extension isn't on this computer. One component, so the two never disagree.
 */
export function SigninPathChoice({ editable, apps = [], client = myExtension, extensionStatus }: {
  editable: boolean
  apps?: readonly BrowserHomeApp[]
  client?: ExtensionClient
  /** Replaces the extension's sign-in rows (tests). */
  extensionStatus?: React.ReactNode
}) {
  const [choices, setChoices] = useState<Choices>(() => myChoices.snapshot())
  const [error, setError] = useState('')
  useEffect(() => {
    const off = myChoices.subscribe(setChoices)
    // Whatever is current once read: a pick made before the read answered stands.
    void myChoices.ready().then(() => setChoices(myChoices.snapshot()))
    return off
  }, [])
  const path = choices.signin_path
  const pick = (v: SigninPath) => {
    setError('')
    myChoices.setSigninPath(v).catch((e) => setError(e instanceof Error ? e.message : 'Could not save your choice.'))
  }
  const signins = path === 'extension' && (extensionStatus ?? (
    <ExtensionSignins client={client} readOnly={!editable} extensionIds={choices.extension_ids ?? []}
      signins={choices.browser_signins ?? []} apps={apps} />
  ))

  return (
    <fieldset className="space-y-2" data-testid="signin-path">
      <legend className="text-[13px] font-semibold text-foreground">How your apps reach Google and Salesforce</legend>
      {error && <p className="text-[12px] text-destructive">{error}</p>}
      {editable ? (
        (Object.keys(SIGNIN_PATHS) as SigninPath[]).map((v) => (
          <label key={v} className="flex cursor-pointer items-start gap-2 text-sm">
            <input type="radio" name="signin-path" value={v} checked={path === v} onChange={() => pick(v)} className="mt-1" />
            <span>
              <span className="text-foreground">{SIGNIN_PATHS[v].label}</span>
              <span className="block text-[12px] text-muted-foreground">{SIGNIN_PATHS[v].hint}</span>
            </span>
          </label>
        ))
      ) : (
        <div className="text-sm" data-testid="signin-path-chosen">
          <span className="text-foreground">{SIGNIN_PATHS[path].label}</span>
          <span className="block text-[12px] text-muted-foreground">{SIGNIN_PATHS[path].hint}</span>
          <span className="block text-[12px] text-muted-foreground" data-testid="change-in-extension">
            {CHANGE_IN_EXTENSION}{' '}
            {path === 'canopy_web' && <InstallLinkIfAbsent client={client} ids={choices.extension_ids ?? []} />}
          </span>
        </div>
      )}
      {signins}
    </fieldset>
  )
}

/** "Install the extension", only when it isn't on this computer (with the extension chosen, `ExtensionSignins` says so). */
function InstallLinkIfAbsent({ client, ids }: { client: ExtensionClient; ids: readonly string[] }) {
  const [absent, setAbsent] = useState(false)
  useEffect(() => {
    let live = true
    client.signinStatus().then(() => live && setAbsent(false), () => live && setAbsent(true))
    return () => { live = false }
  }, [client])
  const url = installUrl(ids)
  if (!absent || !url) return null
  return <a href={url} target="_blank" rel="noreferrer" className="underline" data-testid="install-extension">Install the extension</a>
}
