import { loadAlerts, type Alert } from '@/api/alerts'
import { listMyTasks, type TaskOut } from '@/api/agents'
import { usePageAction } from '@/widget/usePageAction'

/**
 * The person's open alerts and the tasks waiting on them, readable by the agent in
 * the panel from any screen of /supervisor.
 *
 * This tab answers, as YOU. A server tool cannot: on your own turn the agent runs
 * on its own login, where `list_alerts` and `list_my_tasks` are the AGENT's alerts
 * and the AGENT's inbox — a shorter list or an empty one, with nothing to say it is
 * the wrong one. Same reason, same shape as the close review (`useCloseReview`).
 *
 * Read only. Deciding a task or an alert stays yours.
 */

export const ALERTS_ACTION = 'reviewFleetAlerts'
export const TASKS_ACTION = 'reviewWaitingTasks'

/** Long texts are clipped to this; `get_task_by_key` or the row's page has the rest. */
export const TEXT_MAX = 1200

function clip(text: string | null | undefined): string {
  const t = (text ?? '').trim()
  return t.length > TEXT_MAX ? `${t.slice(0, TEXT_MAX)}…` : t
}

export function toAlertRow(a: Alert) {
  return {
    id: a.id,
    kind: a.kind,
    severity: a.severity,
    title: a.title,
    body: clip(a.body),
    url: a.url,
    workspace: a.workspace,
    organisation: a.organisation,
    first_seen_at: a.first_seen_at,
    last_seen_at: a.last_seen_at,
    // Who has it: an agent working it, or the person it was handed to.
    handler_agent: a.handler_agent,
    handler_email: a.handler_email,
    // now | later | no: whether it is this person's to act on (`alerts.needs_you`).
    needs_you: a.needs_you,
    actions: a.actions.map((x) => ({ id: x.id, label: x.label })),
  }
}

export function toTaskRow(t: TaskOut) {
  return {
    key: t.key,
    title: t.title,
    workspace: t.workspace,
    agent: t.agent_slug ?? t.created_by_agent_slug ?? '',
    project: t.project_name ?? '',
    status: t.status,
    ask_kind: t.ask_open ? t.ask_kind : '',
    ask: t.ask_open ? clip(t.ask_body) : '',
    next_action: clip(t.next_action),
    notes: clip(t.notes),
    due: t.due,
    created_at: t.created_at,
    updated_at: t.updated_at,
    stale_reason: t.stale_reason,
    links: Array.from(t.links ?? [], (l) => ({ label: l.label, url: l.url })),
  }
}

const NO_ARGS = { type: 'object', properties: {} }

/** Mounted by the page itself, not a screen of it. */
export function useSupervisorReads(): void {
  usePageAction(
    ALERTS_ACTION,
    async () => {
      const alerts = (await loadAlerts(undefined, 'open')).map(toAlertRow)
      return {
        count: alerts.length,
        alerts,
        note:
          'The open alerts this person can act on, in every organisation they are in. Only those with ' +
          'needs_you "now" are asking for them; "no" means an agent or someone else has it. Deciding one ' +
          'is theirs, on its page.',
      }
    },
    {
      description:
        'Read the open alerts as the person sees them on Home and /supervisor, across every ' +
        'organisation they are in. list_alerts gives your own alerts instead, which are not the same.',
      parameters: NO_ARGS,
    },
  )
  usePageAction(
    TASKS_ACTION,
    async () => {
      const tasks = (await listMyTasks({ waiting: 'me' })).map(toTaskRow)
      return {
        count: tasks.length,
        tasks,
        note: 'The tasks waiting on this person, in every organisation they are in. Deciding one is theirs.',
      }
    },
    {
      description:
        'Read the tasks on /supervisor’s "Waiting on you" screen, as the person sees them, across every ' +
        'organisation they are in. list_my_tasks with waiting=me gives your own inbox instead.',
      parameters: NO_ARGS,
    },
  )
}
