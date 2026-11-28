# Account transaction tracking window

An account may carry a nullable `transaction_tracking_start_date` DATE. `NULL` keeps the existing behavior. When set, ordinary transaction presentation and personal reporting include transactions whose **original transaction date is on or after** the start date. Effective dates and bill-date overrides still determine the reporting period, but cannot bring an older transaction back into the tracked window.

The policy is evaluated when reading, not by changing transactions. Existing and newly imported backdated transactions stay in the database, keep their provider identities, categories, amounts and transfer links, and are excluded from tracked lists automatically. Clearing the policy restores visibility. Separate accounts on one connection may have different windows. A newly created or recreated account defaults to no cutoff; the policy is not inferred from a bank name or inherited across account identities.

## Filtered read models

- Transaction tables, searches, selected-ID exports, personal drill-downs and uncategorized counts/amounts.
- Dashboard personal income/expenses, Business deductions, category spending, income/expense reports, investment-contribution composition and budget actuals.
- Payee transaction analytics, group activity cards, calendar activity, MCP transaction aggregates and categorization selections.
- Virtual recurring activity uses each occurrence's date, not the recurring template's start date.
- Owner and invited shares use the source transaction's account policy consistently.

## Full-ledger boundaries

This is **not** the `is_ignored` flag, a deletion mechanism, or a financial adjustment. It does not change bank current balances, previous balances, bank/account daily history, credit-card statement/cycle totals, assets, goals, net worth, settlement obligations, transfer matching, sync/import or deduplication. Bank cash-flow forecasts and calendar balance deltas continue using the complete ledger, including hidden activity. Consequently a statement total or historical balance is not necessarily the sum of the tracked rows currently shown.

On a tracked credit card, the account detail page keeps the full bill total. If the selected cycle includes purchases before the tracking start (including purchases assigned to a later bill), or the complete list is unavailable, the page shows the current account balance instead of a daily spending curve and omits the per-transaction running balance. Visible purchases remain listed at their original amounts.

Full application backups retain the complete ledger and the policy. Ordinary transaction CSV exports follow the visible list. Internal lookup and mutation services retain ledger access; read-side visibility must not break stored relationships.

## Administration and rollback

Migration `067` adds the nullable field without activating it for any account. The value is exposed in account reads, but no self-service account-update field or new policy endpoint is introduced by this change. Configuration requires separately authorized, tenant-scoped administration with a row backup, exact field-delta verification and application readback. No private account identifiers or dates belong in code or migrations.

To reverse the presentation policy, restore the captured previous field value (normally `NULL`) only after checking current state. Do not restore an old whole database over newer banking activity. Code rollback can leave the additive nullable column in place; dropping it is not required to recover the previous application behavior.
