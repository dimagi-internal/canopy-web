import { useEffect, useState, type JSX } from 'react'
import { Loading } from 'canopy-ui/ui'
import { useSearchParams } from 'react-router-dom'
import { confirmMyAddress, listMyAddresses, type PersonAddress } from '@/api/people'
import { useAuth } from '@/auth/AuthProvider'
import { errorText } from '../../api/problem'
import { MyAddressesEditor } from './MyAddressesEditor'

/**
 * Your contact details (apps/contacts/models.py `PersonAddress`): other ways to
 * reach you — a work email, a phone — beside the login that identifies you.
 * Yours across every workspace; people and agents in a workspace you share can
 * read them, and only you change them. The link emailed to a new address lands
 * here (`?confirm_address=<token>`), and opening it confirms the address.
 */
export function ContactDetailsPanel(): JSX.Element {
  const auth = useAuth()
  const me = auth.status === 'authenticated' ? auth.user.email : 'you'
  const [addresses, setAddresses] = useState<PersonAddress[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  const [params, setParams] = useSearchParams()
  const token = params.get('confirm_address')
  const [confirmed, setConfirmed] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    async function load() {
      // Confirm first, so the list read after it already says so.
      if (token) {
        try {
          const row = await confirmMyAddress(token)
          if (!cancelled) setConfirmed(row.value)
        } catch (e) {
          if (!cancelled) setError(errorText(e, 'Failed to confirm that address'))
        }
      }
      try {
        const rows = await listMyAddresses()
        if (!cancelled) setAddresses(rows)
      } catch (e) {
        if (!cancelled) {
          setAddresses([])
          setError(errorText(e, 'Failed to load your contact details'))
        }
      }
      if (token && !cancelled) {
        setParams(
          (p) => {
            p.delete('confirm_address')
            return p
          },
          { replace: true },
        )
      }
    }
    void load()
    return () => {
      cancelled = true
    }
    // Only a token arriving runs this again; setParams changes on every navigation.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token])

  return (
    <div id="contact-details" className="rounded-xl border border-border bg-card p-5" data-testid="my-contact-details">
      <h2 className="text-sm font-semibold text-foreground">Contact details</h2>
      <p className="mt-1 text-xs text-muted-foreground">
        Other ways to reach you, such as a work email or a phone. People and agents in any workspace you share can see
        them, and agents use them (for example, to invite your work email to a family calendar event). Only you can
        change them.
      </p>
      <p className="mt-1 text-xs text-muted-foreground">
        Once you confirm an email, mail you send to an agent from it counts as you, exactly like the address you sign in
        with. Until then it gives no access. Don&apos;t confirm an address other people can send from.
      </p>
      {confirmed && (
        <div role="status" className="mt-2 text-[12px] text-foreground">
          {confirmed} is confirmed. Mail from it now counts as you.
        </div>
      )}
      {error && <div className="mt-2 text-[12px] text-destructive">{error}</div>}
      {addresses === null ? (
        <Loading rows={1} className="mt-3" />
      ) : (
        <MyAddressesEditor addresses={addresses} who={me} onChange={setAddresses} />
      )}
    </div>
  )
}
