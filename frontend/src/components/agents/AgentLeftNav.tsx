import { useState } from 'react'
import { NavLink, useLocation } from 'react-router-dom'
import { WorkbenchRail, WorkbenchNavItem } from 'canopy-ui'
import { BackLink } from '@/components/BackLink'
import type { AgentDetailOut } from '@/api/agents'
import { useOperatorCheck } from '@/workspace/useOperatorCheck'

type NavItem = { to: string; label: string; count?: number; setup?: boolean }

/**
 * Triggers, Learning, Capabilities and Settings are for whoever runs the agent; the rest is its work.
 * Its admins and the workspace's operators get them in the rail as before. A
 * member gets them behind "Details": hidden outright would
 * strand an editor, who may legitimately change a trigger, and in the rail they
 * are four tabs of machinery between a member and the agent's work. A deep link
 * to one still opens it, and shows them with it.
 */

/** `waiting` is the count of tasks waiting on the viewer — owned by
 *  AgentWorkspacePage, so this badge and the Tasks page's chip are one number. */
export function AgentLeftNav({ agent, waiting }: { agent: AgentDetailOut; waiting?: number }) {
  const { pathname } = useLocation()
  const operatorIn = useOperatorCheck()
  const [expanded, setExpanded] = useState(false)
  // ONE badge, and it means "waiting on you".
  //
  // Six of these carried a size (Tasks 9, Turns 115, Skills 129) and four did
  // not, which made a blank badge unreadable: `Inbox 0` and `Syncs 0` render an
  // explicit zero, so blank could not mean "none" — it had to mean "unknown".
  // Credentials was the proof, blank in the rail while its own page header read
  // "Credentials 45" (a number the rail cannot reach without a fetch per render).
  //
  // Adding the missing counts would have made the rail consistent and still
  // useless: knowing there are 115 turns changes nothing about whether you click
  // Turns, and every section page already prints its own count in its header. So
  // the sizes go, blank becomes unambiguous everywhere, and the one number that
  // does change a decision keeps its badge. It also shortens every pill, which
  // is real estate the phone strip needs.
  const items: NavItem[] = [
    // Overview FIRST, and the landing page: what the agent is for, who owns it,
    // and an "Ask <agent>" box — the front door for someone new to it.
    { to: 'overview', label: 'Overview' },
    // Projects: the outcomes the agent is working toward. Tasks is every task,
    // with "waiting on you" a filter on it (the badge) — it replaced Work and
    // Inbox, which were the same rows rendered with two different cards.
    { to: 'projects', label: 'Projects' },
    { to: 'tasks', label: 'Tasks', count: waiting },
    // Its runs (docs/ui-vocabulary.md: a list of runs is Activity); it also
    // carries Status reports (what a "sync" actually is: a periodic self-review).
    { to: 'turns', label: 'Activity' },
    { to: 'triggers', label: 'Triggers', setup: true },
    // The huddles it led or joined — the tasks they produced are on Tasks.
    { to: 'huddles', label: 'Huddles' },
    // Read-only: the agent's email threads.
    { to: 'mail', label: 'Mail' },
    // Skills carries its own history.
    { to: 'skills', label: 'Skills' },
    // What Canopy Brain found about it: mostly for those who run it.
    { to: 'learning', label: 'Learning', setup: true },
    // Cloud machines and pools it may lease, and the workspace admin's grant
    // of each — its own entry so the grant has a URL to send an admin.
    { to: 'capabilities', label: 'Capabilities', setup: true },
    // A stored agent's files live in canopy, not a repo: its definition, drafts and revisions.
    ...(agent.definition?.source === 'stored' ? [{ to: 'definition', label: 'Definition' }] : []),
    // Last, and its own entry: every control that CONFIGURES the agent — owner,
    // admins, capabilities, turn mode, Slack, runners, credentials. They were
    // sections of Overview, a page named after a dashboard.
    { to: 'settings', label: 'Settings', setup: true },
  ]
  const setupSegments = items.filter((i) => i.setup).map((i) => i.to)
  const onSetupTab = setupSegments.some((seg) => new RegExp(`/agents/[^/]+/${seg}(/|$)`).test(pathname))
  const pinned = agent.is_admin || operatorIn(agent.workspace)
  const shown = pinned || expanded || onSetupTab ? items : items.filter((i) => !i.setup)

  const header = (
    <div className="px-4 py-4">
      <BackLink to="/agents">Agents</BackLink>
      <div className="mt-3 flex items-start gap-3">
        {agent.avatar_url ? (
          <img
            src={agent.avatar_url}
            alt=""
            className="h-10 w-10 shrink-0 rounded-full border border-border object-cover"
          />
        ) : (
          <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-primary text-sm font-semibold text-primary-foreground">
            {(agent.name || agent.slug).slice(0, 1).toUpperCase()}
          </span>
        )}
        <div className="min-w-0">
          {/* Not a heading: the open section's PageHeader is the page's first and only H1. */}
          <p className="truncate text-sm font-semibold leading-snug text-foreground">{agent.name}</p>
          {agent.email && (
            <a
              href={`mailto:${agent.email}`}
              className="block truncate text-[11px] text-muted-foreground hover:text-primary transition-colors"
            >
              {agent.email}
            </a>
          )}
        </div>
      </div>
    </div>
  )

  return (
    <WorkbenchRail header={header}>
      {/* Phone: a horizontal, scrollable strip — the same shape /supervisor already
          uses for its tabs. Stacked vertically it ran to nine rows, and with the
          identity header above it that pushed the actual content to 55% down the
          first screen: you scrolled past the navigation to reach what you opened.
          Desktop is unchanged from md up. */}
      {/* The strip scrolls, so it has to LOOK like it scrolls. Ten sections at
          375px means 588 of 899px sit off-screen (measured), and macOS hides
          overlay scrollbars — so Credentials, Skills, Turns, Triggers, Syncs and
          Work products were not merely off-screen but undiscoverable: a strip
          with no visible edge reads as "that is all of them". The right-edge
          fade is the affordance, and it is masked out from `md` up where the
          rail is vertical and everything is already visible. */}
      <nav className="relative px-2 py-3 after:pointer-events-none after:absolute after:inset-y-3 after:right-0 after:w-10 after:bg-gradient-to-l after:from-background after:via-background/80 after:to-transparent md:after:hidden">
        <div className="flex snap-x gap-0.5 overflow-x-auto md:flex-col md:overflow-x-visible">
          {shown.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.to === 'overview'}
              className="shrink-0 snap-start md:shrink md:snap-align-none"
            >
              {({ isActive }) => (
                <WorkbenchNavItem active={isActive} count={item.count}>
                  {item.label}
                </WorkbenchNavItem>
              )}
            </NavLink>
          ))}
          {!pinned && !onSetupTab && (
            <button
              type="button"
              aria-expanded={expanded}
              onClick={() => setExpanded((v) => !v)}
              className="shrink-0 px-3 py-1.5 text-left text-[12px] text-muted-foreground hover:text-primary md:mt-2"
            >
              {expanded ? 'Hide details' : 'Details'}
            </button>
          )}
        </div>
      </nav>
    </WorkbenchRail>
  )
}
