import { clsx } from 'clsx'
import type { JSX, KeyboardEvent, MouseEvent } from 'react'
import { useNavigate } from 'react-router-dom'

import { delayedWords, investigationPath, type Delay } from './sessionDisplay'

/** A fault the fleet owns, beside the title: small and muted — it is not your move,
 *  so it never reads as an alarm ("delayed: last turn failed — Ada is on it"). With an
 *  investigation holding it, the marker opens that investigation's page. The row is
 *  itself a link, so this is a link-role span (an <a> cannot sit inside an <a>). */
export function DelayedMark({ id, workspace, delayed, testPrefix = 'ide-delayed', className }: {
  id: string
  workspace: string
  delayed: Delay
  testPrefix?: string
  className?: string
}): JSX.Element {
  const navigate = useNavigate()
  const to = investigationPath(workspace, delayed)
  const open = (e: MouseEvent | KeyboardEvent) => {
    if (!to) return
    e.preventDefault()
    e.stopPropagation()
    navigate(to)
  }
  return (
    <span
      className={clsx(
        // Shrinks and truncates: on an untitled row it is the widest thing there, and
        // `shrink-0` ran it over the runner chip beside it.
        'min-w-0 truncate text-[11px] font-normal italic text-muted-foreground',
        className,
        to && 'cursor-pointer underline decoration-dotted underline-offset-2 hover:text-primary',
      )}
      data-testid={`${testPrefix}-${id}`}
      data-href={to ?? undefined}
      role={to ? 'link' : undefined}
      tabIndex={to ? 0 : undefined}
      title={to ? `Open failure investigation #${delayed.investigation_id}` : undefined}
      onClick={open}
      onKeyDown={(e) => {
        if (e.key === 'Enter') open(e)
      }}
    >
      {delayedWords(delayed)}
    </span>
  )
}
