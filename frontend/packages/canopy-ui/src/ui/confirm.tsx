import { useEffect, useState, type ReactNode } from 'react'

import { Button } from './button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from './dialog'
import { Field } from './field'
import { Input } from './input'

export interface ConfirmOptions {
  /** The question, naming the thing: "Delete the check-in “Weekly”?" */
  title: string
  /** What happens, and what does not: "Its past runs stay on the timeline." */
  body?: ReactNode
  /** The button that does it, by its verb: "Delete". Never "OK". */
  action?: string
  /** It cannot be undone: the button is drawn in the danger colour. */
  destructive?: boolean
}

export interface AskTextOptions extends Omit<ConfirmOptions, 'destructive'> {
  /** The field's label. */
  label: string
  placeholder?: string
}

/** What is on screen. `answer` takes the words typed ('' where none are asked for), or
 *  null for "no". */
interface Pending extends ConfirmOptions {
  kind: 'confirm' | 'text' | 'notice'
  label?: string
  placeholder?: string
  answer: (said: string | null) => void
}

let ask: ((p: Pending) => void) | null = null

const words = (title: string, body: ReactNode) => [title, typeof body === 'string' ? body : ''].filter(Boolean).join('\n\n')

/** Ask before something hard to undo; resolves true when the person goes ahead.
 *  The one way a screen asks "are you sure" — never `window.confirm`, which cannot say
 *  what its buttons do and which an installed app may block. Where no `<ConfirmHost>`
 *  is mounted (an embed, a test) it falls back to the browser's own box. */
export function confirmAction(options: ConfirmOptions | string): Promise<boolean> {
  const o = typeof options === 'string' ? { title: options } : options
  const show = ask
  if (!show) return Promise.resolve(typeof window !== 'undefined' && window.confirm(words(o.title, o.body)))
  return new Promise((resolve) => show({ ...o, kind: 'confirm', answer: (said) => resolve(said !== null) }))
}

/** Ask for one short piece of text; resolves to it trimmed, or null when they give none. */
export function askText(options: AskTextOptions): Promise<string | null> {
  const show = ask
  if (!show) return Promise.resolve(window.prompt(words(options.title, options.body))?.trim() || null)
  return new Promise((resolve) => show({ ...options, kind: 'text', answer: (said) => resolve(said?.trim() || null) }))
}

/** Say that something the person asked for did not happen, where the page has no place
 *  beside the control to say it. */
export function showNotice(title: string, body?: string): void {
  if (ask) ask({ kind: 'notice', title, body, answer: () => {} })
  else window.alert(words(title, body))
}

/** Draws what `confirmAction`, `askText` and `showNotice` ask. Mount once, at the app's root. */
export function ConfirmHost() {
  const [pending, setPending] = useState<Pending | null>(null)
  const [open, setOpen] = useState(false)
  const [text, setText] = useState('')
  useEffect(() => {
    const mine = (p: Pending) => {
      setPending((cur) => {
        // A second question replaces the first, which counts as "no".
        cur?.answer(null)
        return p
      })
      setText('')
      setOpen(true)
    }
    ask = mine
    return () => {
      if (ask === mine) ask = null
    }
  }, [])
  const settle = (said: string | null) => {
    pending?.answer(said)
    setOpen(false)
  }
  const kind = pending?.kind
  return (
    <Dialog open={open} onOpenChange={(on) => !on && settle(null)}>
      <DialogContent role="alertdialog" className="max-w-md" data-testid="confirm-dialog">
        <form
          className="grid gap-4"
          onSubmit={(e) => {
            e.preventDefault()
            // A portal's events still reach the React tree it was drawn from.
            e.stopPropagation()
            if (kind !== 'text' || text.trim()) settle(text)
          }}
        >
          <DialogHeader>
            <DialogTitle className="leading-snug">{pending?.title}</DialogTitle>
            {pending?.body && <DialogDescription className="whitespace-pre-line">{pending.body}</DialogDescription>}
          </DialogHeader>
          {kind === 'text' && (
            <Field label={pending?.label ?? ''}>
              <Input autoFocus value={text} placeholder={pending?.placeholder} onChange={(e) => setText(e.target.value)} />
            </Field>
          )}
          <DialogFooter>
            {kind !== 'notice' && (
              <Button type="button" variant="outline" onClick={() => settle(null)}>
                Cancel
              </Button>
            )}
            <Button
              type="submit"
              variant={pending?.destructive ? 'destructive' : 'default'}
              disabled={kind === 'text' && !text.trim()}
            >
              {pending?.action ?? (kind === 'notice' ? 'Close' : 'Continue')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
