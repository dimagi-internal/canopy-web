import { createSession, sendMessage } from '@/api/chat'

/** A started session, by where it opens. */
export interface StartedSession {
  id: string
  workspace: string
}

/** The session was made but the first message did not go; the person can open it and resend. */
export class SentButUndelivered extends Error {
  readonly session: StartedSession
  constructor(session: StartedSession, cause: unknown) {
    super(cause instanceof Error ? cause.message : 'could not send')
    this.session = session
  }
}

/**
 * A new session with an agent whose first message is `text`, titled from the text's
 * first words. Where it runs is the agent's own runner order ("Auto"), as NewChatMenu
 * starts one by default. The Ask box and a voice note both start sessions this way.
 * A failed first message throws `SentButUndelivered`, carrying the session that exists.
 */
export async function startSessionWith({ agent, text, titlePrefix = '', titleWords = 10, metadata }: {
  agent: { slug: string; workspace?: string | null }
  text: string
  /** Put before the title's words ("Voice note: "). */
  titlePrefix?: string
  titleWords?: number
  metadata?: Record<string, unknown>
}): Promise<StartedSession> {
  const title = `${titlePrefix}${text.split(/\s+/).slice(0, titleWords).join(' ')}`.slice(0, 80)
  const session = await createSession({ agentSlug: agent.slug, workspace: agent.workspace ?? undefined, title, metadata })
  try {
    await sendMessage(session.id, text)
  } catch (err) {
    throw new SentButUndelivered(session, err)
  }
  return { id: session.id, workspace: session.workspace }
}
