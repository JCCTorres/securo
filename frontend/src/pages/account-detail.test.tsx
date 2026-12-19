import { renderToStaticMarkup } from 'react-dom/server'
import type { ReactNode } from 'react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import AccountDetailPage from './account-detail'

const data = vi.hoisted(() => ({ cutoff: null as string | null, hidden: false as boolean | undefined, total: 2, missingSummary: false }))
vi.mock('react-i18next', async importOriginal => ({
  ...await importOriginal<typeof import('react-i18next')>(),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } }),
}))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ canWrite: false }) }))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: null }) }))
vi.mock('@/lib/date-fns-locale', () => ({ resolveDateFnsLocale: () => undefined }))
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US', useDateLocale: () => 'en-US' }))
vi.mock('@/hooks/use-privacy-mode', () => ({ usePrivacyMode: () => ({ mask: (text: string) => text }) }))
vi.mock('@/components/transaction-dialog', () => ({ TransactionDialog: () => null }))
vi.mock('@/components/transfer-dialog', () => ({ TransferDialog: () => null }))
// Observe the actual page's chart input without depending on SVG layout in SSR.
vi.mock('recharts', () => ({ ResponsiveContainer: ({ children }: { children: ReactNode }) => children,
  AreaChart: ({ data }: { data: { balance: number }[] }) => <output>cycle:{data.at(-1)?.balance}</output>,
  Area: () => null, XAxis: () => null, YAxis: () => null, Tooltip: () => null }))
vi.mock('@tanstack/react-query', () => ({ useQueryClient: () => ({}), useQueries: () => [],
  useMutation: () => ({}), useQuery: ({ queryKey: [resource, id, part], enabled }: { queryKey: unknown[]; enabled?: boolean }) => {
    if (resource === 'accounts' && id === 'fixture-card') {
      if (!part) return { data: { id, name: 'Fixture card', currency: 'USD', type: 'credit_card',
        available_credit: 400, connection_id: null, current_balance: 0, transaction_tracking_start_date: data.cutoff } }
      if (part === 'summary') return { data: data.missingSummary ? undefined : { current_balance: -120, monthly_expenses: 100,
        has_untracked_cycle_rows: data.hidden } }
    }
    if (resource === 'transactions') {
      const rows = [{ id: 'before', description: 'Earlier purchase', date: '2031-04-09', amount: 60 },
        { id: 'on-boundary', description: 'Visible purchase', date: '2031-04-10', amount: 40 }]
      const all = rows.map(row => ({ ...row, type: 'debit', currency: 'USD' }))
      // Full-account ledger used to anchor the owed balance (not cycle-filtered).
      if ((id as { anchor_since?: string } | undefined)?.anchor_since) {
        return { data: enabled === false ? undefined : { items: [...all].reverse(), complete: true } }
      }
      const items = all.filter(row => !data.cutoff || row.date >= data.cutoff)
      return { data: { items, total: data.total } }
    }
    return { data: [] }
  } }))
const render = () => renderToStaticMarkup(<MemoryRouter initialEntries={['/accounts/fixture-card']}>
  <Routes><Route path="/accounts/:id" element={<AccountDetailPage />} /></Routes></MemoryRouter>)

beforeEach(() => {
  vi.useFakeTimers(); vi.setSystemTime(new Date(2031, 3, 20))
  data.cutoff = null; data.hidden = false; data.total = 2; data.missingSummary = false
})
afterEach(() => { vi.useRealTimers() })

describe('credit-card cycle detail', () => {
  it('does not substitute a manual account detail default for a missing ledger summary', () => {
    data.cutoff = '2031-04-10'; data.missingSummary = true
    const html = render()
    expect(html).toMatch(/accounts.currentBalance<\/p><p[^>]*>—/)
    expect(html).toMatch(/accounts.cycleBillTotal<\/p><p[^>]*>—/)
    expect(html).not.toContain('accounts.runningBalance</th>')
  })
  it.each([null, '2031-04-01'])('keeps the chart and running amounts for a complete cycle (%s)', cutoff => {
    data.cutoff = cutoff
    const html = render()
    expect(html).toContain('cycle:100')
    // Owed balance after each row, anchored on the $120 card balance.
    expect(html).toContain('accounts.owedBalance</th>')
    expect(html).toMatch(/\$120\.00<\/td>/)
    if (!cutoff) expect(html).toMatch(/\$80\.00<\/td>/)
    expect(html).toContain('Earlier purchase')
  })
  it.each([
    { hidden: true, total: 1 }, // The whole visible page can still omit a bill-linked purchase.
    { hidden: undefined, total: 1 }, // Old or unavailable summary cannot establish completeness.
    { hidden: false, total: 501 }, // The loaded page cannot establish running totals either.
  ])('shows full summary values, not a partial running balance: %j', fixture => {
    data.cutoff = '2031-04-10'; Object.assign(data, fixture)
    const html = render()
    expect(html).toContain('Visible purchase')
    expect(html).not.toContain('Earlier purchase')
    expect(html).toContain('-$40.00')
    expect(html).not.toContain('<output>cycle:')
    expect(html).not.toContain('accounts.runningBalance</th>')
    expect(html).not.toMatch(/>\$40\.00<\/td>/)
    expect(html).toMatch(/accounts.cycleBillTotal<\/p><p[^>]*>\$100\.00/)
    expect(html).toMatch(/accounts.currentBalance<\/p><p[^>]*>-\$120\.00/)
  })
})
