import type { JSX, ReactNode } from 'react'
import { PageHeader, PageHeaderNested } from '@/components/PageHeader'
import { BackLink } from '@/components/BackLink'
import { ObjectTabs, type ObjectTab } from './ObjectTabs'

/**
 * The frame of a core object's page — a runner, a vault, a workspace's settings:
 * its name, one line saying what it is, a status, then its tabs, then the open
 * tab. Every core object has ONE such page at ONE address (docs/architecture/
 * pages.md § One editor per object); other surfaces link to it rather than
 * rebuilding its controls.
 *
 * The name is the page's one H1 (the shared `PageHeader`); a `PageHeader` inside
 * the open tab renders as an H2.
 *
 * No page padding: AppLayout's <main> already applies the gutter.
 */
export function ObjectPage({ back, title, context, status, subtitle, actions, tabs, tabsLabel, wide = false, children }: {
  /** The list it belongs to, linked above its name. */
  back?: { to: string; label: string }
  title: ReactNode
  /** What kind of thing, or where it lives: "Runner", "dimagi". */
  context?: ReactNode
  /** A badge beside the name: "available", "no key yet". */
  status?: ReactNode
  subtitle?: ReactNode
  /** Links at the top right: "Live status →". */
  actions?: ReactNode
  /** Omitted for an object whose page is one scroll of collapsible sections. */
  tabs?: ObjectTab[]
  tabsLabel?: string
  /** A tab that is a full-width map or table (the workspace's Topology). */
  wide?: boolean
  children: ReactNode
}): JSX.Element {
  return (
    <div className={wide ? undefined : 'max-w-5xl'}>
      {back && <BackLink to={back.to} className="mb-1">{back.label}</BackLink>}
      <PageHeader
        className="mb-5"
        title={<>{title}{context ? <span className="text-muted-foreground"> · {context}</span> : null}</>}
        status={status}
        subtitle={subtitle}
        actions={actions && <div className="flex items-center gap-3 text-[12px]">{actions}</div>}
      />
      {tabs && tabsLabel && <ObjectTabs label={tabsLabel} tabs={tabs} />}
      <PageHeaderNested>{children}</PageHeaderNested>
    </div>
  )
}
