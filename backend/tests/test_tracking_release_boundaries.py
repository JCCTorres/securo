"""Tracking release boundaries, using only synthetic accounts and provider data."""
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock

from sqlalchemy import select

from app.models.account import Account
from app.models.category import Category
from app.models.credit_card_bill import CreditCardBill
from app.models.payee import Payee
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.providers.base import AccountData, TransactionData
from app.services import budget_service, connection_service, payee_service, transaction_service


async def test_budget_projections_apply_account_window_in_both_months(
    session, test_user, test_account, test_workspace,
):
    common = dict(user_id=test_user.id, workspace_id=test_workspace.id)
    currency = test_user.primary_currency
    category = Category(**common, name="Projected costs")
    other = Account(**common, name="Other", type="checking", currency=currency)
    session.add_all([category, other])
    await session.flush()
    for account, day, amount in [(test_account, 9, 60), (test_account, 10, 40), (other, 9, 7)]:
        start = date(2031, 3, day)
        session.add(RecurringTransaction(**common, account_id=account.id, category_id=category.id,
            description=f"Monthly fixture {amount}", amount=Decimal(amount), currency=currency,
            type="debit", frequency="monthly", start_date=start, next_occurrence=start))
    await session.commit()

    async def totals():
        entry, = await budget_service.get_budget_vs_actual(
            session, test_workspace.id, test_user.id, month=date(2031, 4, 1))
        return entry.actual_amount, entry.prev_month_amount

    assert await totals() == (107, 107)
    test_account.transaction_tracking_start_date = date(2031, 4, 10)
    await session.commit()
    assert await totals() == (47, 7)


async def test_payee_count_excludes_cross_workspace_legacy_reference(
    session, test_user, test_account, test_workspace,
):
    foreign = Workspace(name="Other workspace", kind="personal", created_by_user_id=test_user.id)
    payee = Payee(user_id=test_user.id, workspace_id=test_workspace.id, name="Local payee")
    session.add_all([foreign, payee])
    await session.flush()
    other = Account(user_id=test_user.id, workspace_id=foreign.id, name="Other", type="checking")
    session.add(other)
    await session.flush()
    for account in (test_account, other):
        session.add(Transaction(user_id=test_user.id, workspace_id=account.workspace_id,
            account_id=account.id, payee_id=payee.id, description="Legacy reference",
            amount=Decimal(5), currency="USD", date=date(2031, 4, 5), type="debit", source="manual"))
    await session.commit()
    listed, = await payee_service.get_payees(session, test_workspace.id)
    assert (listed.id, listed.transaction_count) == (payee.id, 1)


async def test_cycle_summary_marks_only_in_scope_hidden_rows(
    session, test_user, test_workspace, test_account, client, auth_headers,
):
    common = dict(user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id)
    test_account.type = "credit_card"
    cutoff, due = date(2031, 4, 10), date(2031, 5, 5)
    bill = CreditCardBill(**common, external_id="fixture-bill", due_date=due,
                          total_amount=Decimal(100), currency=test_account.currency)
    session.add(bill)
    await session.flush()
    for day, amount in [(date(2031, 4, 9), 60), (cutoff, 40)]:
        session.add(Transaction(**common, description="Cycle purchase", bill_id=bill.id,
            amount=Decimal(amount), currency=test_account.currency, date=day, type="debit", source="manual"))
    await session.commit()

    async def summary(**params):
        resp = await client.get(f"/api/accounts/{test_account.id}/summary", params=params, headers=auth_headers)
        assert resp.status_code == 200
        return resp.json()

    # The bill ID includes both purchases even outside the nominal date range.
    window = {"from": cutoff.isoformat(), "to": due.isoformat()}
    full = await summary(**window, bill_id=str(bill.id))
    assert full["monthly_expenses"] == 100
    assert not full["has_untracked_cycle_rows"]
    test_account.transaction_tracking_start_date = cutoff
    await session.commit()
    mixed = await summary(**window, bill_id=str(bill.id))
    assert mixed["has_untracked_cycle_rows"] is True
    assert mixed["monthly_expenses"] == full["monthly_expenses"]
    assert mixed["current_balance"] == full["current_balance"]
    complete = await summary(**window)
    assert complete["has_untracked_cycle_rows"] is False
    assert complete["monthly_expenses"] == 40


async def test_two_provider_syncs_preserve_account_policy_and_deduplicate_backfill(
    session, test_user, test_workspace, test_connection, test_account, monkeypatch,
):
    workspace_id, user_id, connection_id = test_workspace.id, test_user.id, test_connection.id
    currency = test_user.primary_currency
    cutoff = date(2031, 4, 10)
    test_account.transaction_tracking_start_date = cutoff
    test_account.currency = currency
    test_connection.settings = {"sync_assets": False}
    sister = Account(user_id=user_id, workspace_id=workspace_id, connection_id=connection_id,
                    external_id="sister-fixture", name="Sister", type="checking", currency=currency)
    session.add(sister)
    await session.commit()
    account_data = []
    for account in (test_account, sister):
        assert account.external_id is not None
        account_data.append(AccountData(account.external_id, account.name, "checking", Decimal(80), currency))
    tracked_id, sister_id = test_account.id, sister.id
    before = date(2031, 4, 9)
    by_account = {a.external_id: [TransactionData(f"old-{i}", "Backfill", Decimal(60), before, "debit", currency),
                                  TransactionData(f"new-{i}", "Boundary", Decimal(40), cutoff, "debit", currency)]
                  for i, a in enumerate(account_data)}
    # One boundary row already has a local identity and user metadata before either sync.
    existing = Transaction(user_id=user_id, workspace_id=workspace_id, account_id=tracked_id,
        external_id="new-0", description="Boundary", date=cutoff, amount=Decimal(40),
        currency=currency, type="debit", status="posted", source="sync", notes="Keep this note")
    session.add(existing)
    await session.commit()
    existing_id = existing.id
    provider = AsyncMock()
    provider.get_institution_logo.return_value = None
    provider.refresh_credentials.return_value = {"token": "fixture"}
    provider.get_accounts.return_value = account_data
    provider.get_transactions.side_effect = lambda creds, ext, since, **kwargs: by_account[ext]
    monkeypatch.setattr(connection_service, "get_provider", lambda _: provider)

    first_ids = None
    for _ in range(2):
        conn, _merged = await connection_service.sync_connection(session, connection_id, workspace_id, user_id)
        assert (conn.id, conn.status) == (connection_id, "active")
        accounts = (await session.execute(select(Account.id, Account.external_id,
            Account.transaction_tracking_start_date, Account.balance).where(Account.connection_id == connection_id))).all()
        assert set(accounts) == {(tracked_id, account_data[0].external_id, cutoff, 80),
                                 (sister_id, account_data[1].external_id, None, 80)}
        stored = (await session.execute(select(Transaction.id, Transaction.account_id, Transaction.external_id,
            Transaction.date, Transaction.amount).where(Transaction.source == "sync"))).all()
        assert len(stored) == 4
        assert {(aid, ext, day, amount) for _, aid, ext, day, amount in stored} == {
            (tracked_id, "old-0", before, 60), (tracked_id, "new-0", cutoff, 40),
            (sister_id, "old-1", before, 60), (sister_id, "new-1", cutoff, 40)}
        existing_row = next(row for row in stored if row.external_id == "new-0")
        assert existing_row.id == existing_id
        assert await session.scalar(select(Transaction.notes).where(Transaction.id == existing_id)) == "Keep this note"
        ids = {row.id for row in stored}
        if first_ids is not None:
            assert ids == first_ids
        first_ids = ids
        visible, count, _summary = await transaction_service.get_transactions(session, workspace_id, user_id)
        assert count == 3
        assert {tx.external_id for tx in visible} == {"new-0", "old-1", "new-1"}
    assert provider.get_accounts.await_count == 2
