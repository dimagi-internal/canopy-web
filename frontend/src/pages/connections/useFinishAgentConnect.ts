import { useEffect, useRef, useState } from 'react'
import { getShareState, type ShareStateOut } from '@/api/connections'
import { ApiError } from '@/api/problem'
import { chooseRecipients, ShareRefused, type ShareChoice, type Trust } from '@/vault/connectionShare'
import { failureMessage, outcomeOf, reportConnect, type ConnectOutcome, type ConnectStep, type ConnectTrigger } from '@/vault/connectReport'
import {
  autoChoice, onlyUnvouched, openOwned, ownerAgentMachines, putOwnerShare, reviewShare, vouchForMachines, type Unvouched,
} from '@/vault/ownerShare'
import { useVaultUnlock } from '@/vault/useVaultUnlock'
import type { Unlocked } from '@/vault/userKey'

/**
 * Where finishing an agent's own connect stands, with what each step needs carried on it:
 *  - `storing`: working (the passkey prompt may be open);
 *  - `tap`: the browser wouldn't open the passkey prompt with no tap; one tap finishes;
 *  - `confirm`: only machines nobody has vouched for are in the way; the owner confirms they are
 *    the agent's (`machines`), or finishes on the ones already vouched for (`partial`);
 *  - `stored`: done; `webSealed` when canopy-web was named in what was stored;
 *  - `ask`: a decision only the connection's page can take; `none`: no machine of the agent's yet;
 *  - `failed`: it stopped, `error` says why in the browser's own words.
 */
export type Finish =
  | { kind: 'storing' }
  | { kind: 'tap' }
  | { kind: 'confirm'; machines: Unvouched[]; partial: boolean; s: ShareStateOut; choice: ShareChoice; trust: Trust; error?: string }
  | { kind: 'stored'; webSealed: boolean }
  | { kind: 'ask' }
  | { kind: 'none' }
  | { kind: 'failed'; error: string }

/** Every kind but `storing` and `stored` leaves the agent unconnected if the page is left. */
export const unfinished = (f: Finish | null): boolean => !!f && f.kind !== 'storing' && f.kind !== 'stored'

const stale = (e: unknown) => e instanceof ApiError && (e.code === 'statement_stale' || e.code === 'zk_value_changed')

/**
 * Finish connecting an agent: open the sign-in with the owner's vault key and store it for that
 * agent alone, through the same functions as the connection's page (`vault/ownerShare`).
 *
 * ONE passkey touch for the whole finish: the key opened on arrival (or by the first tap) is held
 * in a ref for this page only (never state, never rendered, never sent) and reused for confirming
 * machines and for storing. Confirming needs a recent step-up; if the person took longer than it
 * lasts, the API client's step-up middleware asks for one touch and retries, so nothing here asks
 * twice.
 *
 * `onState` gets each fresh read of the connection's row.
 */
export function useFinishAgentConnect(id: string, onState: (s: ShareStateOut) => void) {
  const vault = useVaultUnlock()
  const held = useRef<Unlocked | null>(null)
  const [finish, setFinish] = useState<Finish | null>(null)
  useEffect(() => () => { held.current = null }, [id])

  const report = (step: ConnectStep, trigger: ConnectTrigger, outcome: ConnectOutcome, agent: string,
                  extra: { error?: unknown; machines?: string[] } = {}) =>
    reportConnect({ key: id, agent, step, trigger, outcome, ...extra })

  async function key(auto: boolean): Promise<Unlocked> {
    held.current = held.current ?? await vault.unlock({ passkeyOnly: auto })
    return held.current
  }

  async function reread(): Promise<ShareStateOut> {
    const s = await getShareState(id)
    onState(s)
    return s
  }

  /** Open and store. `auto`: the arrival try, which never opens the passphrase dialog by itself and
   *  works from the row it was given; a tap reads the row again first. A stale statement is read
   *  again and tried once more on its own. */
  async function store(first: ShareStateOut, auto: boolean) {
    setFinish({ kind: 'storing' })
    const trigger: ConnectTrigger = auto ? 'arrival' : 'tap'
    const agent = first.owner_agent?.slug ?? ''
    let step: ConnectStep = 'unlock'
    try {
      let s = auto ? first : await reread()
      const me = await key(auto)
      for (let retried = false; ; retried = true) {
        try {
          step = 'open'
          const opened = await openOwned(s, me)
          step = 'review'
          const picked = autoChoice(s, opened.statement)
          if (picked.kind === 'ask') {
            report(step, trigger, 'needs_decision', agent)
            return setFinish({ kind: 'ask' })
          }
          const { choice } = picked
          const verdict = reviewShare(s, choice, opened.trust, opened.statement)
          const machines = verdict === 'ask' ? onlyUnvouched(s, choice, opened.trust, opened.statement) : null
          if (machines) {
            report(step, trigger, 'needs_vouch', agent, { machines: machines.map((m) => m.runnerName) })
            const partial = chooseRecipients(s, choice, opened.trust).length > 1
            return setFinish({ kind: 'confirm', machines, partial, s, choice, trust: opened.trust })
          }
          if (verdict !== 'ready') {
            report(step, trigger, verdict === 'none' ? 'no_machines' : 'needs_decision', agent)
            return setFinish({ kind: verdict })
          }
          step = 'store'
          await putOwnerShare(s, me, choice, opened.trust)
          report(step, trigger, 'ok', agent, { machines: ownerAgentMachines(s) })
          await reread().catch(() => undefined) // what was stored stands; the page only loses its latest facts
          return setFinish({ kind: 'stored', webSealed: !!choice.canopyWeb })
        } catch (e) {
          if (retried || !stale(e)) throw e
          s = await reread()
        }
      }
    } catch (e) {
      if (e instanceof ShareRefused) {
        report(step, trigger, 'needs_decision', agent, { error: e })
        return setFinish({ kind: 'ask' })
      }
      report(step, trigger, outcomeOf(e), agent, { error: e })
      // On arrival, a browser that wants a tap before it shows the passkey prompt is not a failure.
      if (auto && step === 'unlock' && e instanceof DOMException && e.name === 'NotAllowedError') return setFinish({ kind: 'tap' })
      setFinish({ kind: 'failed', error: failureMessage(e, trigger) })
    }
  }

  /** The owner confirms these machines are the agent's: vouch with the key already open, then store
   *  again, now reaching them. */
  async function confirm() {
    if (finish?.kind !== 'confirm') return
    const was = finish
    const agent = was.s.owner_agent?.slug ?? ''
    setFinish({ kind: 'storing' })
    try {
      await vouchForMachines(was.s, await key(false), was.machines)
      report('vouch', 'tap', 'ok', agent, { machines: was.machines.map((m) => m.runnerName) })
    } catch (e) {
      report('vouch', 'tap', outcomeOf(e), agent, { error: e })
      return setFinish({ ...was, error: failureMessage(e, 'tap') })
    }
    await store(was.s, false)
  }

  /** Store for the machines already vouched for, leaving the rest out until someone vouches. */
  async function withoutThem() {
    if (finish?.kind !== 'confirm') return
    const was = finish
    setFinish({ kind: 'storing' })
    try {
      await putOwnerShare(was.s, await key(false), was.choice, was.trust)
      report('store', 'tap', 'ok', was.s.owner_agent?.slug ?? '', { machines: ownerAgentMachines(was.s) })
      await reread().catch(() => undefined)
      setFinish({ kind: 'stored', webSealed: !!was.choice.canopyWeb })
    } catch (e) {
      setFinish({ ...was, error: failureMessage(e, 'tap') })
    }
  }

  return { finish, store, confirm, withoutThem, element: vault.element }
}
