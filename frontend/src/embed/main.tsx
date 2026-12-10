import { createRoot } from 'react-dom/client'

import '../index.css'
import { EmbedApp } from './EmbedApp'
import { EmbedAppPage } from './EmbedAppPage'
import { SignOffFrame } from './SignOffFrame'
import { createHostLink, type EmbedBootstrap } from './hostLink'
import { applyFrameTheme } from './theme'

/**
 * Entry point for the widget's iframe.
 *
 * Deliberately NOT the app's entry: no router, no AuthProvider, no service
 * worker, no PWA registration. A widget that registered canopy's service
 * worker inside a third-party page would drag the whole SPA in with it — the
 * failure where an iframe renders the entire app inside itself.
 *
 * `window.CANOPY_EMBED` is injected by the server that rendered the shell
 * (apps/embedding/views_embed.py), which is the only party that can be trusted to
 * say which origins may talk to this frame — the host is the one being
 * authenticated, so a list it supplied would authenticate nothing.
 */

declare global {
  interface Window {
    CANOPY_EMBED?: EmbedBootstrap
  }
}

const bootstrap = window.CANOPY_EMBED
const mount = document.getElementById('canopy-widget-boot')

if (!mount) {
  // The shell always provides it; if it is missing, the shell and this bundle
  // have drifted and silence would be the worst outcome.
  console.error('canopy embed: no mount point in the shell')
} else if (!bootstrap?.app || !Array.isArray(bootstrap.origins)) {
  // Fail visibly rather than open a frame that will accept messages from
  // anywhere: with no origin list there is nothing to validate against.
  mount.textContent = 'This widget is not configured correctly.'
} else {
  const link = createHostLink(bootstrap)
  // The host's theme, applied to canopy's own document — the only way any host
  // styling reaches the panel. Here rather than in EmbedApp because it is a
  // property of the document, not of a conversation: it must hold on the
  // picker and the error screen too. A host that sends nothing leaves the
  // panel exactly as it always was.
  link.waitForInit().then((init) => applyFrameTheme(init.theme)).catch(() => undefined)
  link.onThemeChanged((theme) => applyFrameTheme(theme))
  // `/embed/sign-off` (canopy.signOff): one site sign-off, no chat.
  // `/embed/app` (canopy.mountApp): one page of a workspace app, no chat.
  createRoot(mount).render(
    bootstrap.view === 'sign-off' && bootstrap.sign_off
      ? <SignOffFrame link={link} app={bootstrap.app} signOffId={bootstrap.sign_off} />
      : bootstrap.view === 'app' && bootstrap.workspace && bootstrap.app_key && bootstrap.page
        ? <EmbedAppPage link={link} site={bootstrap.app} workspace={bootstrap.workspace}
                        appKey={bootstrap.app_key} page={bootstrap.page} />
        : <EmbedApp link={link} app={bootstrap.app} />,
  )
}
