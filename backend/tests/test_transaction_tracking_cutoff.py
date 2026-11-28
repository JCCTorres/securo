"""Synthetic read-policy regressions: tracking never edits the bank ledger."""
import importlib.util
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import func, select

from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.account import AccountRead, AccountUpdate
from app.services import account_service, dashboard_service, report_service, transaction_service
from app.services._query_filters import counts_as_personal_pnl, counts_as_pnl
from app.services.business_income_service import get_business_adjustment
from tests.test_business_income_adjustment import postgres_dates_on_sqlite as sqlite_dates  # noqa: F401

CUTOFF = date(2025, 4, 1)
BEFORE = date(2025, 3, 31)
AFTER = date(2025, 4, 2)


class _ListFilters(TypedDict, total=False):
    search: str
    uncategorized: bool
    include_opening_balance: bool
    transaction_ids: list[UUID]


async def seed(session, user, account, **overrides):
    values = dict(user_id=user.id, workspace_id=account.workspace_id,
                  account_id=account.id, description="Synthetic tracking fixture",
                  amount=Decimal("10"), amount_primary=Decimal("10"),
                  currency=user.primary_currency, date=CUTOFF,
                  type="credit", source="manual", status="posted")
    values.update(overrides)
    tx = Transaction(**values)
    session.add(tx)
    await session.commit()
    return tx


async def set_cutoff(session, account, value=CUTOFF):
    account.transaction_tracking_start_date = value
    await session.commit()


async def test_nullable_schema_serialization_and_no_update_surface(
    session, test_account, test_workspace, client, auth_headers,
):
    assert Account.__table__.c.transaction_tracking_start_date.nullable
    assert test_account.transaction_tracking_start_date is None
    assert "transaction_tracking_start_date" not in AccountUpdate.model_fields
    await set_cutoff(session, test_account)
    await session.refresh(test_account)
    assert test_account.transaction_tracking_start_date == CUTOFF
    assert AccountRead.model_validate(test_account).transaction_tracking_start_date == CUTOFF
    accounts = await account_service.get_accounts(session, test_workspace.id)
    assert accounts[0]["transaction_tracking_start_date"] == CUTOFF
    response = await client.get("/api/accounts", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()[0]["transaction_tracking_start_date"] == CUTOFF.isoformat()


async def test_raw_boundary_null_reversal_and_correlated_account_join(
    session, test_user, test_account, test_workspace,
):
    before = await seed(session, test_user, test_account, date=BEFORE,
                        effective_date=AFTER, effective_bill_date=AFTER)
    equal = await seed(session, test_user, test_account, date=CUTOFF,
                       effective_date=BEFORE, effective_bill_date=BEFORE)
    after = await seed(session, test_user, test_account, date=AFTER,
                       effective_date=BEFORE, effective_bill_date=BEFORE)
    async def ids(predicate):
        return set((await session.scalars(select(Transaction.id).join(Account).where(
            Transaction.workspace_id == test_workspace.id, predicate)) ).all())
    all_ids = {before.id, equal.id, after.id}
    assert await ids(counts_as_personal_pnl()) == all_ids
    await set_cutoff(session, test_account)
    assert await ids(counts_as_personal_pnl()) == {equal.id, after.id}
    assert await ids(counts_as_pnl()) == all_ids
    # A raw-after row still buckets into the earlier effective period.
    rows, total, _ = await transaction_service.get_transactions(
        session, test_workspace.id, test_user.id, from_date=BEFORE, to_date=BEFORE,
        accounting_mode="accrual")
    assert total == 2 and {tx.id for tx in rows} == {equal.id, after.id}
    await set_cutoff(session, test_account, None)
    assert await ids(counts_as_personal_pnl()) == all_ids


async def test_list_count_pagination_search_selection_and_backdated_import(
    session, test_user, test_account, test_workspace,
):
    hidden = await seed(session, test_user, test_account, date=BEFORE)
    visible = [await seed(session, test_user, test_account, date=day)
               for day in (CUTOFF, AFTER)]
    opening = await seed(session, test_user, test_account, date=BEFORE, source="opening_balance")
    await set_cutoff(session, test_account)
    for page in (1, 2):
        rows, total, summary = await transaction_service.get_transactions(
            session, test_workspace.id, test_user.id, page=page, limit=1, include_summary=True)
        assert total == 2 and len(rows) == 1
        assert rows[0].id in {tx.id for tx in visible}
        assert summary is not None
        assert summary["income"] == 20
    cases: list[_ListFilters] = [
        {"search": "Synthetic"}, {"uncategorized": True}, {"include_opening_balance": True},
        {"transaction_ids": [hidden.id, opening.id, visible[0].id], "include_opening_balance": True},
    ]
    for filters in cases:
        rows, total, _ = await transaction_service.get_transactions(
            session, test_workspace.id, test_user.id, **filters)
        assert hidden.id not in {tx.id for tx in rows}
        assert opening.id not in {tx.id for tx in rows}
        assert total == (1 if "transaction_ids" in filters else 2)
    new = await seed(session, test_user, test_account, date=BEFORE,
                     source="sync", external_id="synthetic-new-backdated")
    rows, total, _ = await transaction_service.get_transactions(
        session, test_workspace.id, test_user.id)
    assert total == 2 and new.id not in {tx.id for tx in rows}
    assert await session.scalar(select(func.count()).select_from(Transaction)) == 5


async def test_account_policy_is_not_connection_or_workspace_policy(
    session, test_user, test_account, test_workspace,
):
    sibling = Account(user_id=test_user.id, workspace_id=test_workspace.id,
                      connection_id=test_account.connection_id, name="Synthetic sibling",
                      type="checking", currency=test_user.primary_currency)
    other_ws = Workspace(name="Synthetic other", kind="personal", created_by_user_id=test_user.id)
    session.add_all([sibling, other_ws])
    await session.flush()
    foreign = Account(user_id=test_user.id, workspace_id=other_ws.id,
                      name="Synthetic foreign", type="checking", currency=test_user.primary_currency)
    session.add(foreign)
    await session.commit()
    await seed(session, test_user, test_account, date=BEFORE)
    sibling_tx = await seed(session, test_user, sibling, date=BEFORE)
    foreign_tx = await seed(session, test_user, foreign, date=BEFORE)
    await set_cutoff(session, test_account)
    rows, total, _ = await transaction_service.get_transactions(session, test_workspace.id, test_user.id)
    assert total == 1 and rows[0].id == sibling_tx.id
    rows, total, _ = await transaction_service.get_transactions(session, other_ws.id, test_user.id)
    assert total == 1 and rows[0].id == foreign_tx.id


async def test_detail_get_hides_but_internal_lookup_preserves_ledger(
    session, test_user, test_account, test_workspace, client, auth_headers,
):
    hidden = await seed(session, test_user, test_account, date=BEFORE)
    visible = await seed(session, test_user, test_account)
    await set_cutoff(session, test_account)
    for tx, status in ((hidden, 404), (visible, 200)):
        response = await client.get(f"/api/transactions/{tx.id}", headers=auth_headers)
        assert response.status_code == status
    assert await transaction_service.get_transaction(session, hidden.id, test_workspace.id) is hidden
    await set_cutoff(session, test_account, None)
    assert (await client.get(f"/api/transactions/{hidden.id}", headers=auth_headers)).status_code == 200


async def test_dashboard_business_pending_queue_and_bank_history_preservation(
    session, test_user, test_account, test_workspace,
):
    cost = Category(user_id=test_user.id, name="Synthetic Business", is_business=True)
    session.add(cost)
    await session.commit()
    for raw_day in (BEFORE, CUTOFF):
        await seed(session, test_user, test_account, date=raw_day, effective_bill_date=AFTER,
                   amount=Decimal("100"), amount_primary=Decimal("100"))
        await seed(session, test_user, test_account, date=raw_day, effective_bill_date=AFTER,
                   type="debit", category_id=cost.id, amount=Decimal("20"), amount_primary=Decimal("20"))
    async def dashboard():
        return await dashboard_service.get_summary(session, test_workspace.id, test_user.id, month=CUTOFF)
    async def protected():
        rows = (await session.execute(select(*Transaction.__table__.c).order_by(Transaction.id))).all()
        accounts = await account_service.get_accounts(session, test_workspace.id)
        balances = [(a["current_balance"], a["previous_balance"], a["balance"]) for a in accounts]
        history = await account_service.get_account_balance_history(
            session, test_account.id, test_workspace.id, BEFORE, AFTER)
        return rows, balances, history
    old = await dashboard()
    before = await protected()
    await set_cutoff(session, test_account)
    actual = await dashboard()
    assert actual.income_adjustment.gross_income == 100
    assert actual.income_adjustment.business_deduction == 20
    assert actual.income_adjustment.net_income == actual.monthly_income_primary == 80
    assert actual.pending_categorization == 1
    assert actual.pending_categorization_amount == 100
    assert actual.total_balance == old.total_balance
    assert await protected() == before
    _, _, summary = await transaction_service.get_transactions(
        session, test_workspace.id, test_user.id, user_pnl_only=True,
        txn_type="credit", include_summary=True, from_date=CUTOFF, to_date=AFTER)
    assert summary is not None
    assert summary["income_adjustment"].gross_income == 100
    assert summary["income_adjustment"].business_deduction == 20
    direct = await get_business_adjustment(session, test_workspace.id, test_user.id,
        None, None, test_user.primary_currency,
        transaction_ids=select(Transaction.id))
    assert direct.deduction == 20
    await set_cutoff(session, test_account, None)
    restored = await dashboard()
    assert restored.income_adjustment == old.income_adjustment
    assert await protected() == before


@pytest.mark.parametrize("invited", [False, True])
async def test_owner_and_invited_split_parents_follow_their_account_policy(
    session, test_user, test_account, test_workspace, invited,
):
    from app.models.group import Group, GroupMember
    from app.models.transaction_split import TransactionSplit
    from app.models.user import User
    owner, account, workspace = test_user, test_account, test_workspace
    if invited:
        owner = User(email="synthetic-tracking-owner@example.test", hashed_password="unused",
                     preferences={"currency_display": test_user.primary_currency})
        session.add(owner)
        await session.flush()
        workspace = Workspace(name="Synthetic shared", kind="personal", created_by_user_id=owner.id)
        session.add(workspace)
        await session.flush()
        account = Account(user_id=owner.id, workspace_id=workspace.id, name="Synthetic shared",
                          type="checking", currency=test_user.primary_currency)
        session.add(account)
    group = Group(user_id=owner.id, workspace_id=workspace.id, name="Synthetic split",
                  default_currency=test_user.primary_currency)
    session.add(group)
    await session.flush()
    own = GroupMember(group_id=group.id, name="Owner", is_self=True)
    other = GroupMember(group_id=group.id, name="Other", is_self=False,
                        linked_user_id=test_user.id if invited else None)
    session.add_all([own, other])
    await session.commit()
    for raw_day in (BEFORE, CUTOFF):
        tx = await seed(session, owner, account, date=raw_day, effective_bill_date=AFTER,
                        amount=Decimal("100"), amount_primary=Decimal("100"))
        session.add_all([
            TransactionSplit(transaction_id=tx.id, group_member_id=own.id,
                             share_amount=Decimal("60"), share_type="exact"),
            TransactionSplit(transaction_id=tx.id, group_member_id=other.id,
                             share_amount=Decimal("40"), share_type="exact"),
        ])
        await session.commit()
    await set_cutoff(session, account)
    rows, total, summary = await transaction_service.get_transactions(
        session, test_workspace.id, test_user.id, user_pnl_only=True, include_summary=True,
        from_date=CUTOFF, to_date=AFTER)
    assert total == 1 and len(rows) == 1
    expected = 40 if invited else 60
    assert summary is not None
    assert summary["income_adjustment"].gross_income == expected
    actual = await dashboard_service.get_summary(session, test_workspace.id, test_user.id, month=CUTOFF)
    assert actual.income_adjustment is not None
    assert actual.income_adjustment.gross_income == expected


async def test_recurring_occurrences_opt_in_and_display_without_ledger_change(
    session, test_user, test_account, test_workspace,
):
    from app.models.recurring_transaction import RecurringTransaction
    # Weekly occurrences cross the policy boundary; accountless rules remain visible.
    for account_id, description in ((test_account.id, "Synthetic tracked"), (None, "Synthetic accountless")):
        session.add(RecurringTransaction(user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=account_id, description=description, amount=Decimal("10"),
            currency=test_user.primary_currency, type="credit", frequency="weekly",
            start_date=date(2025, 3, 25), next_occurrence=date(2025, 3, 25), auto_generate=False))
    await session.commit()
    await set_cutoff(session, test_account)
    args = (session, test_workspace.id, date(2025, 3, 1), date(2025, 4, 8))
    ledger = await dashboard_service._get_recurring_projections(*args)
    tracked = await dashboard_service._get_recurring_projections(*args, respect_tracking_cutoff=True)
    assert len(ledger) == 4 and len(tracked) == 3
    assert sum(p["date"] == CUTOFF for p in tracked) == 2
    march = await dashboard_service.get_projected_transactions(session, test_workspace.id, test_user.id, BEFORE)
    assert len(march) == 1 and march[0].description == "Synthetic accountless"
    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id, month=BEFORE)
    assert summary.income_adjustment is not None
    assert summary.income_adjustment.projected_income == 10
    assert summary.income_adjustment.gross_income == 10
    assert await dashboard_service._get_recurring_projections(*args) == ledger


@pytest.mark.usefixtures("sqlite_dates")
async def test_report_investment_contributions_and_income_components(
    session, test_user, test_account, test_workspace, monkeypatch,
):
    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2025, 4, 30)
    monkeypatch.setattr(report_service, "date", FixedDate)
    inv = Category(user_id=test_user.id, name="Synthetic contribution", treat_as_transfer=True)
    cost = Category(user_id=test_user.id, name="Synthetic cost", is_business=True)
    session.add_all([inv, cost])
    await session.commit()
    for raw_day in (BEFORE, CUTOFF):
        for typ, category, amount in (("credit", None, "100"), ("debit", cost.id, "20"), ("debit", inv.id, "30")):
            await seed(session, test_user, test_account, date=raw_day, effective_bill_date=AFTER,
                type=typ, category_id=category, amount=Decimal(amount), amount_primary=Decimal(amount))
    await set_cutoff(session, test_account)
    report = await report_service.get_income_expenses_report(session, test_workspace.id, test_user.id, months=1)
    assert report.meta.income_adjustment is not None
    assert report.meta.income_adjustment.gross_income == 100
    assert report.meta.income_adjustment.business_deduction == 20
    assert report.meta.income_adjustment.net_income == 80
    assert sum(c.value for c in report.composition if c.group == "income") == 100
    assert sum(c.total for c in report.category_trend if c.group == "income") == 100
    assert sum(c.value for c in report.composition if c.group == "investments") == 30


@pytest.mark.usefixtures("sqlite_dates")
async def test_manual_balances_assets_networth_cashflow_and_bill_totals_stay_full_ledger(
    session, test_user, test_account, test_workspace, monkeypatch,
):
    from app.models.asset import Asset
    from app.models.credit_card_bill import CreditCardBill
    from app.models.recurring_transaction import RecurringTransaction

    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2025, 4, 2)
    monkeypatch.setattr(report_service, "date", FixedDate)
    monkeypatch.setattr(dashboard_service, "date", FixedDate)
    manual = Account(user_id=test_user.id, workspace_id=test_workspace.id,
                     name="Synthetic manual", type="checking", currency=test_user.primary_currency)
    asset = Asset(user_id=test_user.id, workspace_id=test_workspace.id,
                  name="Synthetic asset", type="other", currency=test_user.primary_currency,
                  purchase_date=BEFORE, purchase_price=Decimal("75"))
    test_account.type = "credit_card"
    session.add_all([manual, asset])
    await session.flush()
    bill = CreditCardBill(user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, external_id="synthetic-bill", due_date=AFTER,
        total_amount=Decimal("20"), currency=test_user.primary_currency)
    session.add(bill)
    await session.commit()
    for raw_day in (BEFORE, CUTOFF):
        await seed(session, test_user, manual, date=raw_day)
        await seed(session, test_user, test_account, date=raw_day, type="debit", bill_id=bill.id)
    session.add(RecurringTransaction(user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=manual.id, description="Synthetic ledger forecast", amount=Decimal("30"),
        currency=test_user.primary_currency, type="credit", frequency="monthly",
        start_date=date(2025, 4, 5), next_occurrence=date(2025, 4, 5), auto_generate=False))
    await session.commit()

    async def protected():
        networth = await report_service.get_net_worth_report(session, test_workspace.id, test_user.id, months=1)
        cashflow = await report_service.get_cash_flow_report(session, test_workspace.id, test_user.id, months=1)
        history = await account_service.get_account_balance_history(
            session, manual.id, test_workspace.id, BEFORE, AFTER)
        bill_summary = await account_service.get_account_summary(
            session, test_account.id, test_workspace.id, BEFORE, AFTER, bill_id=bill.id)
        cycle_summary = await account_service.get_account_summary(
            session, test_account.id, test_workspace.id, BEFORE, AFTER)
        assert bill_summary is not None and cycle_summary is not None
        ledger_fields = ("current_balance", "monthly_income", "monthly_expenses")
        return (networth, cashflow, history,
                {key: bill_summary[key] for key in ledger_fields},
                {key: cycle_summary[key] for key in ledger_fields},
                (await session.execute(select(*Asset.__table__.c))).all(),
                (await session.execute(select(*CreditCardBill.__table__.c))).all())

    before = await protected()
    assert before[2][-1]["balance"] == 20
    assert before[3]["monthly_expenses"] == before[4]["monthly_expenses"] == 20
    # A future cutoff also proves ledger forecasts do not become presentation forecasts.
    await set_cutoff(session, manual, date(2025, 5, 1))
    await set_cutoff(session, test_account)
    assert await protected() == before
    rows, total, _ = await transaction_service.get_transactions(
        session, test_workspace.id, test_user.id, bill_id=bill.id)
    assert total == 1 and rows[0].date == CUTOFF


def test_schema_only_migration_default_null_and_reversible():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, text
    versions = Path(__file__).resolve().parents[1] / "alembic"
    assert ScriptDirectory(str(versions)).get_current_head() == "067"
    spec = importlib.util.spec_from_file_location("tracking_migration", versions / "versions/067_account_transaction_tracking.py")
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == "066"
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT, balance NUMERIC)"))
        connection.execute(text("INSERT INTO accounts VALUES (1, 'Synthetic', 123)"))
        with patch.object(migration, "op", Operations(MigrationContext.configure(connection))):
            migration.upgrade()
            assert connection.execute(text("SELECT transaction_tracking_start_date FROM accounts")).scalar_one() is None
            connection.execute(text("UPDATE accounts SET transaction_tracking_start_date = '2025-04-01'"))
            migration.downgrade()
            assert connection.execute(text("SELECT * FROM accounts")).one() == (1, "Synthetic", 123)
            migration.upgrade()
            assert connection.execute(text("SELECT transaction_tracking_start_date FROM accounts")).scalar_one() is None
    engine.dispose()
