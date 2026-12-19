import type { Account, Transaction } from '@/types'

/**
 * Card balance after each transaction, anchored on the account's real current
 * balance (provider balance for connected cards) and walked back in time.
 *
 * Unlike the cycle-spending total, payments and refunds reduce the balance,
 * so a $1,080.60 payment visibly lowers what is owed. Values are the amount
 * owed in the account currency (positive = debt). Pending rows do not move the
 * balance (banks report the posted balance). Returns null for a row when the
 * chain cannot be proven (missing rows, foreign-currency row without an
 * account-currency amount) instead of guessing.
 */
export function anchoredCardBalances(
  owedNow: number | null,
  accountCurrency: string,
  newestFirst: Transaction[],
  complete: boolean,
  mode: 'provider' | 'ledger' = 'provider',
): Map<string, number | null> {
  const out = new Map<string, number | null>()
  let running: number | null = complete && owedNow != null && Number.isFinite(owedNow) ? owedNow : null
  for (const tx of newestFirst) {
    if (tx.source === 'opening_balance') { out.set(tx.id, null); continue }
    out.set(tx.id, running == null ? null : round2(running))
    if (running == null) continue
    // Provider balances (connected cards) are posted balances; the manual
    // ledger balance sums every non-ignored row, pending included.
    if (mode === 'provider' && tx.status !== 'posted') continue
    if (mode === 'ledger' && (tx.is_ignored || tx.category?.is_ignored)) continue
    if (tx.currency !== accountCurrency) { running = null; continue }
    const amt = Math.abs(Number(tx.amount))
    running = tx.type === 'debit' ? running - amt : running + amt
  }
  return out
}

/**
 * Newest-first by raw purchase date. The sort is stable, so same-day rows keep
 * the server order (created_at desc) they arrived in.
 */
export function newestFirst(items: Transaction[]): Transaction[] {
  return [...items].sort((a, b) => (a.date === b.date ? 0 : a.date < b.date ? 1 : -1))
}

/**
 * Orders the displayed rows like the anchor ledger so the running balance
 * reads monotonically top-down, then attaches each row's balance.
 */
export function withAnchoredBalances<T extends Transaction>(
  shown: T[],
  ledgerNewestFirst: Transaction[],
  balances: Map<string, number | null>,
): (T & { runningBalance: number | null })[] {
  const rank = new Map(ledgerNewestFirst.map((tx, i) => [tx.id, i]))
  return [...shown]
    .sort((a, b) => {
      if (a.date !== b.date) return a.date < b.date ? 1 : -1
      return (rank.get(a.id) ?? Number.MAX_SAFE_INTEGER) - (rank.get(b.id) ?? Number.MAX_SAFE_INTEGER)
    })
    .map((tx) => ({ ...tx, runningBalance: balances.get(tx.id) ?? null }))
}

export type SpendBreakdown = {
  total: number
  business: number
  others: number
  personal: number
  uncategorized: number
  pendingCount: number
  skippedCurrency: number
  count: number
}

/**
 * Splits the listed spending into Business (category flagged is_business),
 * third-party shares (native splits to non-self group members) and what is
 * truly personal. Refund credits net against their bucket; paired transfers,
 * card payments, opening balances and transfer-like categories are excluded,
 * mirroring the bill total (`monthly_expenses`).
 */
export function spendBreakdown(
  items: Transaction[],
  accountCurrency: string,
  selfMemberIds: Set<string>,
  usePrimary = false,
  netRefunds = true,
): SpendBreakdown {
  const r: SpendBreakdown = { total: 0, business: 0, others: 0, personal: 0, uncategorized: 0, pendingCount: 0, skippedCurrency: 0, count: 0 }
  for (const tx of items) {
    if (tx.source === 'opening_balance' || tx.transfer_pair_id) continue
    const cat = tx.category
    const business = cat?.is_business === true
    // Transfer-like categories (card payments, company repasses) are never spend.
    if (tx.is_ignored || cat?.treat_as_transfer) continue
    // Legacy ignored Business categories still count as Business spend.
    if (cat?.is_ignored && !business) continue
    // On cash accounts credits are income, not refunds of this spending.
    if (tx.type === 'credit' && !netRefunds) continue
    const raw = Math.abs(Number(tx.amount))
    const value = usePrimary
      ? (tx.amount_primary != null ? Math.abs(Number(tx.amount_primary)) : null)
      : (tx.currency === accountCurrency ? raw : null)
    if (value == null || !Number.isFinite(value)) { r.skippedCurrency += 1; continue }
    const sign = tx.type === 'debit' ? 1 : -1
    const amt = value * sign
    r.count += 1
    if (tx.status === 'pending') r.pendingCount += 1
    r.total += amt
    if (business) { r.business += amt; continue }
    // Split shares are in the transaction currency: apply them as a fraction.
    const othersRaw = (tx.splits ?? [])
      .filter((s) => !selfMemberIds.has(s.group_member_id))
      .reduce((acc, s) => acc + Math.abs(Number(s.share_amount)), 0)
    const fraction = raw > 0 ? Math.min(1, othersRaw / raw) : 0
    const othersSigned = amt * fraction
    r.others += othersSigned
    r.personal += amt - othersSigned
    if (!cat) r.uncategorized += amt - othersSigned
  }
  for (const k of ['total', 'business', 'others', 'personal', 'uncategorized'] as const) r[k] = round2(r[k])
  return r
}

const BANK_RULES: { bank: string; re: RegExp }[] = [
  { bank: 'American Express', re: /\b(AMEX|AMERICAN EXPRESS|BLUE CASH|DELTA SKYMILES|HILTON HONORS)\b/i },
  { bank: 'Capital One', re: /\b(CAPITAL ?ONE|QUICKSILVER|VENTURE ?ONE|VENTURE X|SAVOR|360 (CHECKING|PERFORMANCE|SAVINGS))\b/i },
  { bank: 'Chase', re: /\b(CHASE|SAPPHIRE|FREEDOM|SLATE|TOTAL CHECKING|INK BUSINESS)\b/i },
  { bank: 'Nubank', re: /\b(NUBANK|NU PAGAMENTOS)\b/i },
  { bank: 'Millennium BCP', re: /\b(MILLENN?IUM|BANCO COMERCIAL PORTUGU[EÊ]S)\b/i },
]

function matchBank(text: string): string | null {
  for (const r of BANK_RULES) if (r.re.test(text)) return r.bank
  return null
}

/**
 * Bank brand for an account. Aggregators (SimpleFIN, MeuPluggy) report every
 * account under one connection name, so infer from the account's own names
 * first; an account with no signal inherits the single brand of its
 * connection siblings, else the connection name.
 */
export function bankForAccount(account: Account, siblings: Account[], connectionName?: string | null): string {
  const own = matchBank(`${account.display_name ?? ''} ${account.name}`)
  if (own) return own
  const sib = new Set(siblings.filter((s) => s.id !== account.id)
    .map((s) => matchBank(`${s.display_name ?? ''} ${s.name}`)).filter((b): b is string => !!b))
  if (sib.size === 1) return [...sib][0]
  return matchBank(account.institution_name ?? '') ?? connectionName ?? account.institution_name ?? 'Manual'
}

export type BankGroup = { bank: string; accounts: Account[] }
export type AccountSection = { key: 'cash' | 'credit'; groups: BankGroup[]; accounts: Account[] }

/** Current accounts on top, credit cards below; each grouped by bank. */
export function sectionAccounts(list: Account[], connectionNames: Map<string, string>): AccountSection[] {
  const byConn = new Map<string, Account[]>()
  for (const a of list) if (a.connection_id) byConn.set(a.connection_id, [...(byConn.get(a.connection_id) ?? []), a])
  const sections: AccountSection[] = [
    { key: 'cash', groups: [], accounts: list.filter((a) => a.type !== 'credit_card') },
    { key: 'credit', groups: [], accounts: list.filter((a) => a.type === 'credit_card') },
  ]
  for (const s of sections) {
    const groups = new Map<string, Account[]>()
    for (const a of s.accounts) {
      const bank = bankForAccount(a, a.connection_id ? byConn.get(a.connection_id) ?? [] : [], a.connection_id ? connectionNames.get(a.connection_id) : null)
      groups.set(bank, [...(groups.get(bank) ?? []), a])
    }
    s.groups = [...groups.entries()].map(([bank, accounts]) => ({ bank, accounts })).sort((a, b) => a.bank.localeCompare(b.bank))
  }
  return sections
}

/** Sum of balances in the primary currency; null when any balance lacks a conversion. */
export function primaryTotal(accounts: Account[], primaryCurrency: string): number | null {
  let total = 0
  for (const a of accounts) {
    const v = a.currency === primaryCurrency ? Number(a.current_balance) : a.balance_primary
    if (v == null || !Number.isFinite(Number(v))) return null
    total += Number(v)
  }
  return round2(total)
}

function round2(v: number): number {
  return Math.round(v * 100) / 100
}
