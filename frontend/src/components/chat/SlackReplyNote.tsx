import { slackLabel } from '@/lib/slackLinks'
import type { SlackThread } from './SlackThreadMenuItems'

/** By the message box of a session in a Slack thread: who else reads the reply. The server
 *  relays everything the agent writes (apps/slack/relay.py), whoever asked and from where. */
export function SlackReplyNote({ thread, className = '' }: { thread: SlackThread; className?: string }) {
  return (
    <p className={`text-[11px] text-muted-foreground ${className}`} data-testid="slack-reply-note">
      Each reply the agent writes here is also posted to its Slack thread ({slackLabel(thread)}).
    </p>
  )
}
