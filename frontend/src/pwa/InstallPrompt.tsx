import { useEffect, useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'

// Chrome fires this when the app is installable; the event is not in lib.dom.
interface BeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>
}

/**
 * Android lets us offer installation; iOS does not (you'd dig through the share
 * sheet). Chrome fires `beforeinstallprompt` only when the app QUALIFIES and
 * isn't already installed — so rendering nothing until it fires is exactly
 * right: no button that lies, and it disappears once installed.
 */
export function InstallPrompt(): JSX.Element | null {
  const [deferred, setDeferred] = useState<BeforeInstallPromptEvent | null>(null)

  useEffect(() => {
    const onPrompt = (e: Event) => {
      e.preventDefault() // stop Chrome's own mini-infobar; we place the button
      setDeferred(e as BeforeInstallPromptEvent)
    }
    const onInstalled = () => setDeferred(null)
    window.addEventListener('beforeinstallprompt', onPrompt)
    window.addEventListener('appinstalled', onInstalled)
    return () => {
      window.removeEventListener('beforeinstallprompt', onPrompt)
      window.removeEventListener('appinstalled', onInstalled)
    }
  }, [])

  if (!deferred) return null

  return (
    <Button variant="outline" className="w-full" data-testid="install-prompt"
      onClick={async () => {
        await deferred.prompt()
        await deferred.userChoice
        setDeferred(null) // single-use: the event can't be prompted twice
      }}
    >
      Install Canopy on this device
    </Button>
  )
}
