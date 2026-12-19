import { describe, expect, it } from 'vitest'
import type { Account, Category, Transaction } from '@/types'
import { anchoredCardBalances, bankForAccount, newestFirst, primaryTotal, sectionAccounts, spendBreakdown, withAnchoredBalances } from './account-insights'

const cat = (over: Partial<Category> = {}): Category => ({
  id: 'c', user_id: 'u', group_id: null, name: 'Food', icon: '', color: '', is_system: false,
  treat_as_transfer: false, is_ignored: false, is_business: false, ...over,
})

let seq = 0
const tx = (over: Partial<Transaction>): Transaction => ({
  id: `t${++seq}`, user_id: 'u', account_id: 'a', category_id: null, category: null, external_id: null,
  description: 'x', amount: 10, currency: 'USD', date: '2026-01-10', type: 'debit', source: 'sync',
  status: 'posted', payee: null, payee_id: null, payee_name: null, notes: null, transfer_pair_id: null,
  amount_primary: null, fx_rate_used: null, fx_fallback: false, installment_number: null,
  total_installments: null, installment_total_amount: null, installment_purchase_date: null,
  bill_id: null, effective_bill_date: null, splits: [], is_ignored: false, ...over,
})

const acc = (over: Partial<Account>): Account => ({
  id: over.id ?? 'a', user_id: 'u', connection_id: 'conn', external_id: null, name: 'Account', display_name: null,
  masked_number: null, institution_name: 'Chase Bank', institution_logo_url: null, type: 'checking', balance: 0,
  current_balance: 0, previous_balance: null, balance_primary: null, currency: 'USD', credit_limit: null,
  available_credit: null, statement_close_day: null, payment_due_day: null, next_close_date: null,
  next_due_date: null, minimum_payment: null, card_brand: null, card_level: null, is_closed: false, closed_at: null,
  ...over,
})

describe('anchoredCardBalances', () => {
  it('lowers the owed balance after a card payment and walks back from the bank balance', () => {
    const purchase = tx({ date: '2026-01-14', amount: 200 })
    const payment = tx({ date: '2026-01-15', type: 'credit', amount: 1000, transfer_pair_id: 'p' })
    const later = tx({ date: '2026-01-16', amount: 50 })
    const pending = tx({ date: '2026-01-17', amount: 30, status: 'pending' })
    const rows = newestFirst([purchase, payment, later, pending])
    const b = anchoredCardBalances(500, 'USD', rows, true)
    expect(b.get(pending.id)).toBe(500) // pending does not move the posted balance
    expect(b.get(later.id)).toBe(500)
    expect(b.get(payment.id)).toBe(450) // balance right after the payment
    expect(b.get(purchase.id)).toBe(1450) // before the payment it was higher
    const shown = withAnchoredBalances([purchase, payment], rows, b)
    expect(shown.map((r) => [r.id, r.runningBalance])).toEqual([[payment.id, 450], [purchase.id, 1450]])
  })

  it('refuses to guess when the chain is incomplete or crosses another currency', () => {
    const a = tx({ date: '2026-01-02' })
    const foreign = tx({ date: '2026-01-03', currency: 'EUR' })
    const newest = tx({ date: '2026-01-04' })
    expect([...anchoredCardBalances(100, 'USD', newestFirst([a, newest]), false).values()]).toEqual([null, null])
    const b = anchoredCardBalances(100, 'USD', newestFirst([a, foreign, newest]), true)
    expect(b.get(newest.id)).toBe(100)
    expect(b.get(foreign.id)).toBe(90)
    expect(b.get(a.id)).toBeNull()
  })
})

describe('spendBreakdown', () => {
  it('separates business, third-party splits and personal spending, netting refunds', () => {
    const items = [
      tx({ amount: 100, category: cat({ is_business: true, is_ignored: true }) }),
      tx({ amount: 80, category: cat(), splits: [
        { id: 's1', transaction_id: 'x', group_member_id: 'self', share_amount: 20, share_type: 'exact', share_pct: null, notes: null, created_at: '' },
        { id: 's2', transaction_id: 'x', group_member_id: 'mom', share_amount: 60, share_type: 'exact', share_pct: null, notes: null, created_at: '' },
      ] }),
      tx({ amount: 30, category: null }),
      tx({ amount: 10, type: 'credit', category: cat() }),
      tx({ amount: 999, type: 'credit', transfer_pair_id: 'pay' }),
      tx({ amount: 50, category: cat({ treat_as_transfer: true }) }),
      tx({ amount: 5, currency: 'EUR', category: cat() }),
      tx({ amount: 7, status: 'pending', category: cat() }),
    ]
    items.push(tx({ amount: 400, type: 'credit', category: cat({ is_business: true, treat_as_transfer: true }) }))
    items.push(tx({ amount: 3, category: cat({ is_ignored: true }) }))
    const r = spendBreakdown(items, 'USD', new Set(['self']))
    expect(r).toMatchObject({ total: 207, business: 100, others: 60, personal: 47, uncategorized: 30, pendingCount: 1, skippedCurrency: 1 })
    expect(r.business + r.others + r.personal).toBeCloseTo(r.total)
  })

  it('ignores income credits on cash accounts', () => {
    const items = [tx({ amount: 50, category: cat() }), tx({ amount: 5000, type: 'credit', category: cat() })]
    expect(spendBreakdown(items, 'USD', new Set(), false, false)).toMatchObject({ total: 50, personal: 50 })
  })

  it('uses primary-currency amounts when requested', () => {
    const r = spendBreakdown([tx({ amount: 10, amount_primary: 9, category: cat({ is_business: true }) })], 'USD', new Set(), true)
    expect(r.business).toBe(9)
  })
})

describe('bank grouping', () => {
  const card = (id: string, name: string, display: string | null = null) => acc({ id, name, display_name: display, type: 'credit_card' })
  it('splits an aggregator feed into Chase, American Express and Capital One', () => {
    const list = [
      acc({ id: '1', name: 'TOTAL CHECKING (0001)' }),
      acc({ id: '2', name: '360 Checking (0002)', display_name: 'Capital One 360 Checking' }),
      card('3', 'Blue Cash Everyday® (0003)'),
      card('4', 'Chase Sapphire Preferred (0004)'),
      card('5', 'Platinum (0005)', 'CapitalOne Platinum'),
      card('6', 'Quicksilver (0006)'),
    ]
    const sections = sectionAccounts(list, new Map([['conn', 'Chase Bank']]))
    expect(sections.map((s) => s.key)).toEqual(['cash', 'credit'])
    expect(sections[0].groups.map((g) => [g.bank, g.accounts.map((a) => a.id)])).toEqual([['Capital One', ['2']], ['Chase', ['1']]])
    expect(sections[1].groups.map((g) => [g.bank, g.accounts.map((a) => a.id)])).toEqual([
      ['American Express', ['3']], ['Capital One', ['5', '6']], ['Chase', ['4']],
    ])
  })

  it('lets an unnamed card inherit the single brand of its connection siblings', () => {
    const gold = acc({ id: 'g', name: 'gold', type: 'credit_card', institution_name: 'MeuPluggy', connection_id: 'p' })
    const nu = acc({ id: 'n', name: 'Nu Pagamentos S.A.', institution_name: 'MeuPluggy', connection_id: 'p' })
    expect(bankForAccount(gold, [gold, nu], 'MeuPluggy')).toBe('Nubank')
    const lone = acc({ id: 'l', name: 'Wallet', connection_id: null, institution_name: null })
    expect(bankForAccount(lone, [], null)).toBe('Manual')
  })

  it('totals in the primary currency or reports a missing conversion', () => {
    expect(primaryTotal([acc({ currency: 'EUR', current_balance: 10 }), acc({ currency: 'USD', current_balance: -5, balance_primary: -4.5 })], 'EUR')).toBe(5.5)
    expect(primaryTotal([acc({ currency: 'USD', current_balance: 1, balance_primary: null })], 'EUR')).toBeNull()
  })
})
