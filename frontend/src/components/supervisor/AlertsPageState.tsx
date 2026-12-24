import type { Alert } from '@/api/alerts'
import { describeSelection } from '@/widget/pageState'
import { usePageState } from '@/widget/usePageState'
import { ALERTS_ACTION } from './useSupervisorReads'

/** Tells the agent panel which alerts the Runners screen is showing. Mounted only
 *  there: a page has one contributor at a time, and each screen declares its own. */
export function AlertsPageState({ alerts }: { alerts: readonly Alert[] }): null {
  const ids = alerts.map((a) => a.id)
  usePageState(
    () => describeSelection({ backingTool: `page_${ALERTS_ACTION}`, resource: 'supervisor.alerts', ids }),
    [ids.join(',')],
  )
  return null
}
