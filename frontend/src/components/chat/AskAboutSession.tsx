import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { defaultDraftStorage, writeStoredDraft } from 'canopy-ui/chat'
import { Button, Loading } from 'canopy-ui/ui'

import { listMyAgents, type AgentOut } from '@/api/agents'
import { createSession } from '@/api/chat'
import { offeredForNewSessions } from '@/lib/newSessionAgents'
import { sessionReference } from '@/pages/ide/ideTree'

/**
 * "Ask an agent about this…": pick an agent, and a new session with it opens with a
 * link to this session already in the box, for you to finish the question. Nothing is
 * sent until you send it. The link grants nothing: the agent reads the session under
 * its own access, as it would for a row dragged into the composer.
 */
export function AskAboutSessionPanel({
  session,
  label,
  onDone,
}: {
  session: { id: string; workspace: string }
  /** The session's title as the viewer sees it. */
  label: string
  onDone: () => void
}) {
  const navigate = useNavigate()
  const [agents, setAgents] = useState<AgentOut[] | null>(null)
  const [starting, setStarting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    listMyAgents({ limit: 100 })
      .then((page) => { if (live) setAgents(offeredForNewSessions(page.items)) })
      .catch((e: unknown) => { if (live) setError(e instanceof Error ? e.message : 'Could not load your agents.') })
    return () => { live = false }
  }, [])

  const ask = async (agent: AgentOut) => {
    setStarting(true)
    setError(null)
    try {
      const made = await createSession({ agentSlug: agent.slug, workspace: agent.workspace ?? undefined })
      writeStoredDraft(defaultDraftStorage(), made.id, `About ${sessionReference(session, label, window.location.origin)}: `)
      onDone()
      navigate(`/ide/${made.id}`)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not start the session.')
      setStarting(false)
    }
  }

  return (
    <div className="space-y-2" data-testid="ask-about-session">
      <p className="text-[12px] text-muted-foreground">
        Opens a new session with a link to this one in the box. Add your question and send it.
      </p>
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      {!agents && !error && <Loading rows={2} />}
      {agents?.length === 0 && <p className="text-[12px] text-muted-foreground">No agents available</p>}
      <div className="flex max-h-[50vh] flex-col overflow-y-auto">
        {agents?.map((a) => (
          <Button
            key={`${a.workspace}/${a.slug}`}
            variant="ghost"
            size="sm"
            disabled={starting}
            onClick={() => void ask(a)}
            className="justify-start"
            data-testid={`ask-about-${a.slug}`}
          >
            {a.name}
            {a.workspace && <span className="ml-2 text-xs text-muted-foreground">{a.workspace}</span>}
          </Button>
        ))}
      </div>
    </div>
  )
}
