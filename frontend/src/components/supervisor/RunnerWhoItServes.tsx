import type { JSX } from 'react'

// Who a runner works for: the one choice behind `Runner.private`, put in words a
// person can choose between. Shared by the pairing page (/pair/:code) and the
// runner's Settings, so both say the same thing.
//
// Private ("just me"): only its owner's work — chats started on it, turns pinned to
// it, and their Claude Code sessions on that computer, which sign in with its key.
// No routed agent turn (`Runner.directed_only`). Shared ("my agents too"): it also
// takes the agent turns routed to it, which serve other people; the owner's Claude
// Code sessions there sign in with their own canopy login instead.

export const WHO_IT_SERVES = {
  private: {
    title: 'Just me (a private runner)',
    help:
      'Runs only your own work: chats you start on it, turns you pin to it, and your Claude Code sessions on this '
      + 'computer, which sign in with its key. It takes no agent turns routed to it, so it never runs work for '
      + 'anyone else.',
  },
  shared: {
    title: 'My agents too (a shared runner)',
    help:
      'Also takes the agent turns routed to it, so it runs your agents’ work for other people: their emails, '
      + 'schedules and chats. Your Claude Code sessions on this computer sign in with your own Canopy login instead '
      + 'of its key.',
  },
} as const

export function RunnerWhoItServesOptions({
  value,
  onChange,
  disabled,
  name = 'runner-who-it-serves',
}: {
  /** true: just me (private); false: my agents too (shared). */
  value: boolean
  onChange: (isPrivate: boolean) => void
  disabled?: boolean
  name?: string
}): JSX.Element {
  return (
    <fieldset className="m-0 flex flex-col gap-2 border-0 p-0" disabled={disabled} data-testid="runner-who-it-serves">
      <legend className="sr-only">Who this runner works for</legend>
      {([true, false] as const).map((isPrivate) => {
        const copy = isPrivate ? WHO_IT_SERVES.private : WHO_IT_SERVES.shared
        return (
          <label key={String(isPrivate)} className="flex cursor-pointer items-start gap-2 text-[13px]">
            <input
              type="radio"
              name={name}
              className="mt-1"
              checked={value === isPrivate}
              onChange={() => onChange(isPrivate)}
              aria-label={copy.title}
              data-testid={isPrivate ? 'runner-serves-private' : 'runner-serves-shared'}
            />
            <span className="flex flex-col gap-0.5">
              <span className="font-medium text-foreground">{copy.title}</span>
              <span className="text-[12px] text-muted-foreground">{copy.help}</span>
            </span>
          </label>
        )
      })}
    </fieldset>
  )
}
