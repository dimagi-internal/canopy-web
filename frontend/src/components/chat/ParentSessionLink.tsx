import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import { getSession } from '@/api/chat'
import { sessionTitle } from './privateConversation'

/** The session this one was started from, by name, in the chat header. A parent the
 *  viewer cannot open is not linked: it says only that there is one. */
export function ParentSessionLink({ parentId, fork = false }: { parentId: string; fork?: boolean }) {
  const [parent, setParent] = useState<{ id: string; title: string | null } | null>(null)
  useEffect(() => {
    let live = true
    getSession(parentId)
      .then((p) => { if (live) setParent({ id: parentId, title: sessionTitle(p) }) })
      .catch(() => { if (live) setParent({ id: parentId, title: null }) })
    return () => { live = false }
  }, [parentId])

  if (parent?.id !== parentId) return null
  const verb = fork ? 'Forked from' : 'Started from'
  if (parent.title === null) {
    return (
      <span className="truncate text-[11px] text-muted-foreground" data-testid="session-parent">
        {verb} a session you can't open
      </span>
    )
  }
  return (
    <Link
      to={`/ide/${parentId}`}
      title={`${verb} “${parent.title}”`}
      data-testid="session-parent"
      className="min-w-0 truncate text-[11px] text-muted-foreground underline hover:text-foreground md:max-w-64"
    >
      ↑ {verb} {parent.title}
    </Link>
  )
}
