import { useEffect, useMemo, useRef, useState } from 'react'
import { getShareState, removeGrant, removeTeam, type ShareStateOut } from '@/api/connections'
import { ApiError } from '@/api/problem'
import { changedEndorser, ShareRefused, trustFor, type OpenedAccount, type Trust } from '@/vault/connectionShare'
import { nextShare, openOwned, putOwnerShare, unvouchedMachines, vouchForMachines, type ShareChange, type Signed, type Unvouched } from '@/vault/ownerShare'
import { makeFirstKey } from '@/vault/agentKeyOps'
import { pinPerson, type Endorser } from '@/vault/trust'
import type { Unlocked } from '@/vault/userKey'
import { useVaultUnlock } from '@/vault/useVaultUnlock'

export const NOT_YOURS = "This connection isn't yours to share."
export const CHANGED = 'This connection changed in another tab or computer. Loading it again.'
export const RELOCK = 'Unlock your vault key and try again.'
const CANNOT_OPEN = "You can't open this connection's sharing right now."
/** What a refusal asks of the owner, shown as they can act on it rather than as "reconnect". */
const ASKS_THE_OWNER = new Set(['key-changed', 'too-many', 'server-key', 'server-unavailable', 'not-v3', 'policy'])
const RELOCKS = new Set(['no-scalar', 'bad-owner-key', 'no-rsa'])

/** The connection opened with the owner's key: the account it holds, the statement they last signed
 *  (verified by `openForOwner`: the only source of earlier choices) and whom this browser trusts for it. */
export interface Opened { account: OpenedAccount; statement: Signed; trust: Trust }

const stale = (e: unknown) => e instanceof ApiError && (e.code === 'statement_stale' || e.code === 'zk_value_changed')

/** "sam@x.org's vault key changed …": a person's key this browser trusted changed, so nothing is sealed for them. */
export function changedWords(who: Endorser): string {
  return `${who.email || 'Someone'}’s vault key changed since this browser last trusted it. Confirm with them before sharing: nothing was sent.`
}

/** The slugs of the agents `change` adds: those it names, or every agent of the team it adds. */
function addedSlugs(state: ShareStateOut, change: ShareChange): Set<string> {
  const ids = new Set(change.addAgents ?? [])
  const team = change.addTeam ? (state.teams ?? []).find((t) => t.slug === change.addTeam) : undefined
  return new Set([
    ...state.agents.filter((a) => ids.has(a.id)).map((a) => a.slug),
    ...(team?.agents ?? []).map((a) => a.slug),
  ])
}

/**
 * One connection's sharing, as its page drives it (`ConnectionPage`).
 *
 * The page reads who has it from the server alone (`getShareState`): nothing is unlocked to look. Taking an agent
 * or a team off is the server's, at once, with no passkey (`remove`). Adding someone, changing the computers or
 * canopy-web (`apply`), or confirming the computers an agent runs on (`startConfirm`, then `vouch`) is what unlocks:
 * the first one asks for the passkey, opens the connection in this browser, signs and seals at once
 * (`vault/ownerShare.nextShare`). The unlocked key is then held in a ref
 * for this page only (never state, never rendered, never sent), so later changes ask for nothing more; a step-up
 * that has lapsed is asked again by the API client's middleware.
 */
export function useConnectionShare(id: string) {
  const vault = useVaultUnlock()
  const me = useRef<Unlocked | null>(null)
  // Whom the owner accepted here: pinned too, but this holds while storage does not.
  const accepted = useRef<Set<string>>(new Set())
  const [state, setStateNow] = useState<ShareStateOut | null>(null)
  const [opened, setOpenedNow] = useState<Opened | null>(null)
  // The latest of each, for a step that runs after another changed them (vouch, then share again).
  const latest = useRef<{ state: ShareStateOut | null; opened: Opened | null }>({ state: null, opened: null })
  const setState = (s: ShareStateOut) => { latest.current.state = s; setStateNow(s) }
  const setOpened = (o: Opened | null) => { latest.current.opened = o; setOpenedNow(o) }
  const [loadError, setLoadError] = useState('')
  const [notYours, setNotYours] = useState(false)
  const [notOwnerKey, setNotOwnerKey] = useState('')
  const [unsafe, setUnsafe] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [dropped, setDropped] = useState<string[]>([])
  // "Confirm computers" is open: the key is unlocked and the page lists the machines to confirm.
  const [confirming, setConfirming] = useState(false)
  // The machines left out only because nobody vouched for them; known once the connection is opened.
  const unvouched = useMemo(
    () => (state && opened ? unvouchedMachines(state, nextShare(state, opened.statement).choice, opened.trust) : []),
    [state, opened])

  useEffect(() => {
    let cancelled = false
    getShareState(id)
      .then((s) => !cancelled && setState(s))
      .catch((e: unknown) => {
        if (cancelled) return
        if (e instanceof ApiError && e.code === 'not_the_owner_key') setNotOwnerKey(e.detail || NOT_YOURS)
        else if (e instanceof ApiError && e.status === 404) setNotYours(true)
        else if (e instanceof ApiError && e.status === 403) setLoadError(e.detail ? `${CANNOT_OPEN} ${e.detail}` : CANNOT_OPEN)
        else setLoadError(e instanceof Error ? e.message : 'Could not read this connection.')
      })
    return () => { cancelled = true; me.current = null }
  }, [id])

  async function open(s: ShareStateOut, key: Unlocked): Promise<Opened> {
    const { account, statement, trust } = await openOwned(s, key, accepted.current)
    const o = { account, statement, trust }
    setOpened(o)
    setDropped(nextShare(s, statement).dropped)
    return o
  }

  /** The key, unlocked once for this page, and the connection opened with it. Null (with what to show set)
   *  when it could not be: the passkey was refused, or the connection can't be opened safely. */
  async function unlocked(s: ShareStateOut): Promise<{ key: Unlocked; o: Opened } | null> {
    try {
      const key = me.current ?? await vault.unlock()
      me.current = key
      try {
        return { key, o: latest.current.opened ?? await open(s, key) }
      } catch (e) {
        // Without the RSA key this unlock should have opened, unlocking again is the fix, not a reconnect.
        if (e instanceof ShareRefused && e.code !== 'no-rsa') {
          setUnsafe(true)
          return null
        }
        throw e
      }
    } catch (e) {
      me.current = null
      setError(e instanceof Error ? e.message : 'Could not unlock your vault key.')
      return null
    }
  }

  // One change at a time: a second click while one is under way does nothing.
  const working = useRef(false)
  async function run<T>(step: () => Promise<T>, otherwise: T): Promise<T> {
    if (working.current) return otherwise
    working.current = true
    setBusy(true)
    setError('')
    setNotice('')
    try {
      return await step()
    } finally {
      working.current = false
      setBusy(false)
    }
  }

  /** Sign and seal `change` now, with the passkey the first time. A stale read is read again and tried once more,
   *  with the key in hand. True once it is stored. */
  async function share(change: ShareChange): Promise<boolean> {
    const state = latest.current.state
    if (!state) return false
    try {
      const got = await unlocked(state)
      if (!got) return false
      let { o } = got
      let s = state
      for (let retried = false; ; retried = true) {
        const next = nextShare(s, o.statement, change)
        // A first share has to reach someone; once shared, a statement naming nobody is how the last one goes.
        const { choice } = next
        if (!o.statement && !choice.agents.length && !choice.myComputers.length && !choice.canopyWeb) return false
        const changed = changedEndorser(o.trust, next.choice)
        if (changed) {
          setError(changedWords(changed))
          return false
        }
        try {
          await putOwnerShare(s, got.key, next.choice, o.trust, next.teams, next.add)
          break
        } catch (e) {
          if (!stale(e) || retried) throw e
          setNotice(CHANGED)
          s = await getShareState(s.id)
          setState(s)
          o = await open(s, got.key)
        }
      }
      let fresh = await getShareState(s.id)
      // The same touch makes the first vault key of each agent that has none and that this person
      // may make it for (`vault_setup`), so a fleet charter reaches its secrets too. Best effort:
      // the share is stored either way.
      const failed = await setUpVaults(fresh, got.key)
      if (fresh.vault_setup?.length) fresh = await getShareState(s.id)
      setState(fresh)
      await open(fresh, got.key)
      setNotice(failed.length ? `Shared. ${failed.join(', ')}’s vault could not be set up here: open the agent’s `
        + 'vault settings to set it up.' : '')
      return true
    } catch (e) {
      if (e instanceof ShareRefused && RELOCKS.has(e.code)) {
        me.current = null
        setOpened(null)
        setError(RELOCK)
      } else if (e instanceof ShareRefused && !ASKS_THE_OWNER.has(e.code)) setUnsafe(true)
      else setError(e instanceof Error ? e.message : 'Could not share this connection.')
      return false
    }
  }

  /** Make the first vault key of each of `state.vault_setup`, with the key this share unlocked. The
   *  slugs it could not set up. */
  async function setUpVaults(state: ShareStateOut, key: Unlocked): Promise<string[]> {
    const failed: string[] = []
    for (const slug of state.vault_setup ?? []) {
      try {
        await makeFirstKey(slug, () => Promise.resolve(key))
      } catch {
        failed.push(slug)
      }
    }
    return failed
  }

  /** Share `change`. An add that leaves an agent it added unable to use it (nobody vouched for the machines it runs
   *  on) goes straight on to confirming them, with the key already unlocked: the list must not look done. */
  const apply = (change: ShareChange = {}) => run(async () => {
    const before = latest.current.state
    const ok = await share(change)
    if (ok && before && (change.addAgents?.length || change.addTeam)) {
      const added = addedSlugs(before, change)
      if ((latest.current.state?.unreachable ?? []).some((u) => u.reason === 'unvouched' && added.has(u.agent))) {
        setConfirming(true)
      }
    }
    return ok
  }, false)

  /** "Confirm computers": unlock once (the passkey) and open the connection, so the page can list the machines
   *  nobody vouched for, by name and fingerprint, for the owner to confirm (`vouch`). */
  const startConfirm = () => run(async () => {
    const s = latest.current.state
    if (s && await unlocked(s)) setConfirming(true)
  }, undefined)
  const stopConfirm = () => setConfirming(false)

  /** Read the connection again after a change the server made; the opened statement still holds. */
  async function reread(): Promise<ShareStateOut> {
    const fresh = await getShareState(id)
    setState(fresh)
    return fresh
  }

  /** Take an agent (by slug) or a team off, at once and with no passkey. */
  const remove = (kind: 'agent' | 'team', slug: string) => run(async () => {
    try {
      await (kind === 'team' ? removeTeam(id, slug) : removeGrant(id, slug))
      await reread()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not take it off.')
    }
  }, undefined)

  /** What an agent or a team may do changes at once, with no passkey (a guardrail, not the account's limit). */
  const changeTools = (change: () => Promise<unknown>) => run(async () => {
    try {
      await change()
      await reread()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not change what it may do.')
    }
  }, undefined)

  /** The owner read this person's name and fingerprint and accepted them: pin them, as everywhere else, then
   *  share again, so the machines they vouch for receive it. */
  const trustVoucher = (voucher: Endorser) => run(async () => {
    const { state, opened } = latest.current
    if (!state || !opened || !me.current) return
    try {
      pinPerson(voucher.by, voucher.jkt, voucher.email)
      accepted.current.add(voucher.by)
      setOpened({ ...opened, trust: await trustFor(state, me.current, { accept: accepted.current }) })
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not trust them.')
      return
    }
    await share({})
  }, undefined)

  /** The owner confirms the left-out machines are those agents': vouch with the key this page already opened,
   *  read the connection again, and share again so they receive it. */
  const vouch = (machines: Unvouched[]) => run(async () => {
    const state = latest.current.state
    if (!state) return
    try {
      const got = await unlocked(state)
      if (!got) return
      await vouchForMachines(state, got.key, machines)
      await open(await reread(), got.key)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not vouch for these machines.')
      return
    }
    if (await share({})) setConfirming(false)
  }, undefined)

  return {
    state, opened, loadError, notYours, notOwnerKey, unsafe, busy, error, notice, dropped, confirming, unvouched,
    apply, remove, changeTools, trustVoucher, vouch, startConfirm, stopConfirm, element: vault.element,
  }
}

export type ConnectionShare = ReturnType<typeof useConnectionShare>
