// What a finding asks of whoever opens the page of one thing (a project, a product, an agent). The server says it
// (`needs`, `fix_in.list`); this only reads it.
import type { BrainOutput } from '@/api/brain'

/** Whether a finding is only words to read. */
export const isReading = (o: BrainOutput) => o.needs === 'read'
/** Whether learning is too unsure of it to ask anyone yet. */
export const isUnsure = (o: BrainOutput) => o.needs === 'wait'
/** The other thing on whose list a finding shown on `here` is, because that has to change; null when it is this one's to
 * decide. Once it is closed it is nobody's to handle. */
export function handledIn(o: BrainOutput, here: string) {
  const list = o.fix_in?.list
  if (!list || !['open', 'accepted'].includes(o.status || 'open')) return null
  return list.object === here ? null : list
}
/** The ones that matter most first. */
export const best = (a: BrainOutput, b: BrainOutput) => (b.rank ?? 0) - (a.rank ?? 0) || b.created_at.localeCompare(a.created_at)
