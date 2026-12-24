import { useState } from 'react'
import { Button, ContextMenu, ContextMenuItem, ContextMenuSeparator } from 'canopy-ui/ui'
import type { ChatSession } from '@/api/chat'
import type { RunnerOut } from '@/api/harness'
import { closeIntent } from '@/components/chat/closeAction'
import {
  fleetMemberInService,
  fleetOptionLabel,
  groupFleets,
  machineOptionLabel,
  onlineSessionCapableRunners,
  runnerOptionLabel,
} from '@/components/chat/runnerEligibility'
import { deleteConsequence, handedToMe } from './ideTree'
import { sessionTitle } from '@/components/chat/privateConversation'

/**
 * The /ide row's right-click menu. Every action is an existing session route
 * (close, transfer, stop, archive); this only offers them where you are looking.
 * The page runs the action and reports the outcome — the menu just picks one.
 */
export type IdeAction =
  | { kind: 'open-tab' }
  | { kind: 'copy-link' }
  | { kind: 'copy-join-link' }
  | { kind: 'rename' }
  | { kind: 'info' }
  | { kind: 'ask-about' }
  | { kind: 'open-desktop'; href: string }
  | { kind: 'stop' }
  | { kind: 'transfer'; runner: RunnerOut }
  /** Onto a runner fleet: the server picks its machine, never the one it is on. */
  | { kind: 'transfer-fleet'; fleet: { id: string; name: string } }
  | { kind: 'archive' }
  | { kind: 'unarchive' }
  | { kind: 'close' }
  | { kind: 'take-over' }
  | { kind: 'hand-back' }

/** The /ide link is yours alone; teammates join a chat at its workspace address. */
export const JOIN_LINK_HINT =
  'The link a teammate opens to join this chat live. It lets in only the people this chat is given to (People… in the chat’s ⋯ menu).'

const CLAUDE_SESSION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/**
 * The Claude app link that opens THIS one session — never the app's own
 * "Import N Claude Code CLI sessions", which takes every CLI session on the box.
 * Offered for a session on a `claude-cli` or Claude desktop runner, whose key is the
 * Claude session id. A Claude CLI session whose turn is running headless is refused:
 * two Claude processes on one session fork it silently. You click it, so the app
 * coming to the front is the point — the focus rule is about automation.
 */
export function claudeDesktopLink(
  session: ChatSession,
  runners: readonly RunnerOut[],
): { href: string } | { blocked: string } | null {
  const engine = runners.find((r) => r.id === session.runner_id)?.engine
  if (engine !== 'claude-cli' && engine !== 'claude-desktop') return null
  const key = session.session_key ?? ''
  if (!CLAUDE_SESSION_ID.test(key)) return null
  if (engine === 'claude-cli' && session.running) {
    return { blocked: 'It is running on its computer now. Open it once the run ends.' }
  }
  return { href: `claude://resume?session=${key}` }
}

/** The right-click menu of a team email's heading: the same archive and delete as a
 *  row's, for every session listed under it. */
export function BundleContextMenu({ title, sessions, x, y, onArchive, onClose, onDismiss }: {
  title: string
  sessions: readonly ChatSession[]
  x: number
  y: number
  onArchive: (sessions: ChatSession[]) => void
  onClose: (sessions: ChatSession[]) => void
  onDismiss: () => void
}) {
  const active = sessions.filter((s) => s.status === 'active')
  const closable = active.filter((s) => closeIntent(s).kind === 'ready')
  const blocked = active.map((s) => closeIntent(s)).find((c) => c.kind === 'blocked')
  const count = (n: number) => (n === 1 ? '1 session' : `${n} sessions`)
  return (
    <ContextMenu x={x} y={y} title={title} data-testid="ide-bundle-menu" onDismiss={onDismiss}>
      <ContextMenuItem
        onClick={() => onArchive(active)}
        disabled={active.length === 0}
        title="Hide these rows in canopy without touching their runner. Unarchive brings each back."
        data-testid="ide-bundle-archive"
      >
        Archive {count(active.length)}
      </ContextMenuItem>
      <ContextMenuItem
        danger
        onClick={() => onClose(closable)}
        disabled={closable.length === 0}
        title={blocked?.kind === 'blocked' ? blocked.why : 'Deletes every session listed under this heading'}
        data-testid="ide-bundle-close"
      >
        Delete {count(closable.length || active.length)}…
      </ContextMenuItem>
    </ContextMenu>
  )
}

export function SessionContextMenu({
  session,
  x,
  y,
  runners,
  me,
  onAction,
  onDismiss,
}: {
  session: ChatSession
  x: number
  y: number
  runners: readonly RunnerOut[]
  /** The viewer's email: whether a handed-off session is theirs to hand back. */
  me?: string | null
  onAction: (a: IdeAction) => void
  onDismiss: () => void
}) {
  const [transferOpen, setTransferOpen] = useState(false)
  // The fleet whose machines are listed under it ("pick a machine"), if any.
  const [machinesOpen, setMachinesOpen] = useState<string | null>(null)

  const archived = session.status !== 'active'
  const desktop = claudeDesktopLink(session, runners)
  const busy = Boolean(session.running || session.waiting_on_you)
  const close = closeIntent(session)
  const targets = onlineSessionCapableRunners(runners, session.runner_requirements).filter(
    (r) => r.name !== session.runner_name,
  )
  // Each runner by itself, each fleet once; a fleet's machines only on request.
  const entries = groupFleets(targets, fleetMemberInService)
  // Mirrors the server's own refusals (transfer_requests.request): nothing to
  // move off an unbound session, and an archived one cannot move.
  const transferBlocked = !session.runner_name
    ? 'This session has no runner to move off'
    : archived
      ? 'Archived sessions cannot move'
      : entries.length === 0
        ? 'No other online, session-capable runner is eligible'
        : null

  return (
    <ContextMenu x={x} y={y} title={sessionTitle(session)} data-testid="ide-context-menu" onDismiss={onDismiss}>
      <ContextMenuItem onClick={() => onAction({ kind: 'open-tab' })}>Open in new tab</ContextMenuItem>
      <ContextMenuItem onClick={() => onAction({ kind: 'copy-link' })}>Copy link</ContextMenuItem>
      <ContextMenuItem
        onClick={() => onAction({ kind: 'copy-join-link' })}
        title={JOIN_LINK_HINT}
        data-testid="ide-menu-join-link"
      >
        Copy join link
      </ContextMenuItem>
      <ContextMenuItem
        onClick={() => onAction({ kind: 'rename' })}
        title="Give this session a name of your own (or double-click its row)"
        data-testid="ide-menu-rename"
      >
        Rename…
      </ContextMenuItem>
      <ContextMenuItem
        onClick={() => onAction({ kind: 'info' })}
        title="Everything canopy stores about this session: who started it, through what, where it runs, the turns that drove it"
        data-testid="ide-menu-info"
      >
        Session info…
      </ContextMenuItem>
      {!session.sensitive && (
        <ContextMenuItem
          onClick={() => onAction({ kind: 'ask-about' })}
          title="Start a session with an agent, with a link to this one already in the box"
          data-testid="ide-menu-ask-about"
        >
          Ask an agent about this…
        </ContextMenuItem>
      )}
      {desktop && (
        <ContextMenuItem
          onClick={'href' in desktop ? () => onAction({ kind: 'open-desktop', href: desktop.href }) : undefined}
          disabled={'blocked' in desktop}
          title={
            'blocked' in desktop
              ? desktop.blocked
              : `Opens just this session in the Claude app. Works on ${session.runner_host || 'its runner'}, signed in as that account.`
          }
          data-testid="ide-menu-open-desktop"
        >
          Open in Claude desktop
        </ContextMenuItem>
      )}
      <ContextMenuSeparator />
      <ContextMenuItem
        onClick={() => onAction({ kind: 'stop' })}
        disabled={!busy || archived}
        title={busy ? 'Cancel its open run, or interrupt the agent' : 'Nothing is running'}
        data-testid="ide-menu-stop"
      >
        Stop
      </ContextMenuItem>
      <ContextMenuItem
        onClick={() => setTransferOpen((o) => !o)}
        disabled={Boolean(transferBlocked)}
        title={
          transferBlocked ??
          'Move this session, with its history, onto another runner. Onto a box you do not administer it becomes a request its admin approves.'
        }
        data-testid="ide-menu-transfer"
      >
        <span className="flex-1">Transfer to…</span>
        <span className="text-muted-foreground">{transferOpen ? '▾' : '▸'}</span>
      </ContextMenuItem>
      {transferOpen && !transferBlocked && (
        <div className="mb-1 ml-3 border-l border-border pl-1">
          {entries.map((e) =>
            e.kind === 'runner' ? (
              <ContextMenuItem
                key={e.runner.id}
                onClick={() => onAction({ kind: 'transfer', runner: e.runner })}
                title={e.runner.host}
                data-testid={`ide-menu-transfer-${e.runner.id}`}
              >
                <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-success" aria-hidden />
                <span className="truncate">{runnerOptionLabel(e.runner)}</span>
              </ContextMenuItem>
            ) : (
              <div key={`fleet-${e.fleet.id}`}>
                <div className="flex items-center">
                  <ContextMenuItem
                    onClick={() => onAction({ kind: 'transfer-fleet', fleet: { id: e.fleet.id, name: e.fleet.name } })}
                    title="The fleet picks one of its machines in service"
                    data-testid={`ide-menu-transfer-fleet-${e.fleet.id}`}
                  >
                    <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-success" aria-hidden />
                    <span className="truncate">{fleetOptionLabel(e.fleet.name)}</span>
                  </ContextMenuItem>
                  <Button
                    onClick={() => setMachinesOpen((o) => (o === e.fleet.id ? null : e.fleet.id))}
                    title="Pick one of its machines yourself"
                    aria-label={`Machines of ${e.fleet.name}`}
                    data-testid={`ide-menu-transfer-machines-${e.fleet.id}`}
                    variant="ghost" size="xs" className="shrink-0 text-muted-foreground"
                  >
                    {machinesOpen === e.fleet.id ? '▾' : '▸'}
                  </Button>
                </div>
                {machinesOpen === e.fleet.id && (
                  <div className="ml-3 border-l border-border pl-1">
                    {e.fleet.members.map((m) => (
                      <ContextMenuItem
                        key={m.id}
                        onClick={() => onAction({ kind: 'transfer', runner: m })}
                        title={m.name}
                        data-testid={`ide-menu-transfer-${m.id}`}
                      >
                        <span className="truncate">{machineOptionLabel(m)}</span>
                      </ContextMenuItem>
                    ))}
                  </div>
                )}
              </div>
            ),
          )}
        </div>
      )}
      {!archived && session.ownership === 'managed' && (
        <ContextMenuItem
          onClick={() => onAction({ kind: 'take-over' })}
          title={`Make it yours: ${session.owner_agent_slug ?? 'its agent'} stops being the one to close it`}
          data-testid="ide-menu-take-over"
        >
          Take over
        </ContextMenuItem>
      )}
      {!archived && handedToMe(session, me) && session.owner_agent_slug && (
        <ContextMenuItem
          onClick={() => onAction({ kind: 'hand-back' })}
          title={`Give it back to ${session.owner_agent_slug} to drive to done`}
          data-testid="ide-menu-hand-back"
        >
          Hand back
        </ContextMenuItem>
      )}
      <ContextMenuSeparator />
      {archived ? (
        <ContextMenuItem onClick={() => onAction({ kind: 'unarchive' })} data-testid="ide-menu-unarchive">
          Unarchive
        </ContextMenuItem>
      ) : (
        <ContextMenuItem
          onClick={() => onAction({ kind: 'archive' })}
          title="Hide this row in canopy without touching emdash. Unarchive brings it back."
          data-testid="ide-menu-archive"
        >
          Archive
        </ContextMenuItem>
      )}
      <ContextMenuItem
        danger
        onClick={() => onAction({ kind: 'close' })}
        disabled={close.kind === 'blocked'}
        title={
          close.kind === 'blocked'
            ? close.why
            : deleteConsequence(session)
        }
        data-testid="ide-menu-close"
      >
        Delete session…
      </ContextMenuItem>
    </ContextMenu>
  )
}
