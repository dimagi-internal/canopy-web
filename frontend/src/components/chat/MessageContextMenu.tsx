import { copyText as writeClipboard } from 'canopy-ui/lib'
import { ContextMenu, ContextMenuItem } from 'canopy-ui/ui'
import type { RunnerOut } from '@/api/harness'

/**
 * The right-click (or long-press) menu on a chat message: Copy, and "Fork from
 * here", which starts a new session holding the conversation up to the end of
 * that message's turn (`POST /canopy-sessions/{id}/fork`); the page runs it and
 * opens the fork. The hover bar's Fork opens it too, to show progress or a refusal.
 */

/** Whether this session's runner can cut a fork. Mirrors the server's own
 *  refusal (`services.fork_runner_supported`), which stays the authority: a
 *  cloud runner, or a laptop on the Claude CLI runtime. Anywhere else the menu
 *  is not offered at all. */
export function canFork(runnerName: string | null | undefined, runners: readonly RunnerOut[]): boolean {
  const runner = runnerName ? runners.find((r) => r.name === runnerName) : undefined
  return Boolean(runner && (runner.kind === 'cloud' || runner.engine === 'claude-cli'))
}

/** The message a right-click landed on: every chat row carries its `turn_index`
 *  as `data-turn-index` (canopy-ui MessageList). */
export function turnIndexAt(target: EventTarget | null): number | null {
  if (!(target instanceof Element)) return null
  const raw = target.closest('[data-turn-index]')?.getAttribute('data-turn-index')
  const n = raw == null || raw === '' ? NaN : Number(raw)
  return Number.isInteger(n) && n >= 0 ? n : null
}

export function MessageContextMenu({
  x,
  y,
  busy,
  error,
  copyText = '',
  canFork: forkable = true,
  onFork,
  onDismiss,
}: {
  x: number
  y: number
  busy: boolean
  error: string | null
  /** What Copy writes; empty hides it. */
  copyText?: string
  /** Whether Fork from here is offered. */
  canFork?: boolean
  onFork: () => void
  onDismiss: () => void
}) {
  return (
    <ContextMenu x={x} y={y} onDismiss={onDismiss} aria-label="Message" data-testid="message-context-menu" className="w-64">
      {copyText && (
        <ContextMenuItem
          data-testid="message-menu-copy"
          onClick={() => {
            void writeClipboard(copyText)
            onDismiss()
          }}
        >
          Copy
        </ContextMenuItem>
      )}
      {forkable && (
        <ContextMenuItem
          data-testid="message-menu-fork"
          disabled={busy}
          title="A new session with the conversation up to the end of this reply, listed under this one. It runs in the same worktree, so both sessions see and edit the same files."
          onClick={onFork}
        >
          {busy ? 'Forking…' : 'Fork from here'}
        </ContextMenuItem>
      )}
      {error && (
        <div role="alert" className="px-2 pb-1 text-[11px] text-destructive">
          {error}
        </div>
      )}
    </ContextMenu>
  )
}
