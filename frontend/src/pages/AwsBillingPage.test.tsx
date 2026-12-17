// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

import type { AwsBillingMonth, AwsBillingTrend, AwsBillingUploadResult } from '@/api/awsBilling'

const getAwsBilling = vi.fn<() => Promise<AwsBillingTrend>>()
const uploadAwsBilling = vi.fn<(r: unknown) => Promise<AwsBillingUploadResult>>()
vi.mock('@/api/awsBilling', () => ({ getAwsBilling, uploadAwsBilling }))

const { AwsBillingPage } = await import('./AwsBillingPage')

function month(m: string, total: number, partial = false): AwsBillingMonth {
  return {
    month: m, partial, as_of: partial ? '2026-12-17' : `${m}-28`, total,
    apps: { 'connect-labs': { direct: total * 0.5, shared_est: 0 }, 'canopy-web': { direct: total * 0.3, shared_est: total * 0.2 } },
    by_pool: { 'canopy-web': { fargate: total * 0.3, shared: total * 0.2 }, 'connect-labs': { fargate: total * 0.5 } },
    top_lines: [['Amazon RDS', 'InstanceUsage:db.t4g.large', 40]],
  }
}

function trend(months: AwsBillingMonth[]): AwsBillingTrend {
  return {
    account: '858923557655', apps: ['connect-labs', 'canopy-web'], months, can_upload: true,
    latest: months.length ? {
      generated: '2026-12-17', uploaded_at: '2026-12-17T10:00:00Z', uploaded_by: 'ada@dimagi-ai.com', tag_key: 'app',
      services: [{ service: 'labs-jj-canopy-web', app: 'canopy-web', desired: 2, vcpu: 1, gb: 2 }],
      repos: [{ repo: 'labs-jj-ace-web', app: 'ace-web', images: 300, untagged: 200, gb: 40, lifecycle: false }],
      untagged: [], stopped: [], rds: [],
    } : null,
    uploads: [],
  }
}

afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('AwsBillingPage', () => {
  it('shows the last full month, the month so far and each month by app', async () => {
    getAwsBilling.mockResolvedValue(trend([month('2026-10', 1000), month('2026-11', 1200), month('2026-12', 600, true)]))
    render(<MemoryRouter><AwsBillingPage /></MemoryRouter>)

    expect((await screen.findAllByText('$1,200')).length).toBeGreaterThan(0)
    expect(screen.getByText(/^\+20% vs Oct/)).toBeTruthy()
    expect(screen.getByText(/On pace for/)).toBeTruthy()
    expect(screen.getByTestId('aws-billing-chart')).toBeTruthy()
    const table = screen.getByTestId('aws-billing-table')
    const rows = within(table).getAllByRole('row')
    expect(rows[1].textContent).toContain('(to 2026-12-17)')   // newest first, partial marked
    expect(rows[2].textContent).toContain('$600')              // connect-labs half of November
    expect(screen.getByText(/labs-jj-ace-web has no lifecycle policy/)).toBeTruthy()
  })

  it('says how to get data when there is none', async () => {
    getAwsBilling.mockResolvedValue(trend([]))
    render(<MemoryRouter><AwsBillingPage /></MemoryRouter>)
    expect(await screen.findByText('No billing data yet.')).toBeTruthy()
  })

  it('uploads a chosen report and reloads', async () => {
    getAwsBilling.mockResolvedValue(trend([]))
    uploadAwsBilling.mockResolvedValue({ id: 1, account: '1', generated: '2026-12-17', written: ['2026-11', '2026-12'], skipped: [] })
    render(<MemoryRouter><AwsBillingPage /></MemoryRouter>)
    await screen.findByText('No billing data yet.')
    const report = { account: '1', generated: '2026-12-17', windows: [] }
    const file = new File([JSON.stringify(report)], 'spend.json', { type: 'application/json' })
    fireEvent.change(screen.getByTestId('aws-billing-file'), { target: { files: [file] } })
    await waitFor(() => expect(uploadAwsBilling).toHaveBeenCalledWith(report))
    expect(await screen.findByText('Uploaded: 2 months updated.')).toBeTruthy()
    expect(getAwsBilling).toHaveBeenCalledTimes(2)
  })

  it('refuses a file that is not JSON without calling the server', async () => {
    getAwsBilling.mockResolvedValue(trend([]))
    render(<MemoryRouter><AwsBillingPage /></MemoryRouter>)
    await screen.findByText('No billing data yet.')
    const file = new File(['not json'], 'bill.csv', { type: 'text/csv' })
    fireEvent.change(screen.getByTestId('aws-billing-file'), { target: { files: [file] } })
    expect(await screen.findByText(/bill.csv is not JSON/)).toBeTruthy()
    expect(uploadAwsBilling).not.toHaveBeenCalled()
  })
})
