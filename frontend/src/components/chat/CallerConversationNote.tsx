/** Words for a conversation confined to its caller, shown to someone who has the whole agent. */

/** "Otto's conversation with Eva. Read-only." `caller` is "" when canopy does not know who it is. */
export function callerConversationLabel(caller: string, agent: string): string {
  return `${caller ? `${caller}'s` : "Someone else's"} conversation with ${agent}. Read-only.`
}

/** Above the composer: what its one action does, and who sees the result. */
export function CallerConversationNote({ caller, agent, error }: { caller: string; agent: string; error?: string | null }) {
  return (
    <div
      data-testid="caller-conversation-note"
      className="rounded-md border border-border bg-muted/40 px-3 py-2 text-[13px] text-foreground"
    >
      <p className="m-0">
        {agent} works here with {caller ? `${caller}'s` : "that person's"} access only. Work on it yourself in a new session
        with {agent}, with this conversation in it to refer to. {caller || 'They'} won&rsquo;t see that session.
      </p>
      {error && <p role="alert" className="m-0 mt-1 text-destructive">{error}</p>}
    </div>
  )
}
