/**
 * The app header's page menu, as pure functions (drawn by `AppHeader.tsx`).
 *
 * An app's manifest may group its member pages (`menu`, `manifest.py::_validate_menu`): `primary`
 * pages are tabs, each named group is a menu, and any page it leaves out (a page a workspace added,
 * say) goes under "More". Without a menu every page is a tab. Either way the tabs that do not fit
 * the header's width fold into "More" too, so an app with many pages never wraps onto a second row.
 */

export interface NavPage {
  slug: string
  title: string
}

export interface MenuDecl {
  primary?: readonly string[]
  groups?: readonly { label: string; pages: readonly string[] }[]
}

export interface NavGroup<P extends NavPage = NavPage> {
  label: string
  pages: P[]
}

export interface AppMenu<P extends NavPage = NavPage> {
  /** Shown as tabs, while they fit. */
  primary: P[]
  /** Named menus, from the manifest. */
  groups: NavGroup<P>[]
  /** What the manifest's menu leaves out: always under "More". */
  more: P[]
}

export const MORE = 'More'

/** Group the pages the viewer has on the menu (`pages`, in manifest order) as `menu` declares. */
export function buildMenu<P extends NavPage>(pages: readonly P[], menu?: MenuDecl | null): AppMenu<P> {
  if (!menu || (!menu.primary?.length && !menu.groups?.length)) return { primary: [...pages], groups: [], more: [] }
  const bySlug = new Map(pages.map((p) => [p.slug, p]))
  const used = new Set<string>()
  const take = (slugs: readonly string[]) => slugs.flatMap((s) => {
    const p = bySlug.get(s)
    if (!p || used.has(s)) return []
    used.add(s)
    return [p]
  })
  const primary = take(menu.primary ?? [])
  const groups = (menu.groups ?? []).map((g) => ({ label: g.label, pages: take(g.pages) })).filter((g) => g.pages.length)
  const more = pages.filter((p) => !used.has(p.slug))
  // A group the manifest itself calls "More" is the same menu as the leftovers: one "More", not two.
  const own = groups.findIndex((g) => g.label.toLowerCase() === MORE.toLowerCase())
  if (own >= 0) {
    const [g] = groups.splice(own, 1)
    return { primary, groups, more: [...g.pages, ...more] }
  }
  return { primary, groups, more }
}

/**
 * How many tabs (widths in px, in order) fit in `available` px. When not all fit, room is kept for
 * the "More" button (`moreWidth`); `gap` is the space between items.
 */
export function fitCount(widths: readonly number[], available: number, moreWidth: number, gap = 0): number {
  const total = widths.reduce((s, w) => s + w, 0) + gap * Math.max(0, widths.length - 1)
  if (total <= available) return widths.length
  let used = moreWidth
  let n = 0
  for (const w of widths) {
    const next = used + gap + w
    if (next > available) break
    used = next
    n += 1
  }
  return n
}

/**
 * The first `count` tabs, and the rest. The page the person is on stays a tab: if it would fold,
 * it takes the last shown slot (and the tab it displaces folds instead).
 */
export function splitTabs<P extends NavPage>(tabs: readonly P[], count: number, active?: string): { shown: P[]; folded: P[] } {
  const n = Math.max(0, Math.min(count, tabs.length))
  const shown = tabs.slice(0, n)
  const folded = tabs.slice(n)
  const i = folded.findIndex((p) => p.slug === active)
  if (i >= 0 && n > 0) {
    const displaced = shown[n - 1]
    shown[n - 1] = folded[i]
    folded.splice(i, 1)
    folded.unshift(displaced)
  }
  return { shown, folded }
}

/** The group a page is under, for marking its menu as the current one. */
export function groupOf<P extends NavPage>(menu: AppMenu<P>, slug: string | undefined): string | null {
  if (!slug) return null
  for (const g of menu.groups) if (g.pages.some((p) => p.slug === slug)) return g.label
  return null
}
