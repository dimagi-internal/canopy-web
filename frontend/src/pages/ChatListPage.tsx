import { useParams } from 'react-router-dom'
import { ChatSessionsPanel } from '@/components/chat/ChatSessionsPanel'

/**
 * The workspace's sessions (/w/:workspace/sessions). Thin wrapper around the
 * reusable ChatSessionsPanel (also embedded in the supervisor Sessions tab) — find
 * this workspace's sessions to follow up on + "New session". Session-centric,
 * not agent-collapsed: the agent is only how you START a session.
 */
const SESSIONS_SUBTITLE = 'A session is your work with an agent: what you asked, what it did, and where it stands.'

export function ChatListPage() {
  const { workspace } = useParams()
  return (
    <div className="flex h-full w-full max-w-5xl flex-col">
      <ChatSessionsPanel asPage heading="Sessions" subtitle={SESSIONS_SUBTITLE} workspace={workspace} />
    </div>
  )
}

export default ChatListPage
