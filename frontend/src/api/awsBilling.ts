// The labs AWS bill's monthly trend per app (apps/aws_billing). canopy-web reads
// nothing from AWS: the numbers are Ada's `bin/ada-aws-spend --json`, uploaded.
import { apiV2 } from './client.v2'
import { ensureOk } from './problem'
import type { components } from './generated'

export type AwsBillingTrend = components['schemas']['AwsBillingTrendOut']
export type AwsBillingMonth = components['schemas']['AwsBillingMonthOut']
export type AwsBillingUploadResult = components['schemas']['AwsBillingUploadResultOut']

export async function getAwsBilling(): Promise<AwsBillingTrend> {
  const res = await apiV2.GET('/api/aws-billing', {})
  ensureOk(res, 'Could not load the AWS bill')
  return res.data as unknown as AwsBillingTrend
}

/** Upload a report exactly as `ada-aws-spend --json` printed it. */
export async function uploadAwsBilling(report: unknown): Promise<AwsBillingUploadResult> {
  const res = await apiV2.POST('/api/aws-billing/uploads', {
    body: report as components['schemas']['AwsBillingReportIn'],
  })
  ensureOk(res, 'Could not upload the report')
  return res.data as unknown as AwsBillingUploadResult
}
