import { useEffect, useRef, type JSX } from 'react'
import { Link, NavLink, Outlet, useLocation } from 'react-router-dom'
import { WorkbenchMain, WorkbenchNavItem, WorkbenchRail, WorkbenchShell } from 'canopy-ui'

import { useAuth } from '@/auth/AuthProvider'
import { useMemoryVisible } from '@/auth/memoryRollout'
import { useWorkspace } from '@/workspace/WorkspaceProvider'
import { scopedPath } from '@/lib/scopedLinks'
import { SETTINGS_SECTIONS } from '@/pages/settingsSections'
import { Td, Th, Tr } from '@/components/DataTable'

/**
 * Settings: one frame over everything about YOU, the same in every workspace —
 * who you are and where you are a member (Profile), your account's settings in
 * sections, and what agents know about you (Memory). Every section is one entry
 * down the left rail, one click away; no section has tabs of its own.
 * Memory keeps the address it has always had (/people/me), and /me forwards to
 * Profile, so every link already handed out still lands.
 */
export function SettingsLayout(): JSX.Element {
  return (
    <WorkbenchShell>
      <SettingsLeftNav />
      <WorkbenchMain>
        <Outlet />
      </WorkbenchMain>
    </WorkbenchShell>
  )
}

function SettingsLeftNav(): JSX.Element {
  const memoryVisible = useMemoryVisible()
  const items = [
    ...SETTINGS_SECTIONS.map((s) => ({ to: `/settings/${s.section}`, label: s.label })),
    // Memory is shown only to the people it is on for (memoryRollout.ts).
    ...(memoryVisible ? [{ to: '/people/me', label: 'Memory' }] : []),
  ]

  // On a phone the strip is narrower than its entries, so bring the open one
  // into view (centred). Only the strip scrolls: scrollIntoView would move the
  // page too. From md up the rail never overflows and this does nothing.
  const stripRef = useRef<HTMLDivElement>(null)
  const { pathname } = useLocation()
  useEffect(() => {
    const strip = stripRef.current
    const active = strip?.querySelector<HTMLElement>('[aria-current="page"]')
    if (!strip || !active || strip.scrollWidth <= strip.clientWidth) return
    const s = strip.getBoundingClientRect()
    const a = active.getBoundingClientRect()
    strip.scrollLeft += a.left - s.left - (s.width - a.width) / 2
  }, [pathname, items.length])

  // Who you are is Profile's to say, once: the rail only
  // names the page.
  const header = (
    <div className="px-4 py-4">
      {/* Not a heading: the open section's PageHeader is the page's first and only H1. */}
      <p className="text-sm font-semibold leading-snug text-foreground">Settings</p>
    </div>
  )

  return (
    <WorkbenchRail header={header}>
      {/* Phone: a horizontal strip, as on an agent's page; a rail from md up.
          The strip scrolls, so its right edge fades to say so. */}
      <nav
        aria-label="Settings"
        className="relative px-2 py-3 after:pointer-events-none after:absolute after:inset-y-3 after:right-0 after:w-10 after:bg-gradient-to-l after:from-background after:via-background/80 after:to-transparent md:after:hidden"
      >
        <div ref={stripRef} className="flex gap-0.5 overflow-x-auto md:flex-col md:overflow-x-visible">
          {items.map((item) => (
            <NavLink key={item.to} to={item.to} className="shrink-0 md:shrink">
              {({ isActive }) => <WorkbenchNavItem active={isActive}>{item.label}</WorkbenchNavItem>}
            </NavLink>
          ))}
        </div>
      </nav>
    </WorkbenchRail>
  )
}

function Avatar({ me, size }: { me: { name: string; email: string; avatar_url?: string | null } | null; size: string }) {
  if (me?.avatar_url) return <img src={me.avatar_url} alt="" className={`${size} shrink-0 rounded-full`} />
  return (
    <span className={`flex ${size} shrink-0 items-center justify-center rounded-full bg-primary/10 font-semibold text-primary`}>
      {(me?.name || me?.email || '?').charAt(0).toUpperCase()}
    </span>
  )
}

/** Profile: who you are (your name, picture and address, as your Google
 *  sign-in gives them; canopy has no way to change them, so they are not
 *  inputs), then each workspace you are in, your role there, and the page other
 *  members there see for you. */
export function ProfileSection(): JSX.Element | null {
  const auth = useAuth()
  const { workspaces } = useWorkspace()
  if (auth.status !== 'authenticated') return null
  const me = auth.user

  return (
    <section>
        <div className="mb-6 flex items-center gap-4" data-testid="profile-identity">
          <Avatar me={me} size="h-14 w-14 text-lg" />
          <div className="min-w-0">
            <div className="truncate text-base font-semibold text-foreground">{me.name || me.email}</div>
            {me.name && <div className="truncate text-[13px] text-muted-foreground">{me.email}</div>}
            <p className="mt-1 text-[12px] text-muted-foreground">Your name and picture come from your Google account.</p>
          </div>
        </div>
        <h2 className="mb-2 text-sm font-semibold text-foreground">Your workspaces</h2>
        {workspaces.length === 0 ? (
          <p className="text-[13px] text-muted-foreground">You are not in a workspace yet.</p>
        ) : (
          <table className="w-full text-[13px]">
            <thead>
              <Tr rule="bottom" head="small" className="uppercase tracking-wider">
                <Th density="roomy-gutter">Workspace</Th>
                <Th density="roomy-gutter">Your role</Th>
                <Th density="none" weight="inherit" className="py-2" />
              </Tr>
            </thead>
            <tbody>
              {workspaces.map((w) => (
                <Tr rule="bottom-last" key={w.slug}>
                  <Td density="roomy-gutter">
                    <Link to={scopedPath(w.slug, '')} className="font-medium text-foreground hover:text-primary">
                      {w.display_name || w.slug}
                    </Link>
                  </Td>
                  <Td density="roomy-gutter" tone="muted" className="capitalize">{w.role}</Td>
                  <Td density="none" align="right" className="py-2">
                    {me.user_id != null && (
                      <Link to={scopedPath(w.slug, `/members/${me.user_id}`)} className="text-primary hover:underline">
                        How members see you →
                      </Link>
                    )}
                  </Td>
                </Tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
  )
}
