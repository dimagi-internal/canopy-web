/** The one flow behind every "Give access" button: one unlock of my vault key (passkey, or
 *  the passphrase prompt) for the lot, then each agent's waiting machines are handed a copy
 *  of its vault key in this browser (`giveAccess`). Used by Your runners and by a fleet's
 *  Agents section, which aims it at ONE machine of the fleet (`only`); canopy-web then
 *  copies that ciphertext to every other machine of the fleet. */
import { useCallback } from 'react'

import type { ZkTargetOut } from '@/api/vault'
import { giveAccess, unlockVaultKey } from './operations'
import { useUnlockPrompt } from './UnlockPrompt'
import type { Unlocked } from './userKey'

export interface GiveAccessOptions {
  /** Grant only the waiting targets this accepts (default: every one). */
  only?: (t: ZkTargetOut) => boolean
  /** Called as each agent is done, so a list can tick it off. */
  onDone?: (slug: string) => void
}

export function useGiveAccess(): {
  run: (agents: readonly string[], opts?: GiveAccessOptions) => Promise<void>
  /** The same unlock prompt, for a page's other vault flows (one form on the page). */
  prompt: ReturnType<typeof useUnlockPrompt>['prompt']
  element: ReturnType<typeof useUnlockPrompt>['element']
} {
  const unlocker = useUnlockPrompt()
  const { prompt } = unlocker
  const run = useCallback(async (agents: readonly string[], opts: GiveAccessOptions = {}) => {
    let me: Unlocked | null = null
    const once = async () => (me = me ?? (await unlockVaultKey(prompt)))
    for (const slug of agents) {
      await (opts.only ? giveAccess(slug, once, opts.only) : giveAccess(slug, once))
      opts.onDone?.(slug)
    }
  }, [prompt])
  return { run, prompt, element: unlocker.element }
}
