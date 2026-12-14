import { useEffect, useRef, useState } from 'react'
import type { ZkStateOut } from '@/api/vault'
import { useAuth } from '@/auth/AuthProvider'
import { campaignRotationDue, campaignRotationText, rotateForCampaign } from './campaignRotation'

/**
 * Rotate a vault for its rotation campaign as soon as its page opens here, once per campaign
 * entry, when this person holds a copy of the current key (`campaignRotation.ts`). `state` is
 * the vault's zk state (null until read); `rotate` makes the new key (it unlocks the vault key
 * as any rotation does); `onDone` reloads the page. Returns what to tell the person.
 */
export function useCampaignRotation(state: ZkStateOut | null | undefined, rotate: () => Promise<unknown>,
                                    onDone: () => void): { notice: string | null; error: string | null } {
  const me = useAuth().user?.user_id ?? null
  const tried = useRef<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const entry = state?.rotation?.entry ?? null
  const due = campaignRotationDue(state, me)
  useEffect(() => {
    if (!state || !due || !entry || tried.current === entry) return
    tried.current = entry
    setNotice(campaignRotationText(state))
    setError(null)
    void rotateForCampaign(state, rotate)
      .then(() => { setNotice(null); onDone() })
      .catch((e: unknown) => setError(`The key was not changed: ${e instanceof Error ? e.message : String(e)}`))
  }, [state, due, entry, rotate, onDone])
  return { notice, error }
}
