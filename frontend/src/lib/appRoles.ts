/** What an app member's `scope` (`{ apps: { "<app key>": app role or roles } }`) says, one app at a time. */
type AppRoles = string | readonly string[]
export const appsOf = (scope: unknown): Record<string, AppRoles> => (scope as { apps?: Record<string, AppRoles> } | undefined)?.apps ?? {}

/** The app roles it names in one app; none when they are not in it. */
export function rolesIn(scope: unknown, appKey: string): string[] {
  const held = appsOf(scope)[appKey]
  return typeof held === 'string' ? [held] : [...(held ?? [])]
}
