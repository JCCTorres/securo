"""Read-model cutoffs must not rewrite the underlying ledger.

These tests require the shared account policy/model and query predicate. No
fallback predicate is installed here: integration must exercise the real helper.
"""
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.account import Account
from app.models.category import Category
from app.models.group import Group, GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.payee import Payee
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.models.workspace import Workspace
from app.services import balance_service, group_service, payee_service, search_service
from app.services import transaction_calendar_service as calendar_service
from mcp_server.auth import CallContext
from mcp_server.tools.aggregate import aggregate
from mcp_server.tools.proposals import propose_categorize


@pytest_asyncio.fixture
async def surface_rows(session, test_user, test_workspace):
    common = dict(user_id=test_user.id, workspace_id=test_workspace.id)
    tracked = Account(
        id=uuid.uuid4(), **common, name="Tracked", type="checking",
        currency="BRL", balance=Decimal("1234"),
        transaction_tracking_start_date=date(2028, 4, 10),
    )
    legacy = Account(
        id=uuid.uuid4(), **common, name="Legacy", type="checking",
        currency="BRL", balance=Decimal("4321"),
    )
    future = Account(
        id=uuid.uuid4(), **common, name="Future", type="checking",
        currency="BRL", balance=Decimal("789"),
        transaction_tracking_start_date=date(2028, 5, 1),
    )
    visible_category = Category(id=uuid.uuid4(), **common, name="Current")
    hidden_category = Category(id=uuid.uuid4(), **common, name="Old")
    payee = Payee(id=uuid.uuid4(), **common, name="Counterparty")
    session.add_all([tracked, legacy, future, visible_category, hidden_category, payee])
    await session.flush()
    rows = []
    specs = [
        (tracked, 8, "100", "debit", hidden_category, 20),
        (tracked, 9, "200", "credit", hidden_category, 20),
        (future, 20, "300", "debit", hidden_category, 20),
        (tracked, 10, "10", "debit", visible_category, 1),
        (tracked, 11, "5", "credit", visible_category, 1),
        (legacy, 1, "20", "debit", None, 1),
    ]
    for account, day, amount, kind, category, effective_day in specs:
        tx = Transaction(
            id=uuid.uuid4(), **common, account_id=account.id,
            payee_id=payee.id, category_id=category.id if category else None,
            description=f"signal {day}", amount=Decimal(amount), currency="BRL",
            date=date(2028, 4, day), effective_date=date(2028, 4, effective_day),
            effective_bill_date=date(2028, 4, effective_day), type=kind,
            status="posted", source="manual",
        )
        session.add(tx)
        rows.append(tx)
    await session.commit()
    return SimpleNamespace(
        user=test_user, workspace=test_workspace, tracked=tracked, legacy=legacy,
        future=future, payee=payee, visible_category=visible_category,
        hidden_category=hidden_category, hidden=rows[:3], visible=rows[3:], all=rows,
    )


async def _ledger_snapshot(session):
    # Compare persisted columns, not transient ORM attributes populated by reads.
    return [
        (await session.execute(select(model.__table__).order_by(model.id))).all()
        for model in (Transaction, TransactionSplit, RecurringTransaction, GroupSettlement)
    ] + [(await session.execute(select(*[
        column for column in Account.__table__.columns
        if column.key != "transaction_tracking_start_date"
    ]).order_by(Account.id))).all()]


@pytest.mark.asyncio
async def test_search_filters_before_limit_and_uses_raw_date(session, surface_rows):
    f = surface_rows
    before = await _ledger_snapshot(session)
    hits = await search_service.search_all(
        session, f.workspace.id, f.user.id, "signal", per_type_limit=2
    )
    assert [hit["id"] for hit in hits if hit["type"] == "transaction"] == [
        str(f.visible[1].id), str(f.visible[0].id)
    ]
    assert await _ledger_snapshot(session) == before


@pytest.mark.asyncio
async def test_payee_counts_totals_last_date_and_common_category(session, surface_rows):
    f = surface_rows
    before = await _ledger_snapshot(session)
    payees = await payee_service.get_payees(session, f.workspace.id)
    assert [(p.id, p.transaction_count) for p in payees] == [(f.payee.id, 3)]
    # Existing date-argument behavior is deliberately not refactored by this change.
    summary = await payee_service.get_payee_summary(
        session, f.payee.id, f.workspace.id,
        start_date=date(2028, 4, 30), end_date=date(2028, 4, 30),
    )
    assert summary["total_spent"] == Decimal("30")
    assert summary["total_received"] == Decimal("5")
    assert summary["transaction_count"] == 3
    assert summary["payee"].transaction_count == 3
    assert summary["last_transaction_date"] == date(2028, 4, 11)
    assert summary["most_common_category"].id == f.visible_category.id
    assert await _ledger_snapshot(session) == before


@pytest.mark.asyncio
async def test_hidden_only_payee_has_no_analytics(session, surface_rows):
    f = surface_rows
    for tx in f.visible:
        tx.payee_id = None
    await session.commit()
    payees = await payee_service.get_payees(session, f.workspace.id)
    assert payees[0].transaction_count == 0
    summary = await payee_service.get_payee_summary(session, f.payee.id, f.workspace.id)
    assert summary["total_spent"] == summary["total_received"] == 0
    assert summary["transaction_count"] == 0
    assert summary["last_transaction_date"] is None
    assert summary["most_common_category"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("metric,expected", [("sum", 15), ("count", 2), ("avg", 7.5)])
async def test_mcp_aggregate_cannot_bypass_cutoff_with_account_ids(
    session, surface_rows, metric, expected
):
    f = surface_rows
    result = await aggregate(
        session=session, ctx=CallContext(user_id=f.user.id, workspace_id=f.workspace.id),
        group_by="account", metric=metric,
        account_ids=[str(f.tracked.id), str(f.future.id)], status="all",
        exclude_transfers=False,
    )
    assert result["total"] == 1
    assert result["items"] == [
        {"bucket": str(f.tracked.id), "label": None, "value": expected, "count": 2}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("apply", [False, True])
async def test_categorize_explicit_ids_exclude_hidden_rows(
    session, surface_rows, monkeypatch, apply
):
    f = surface_rows
    update = AsyncMock(return_value=3)
    monkeypatch.setattr(
        "mcp_server.tools.proposals.transaction_service.bulk_update_category", update
    )
    before = await _ledger_snapshot(session)
    result = await propose_categorize(
        session=session,
        ctx=CallContext(user_id=f.user.id, workspace_id=f.workspace.id, external=True),
        transaction_ids=[str(tx.id) for tx in f.all],
        category_id=str(f.visible_category.id), apply=apply,
    )
    assert result["affected_count"] == 3
    assert {row["id"] for row in result["affected"]} == {str(tx.id) for tx in f.visible}
    assert set(result["missing_ids"]) == {str(tx.id) for tx in f.hidden}
    if apply:
        update.assert_awaited_once()
        assert update.await_args is not None
        assert set(update.await_args.args[2]) == {tx.id for tx in f.visible}
    else:
        update.assert_not_awaited()
    assert await _ledger_snapshot(session) == before


@pytest.mark.asyncio
async def test_null_policy_reversal_restores_all_surfaces_without_ledger_changes(
    session, surface_rows
):
    f = surface_rows
    before = await _ledger_snapshot(session)
    f.tracked.transaction_tracking_start_date = None
    f.future.transaction_tracking_start_date = None
    await session.commit()
    hits = await search_service.search_all(session, f.workspace.id, f.user.id, "signal", 20)
    assert {h["id"] for h in hits if h["type"] == "transaction"} == {str(t.id) for t in f.all}
    summary = await payee_service.get_payee_summary(session, f.payee.id, f.workspace.id)
    assert summary["transaction_count"] == 6
    assert summary["total_spent"] == Decimal("430")
    assert summary["total_received"] == Decimal("205")
    assert summary["last_transaction_date"] == date(2028, 4, 20)
    assert summary["most_common_category"].id == f.hidden_category.id
    assert await _ledger_snapshot(session) == before
    assert (f.tracked.balance, f.legacy.balance, f.future.balance) == (
        Decimal("1234"), Decimal("4321"), Decimal("789")
    )


@pytest.mark.asyncio
async def test_calendar_visibility_preserves_full_actual_and_projected_balances(
    session, surface_rows
):
    f = surface_rows
    recurring = RecurringTransaction(
        id=uuid.uuid4(), user_id=f.user.id, workspace_id=f.workspace.id,
        account_id=f.tracked.id, description="Weekly projection", amount=Decimal("7"),
        currency="BRL", type="debit", frequency="weekly",
        start_date=date(2027, 4, 1), next_occurrence=date(2028, 4, 1),
    )
    session.add(recurring)
    await session.commit()
    before = await _ledger_snapshot(session)
    cutoff_calendar = await calendar_service.get_transaction_calendar(
        session, f.workspace.id, f.user.id, month=date(2028, 4, 1)
    )
    actual_ids = {item.id for day in cutoff_calendar.days for item in day.items if item.kind == "actual"}
    assert actual_ids == {t.id for t in f.visible}
    projected_dates = {
        item.date for day in cutoff_calendar.days for item in day.items
        if item.kind == "projected"
    }
    assert projected_dates == {
        date(2028, 4, 15), date(2028, 4, 22), date(2028, 4, 29), date(2028, 5, 6)
    }
    hidden_day = next(d for d in cutoff_calendar.days if d.date == date(2028, 4, 8))
    assert hidden_day.actual_count == hidden_day.projected_count == 0
    assert hidden_day.actual_expense == hidden_day.projected_expense == 0
    assert hidden_day.items == []
    assert await _ledger_snapshot(session) == before

    f.tracked.transaction_tracking_start_date = None
    f.future.transaction_tracking_start_date = None
    await session.commit()
    legacy_calendar = await calendar_service.get_transaction_calendar(
        session, f.workspace.id, f.user.id, month=date(2028, 4, 1)
    )
    assert [(d.date, d.ending_balance) for d in cutoff_calendar.days] == [
        (d.date, d.ending_balance) for d in legacy_calendar.days
    ]
    legacy_hidden_day = next(d for d in legacy_calendar.days if d.date == date(2028, 4, 8))
    assert legacy_hidden_day.actual_count == legacy_hidden_day.projected_count == 1
    assert await _ledger_snapshot(session) == before


@pytest.mark.asyncio
async def test_calendar_explicit_account_filter_and_inclusive_occurrence_cutoff(
    session, surface_rows
):
    f = surface_rows
    f.tracked.transaction_tracking_start_date = date(2028, 4, 15)
    recurring = RecurringTransaction(
        id=uuid.uuid4(), user_id=f.user.id, workspace_id=f.workspace.id,
        account_id=f.tracked.id, description="Boundary projection", amount=Decimal("7"),
        currency="BRL", type="debit", frequency="weekly",
        start_date=date(2027, 4, 1), next_occurrence=date(2028, 4, 8),
    )
    session.add(recurring)
    await session.commit()
    items, deltas = await calendar_service._project_recurring_items(
        session, f.workspace.id, "BRL", date(2028, 4, 1), date(2028, 4, 23), [f.tracked.id]
    )
    assert [item.date for item, _ in items] == [date(2028, 4, 15), date(2028, 4, 22)]
    assert deltas == {date(2028, 4, d): -7.0 for d in (8, 15, 22)}
    actual = await calendar_service._load_actual_transactions(
        session, f.workspace.id, date(2028, 4, 1), date(2028, 5, 1), [f.future.id]
    )
    assert actual == []


@pytest.mark.asyncio
async def test_owner_and_invited_group_cards_and_search_use_source_account_policy(
    session, surface_rows
):
    f = surface_rows
    viewer = User(id=uuid.uuid4(), email="viewer@example.invalid", hashed_password="unused")
    viewer_workspace = Workspace(
        id=uuid.uuid4(), name="Viewer", kind="personal", created_by_user_id=viewer.id
    )
    group = Group(
        id=uuid.uuid4(), user_id=f.user.id, workspace_id=f.workspace.id,
        name="Shared", default_currency="BRL",
    )
    session.add_all([viewer, viewer_workspace, group])
    await session.flush()
    member = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=f.workspace.id,
        linked_user_id=viewer.id, name="Invited", is_self=False,
    )
    owner_member = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=f.workspace.id,
        linked_user_id=f.user.id, name="Owner", is_self=True,
    )
    session.add_all([member, owner_member])
    await session.flush()
    session.add(GroupSettlement(
        id=uuid.uuid4(), group_id=group.id, workspace_id=f.workspace.id,
        from_member_id=member.id, to_member_id=owner_member.id,
        amount=Decimal("7"), currency="BRL", date=date(2028, 4, 8),
    ))
    for tx in f.all:
        session.add(TransactionSplit(
            id=uuid.uuid4(), transaction_id=tx.id, workspace_id=f.workspace.id,
            group_member_id=member.id, share_amount=tx.amount / 2,
        ))
    await session.commit()
    before = await _ledger_snapshot(session)
    for user_id, workspace_id in [(f.user.id, f.workspace.id), (viewer.id, viewer_workspace.id)]:
        cards = await group_service.list_transactions(session, group.id, workspace_id, user_id, limit=2)
        assert cards is not None
        assert [tx.id for tx in cards] == [f.visible[1].id, f.visible[0].id]
        hits = await search_service.search_all(session, workspace_id, user_id, "signal", 20)
        assert {h["id"] for h in hits if h["type"] == "transaction"} == {str(t.id) for t in f.visible}
        debt = await balance_service.compute_balances(session, group.id, workspace_id, user_id)
        assert debt is not None
        if user_id == f.user.id:
            assert debt["lines"] == [{
                "member_id": member.id, "currency": "BRL",
                "amount": sum(tx.amount / 2 for tx in f.all) - Decimal("7"),
                "amount_in_default_currency": sum(tx.amount / 2 for tx in f.all) - Decimal("7"),
            }]
        # Preserve the existing viewer-relative settlement semantics too.
        f.tracked.transaction_tracking_start_date = None
        f.future.transaction_tracking_start_date = None
        await session.flush()
        assert await balance_service.compute_balances(session, group.id, workspace_id, user_id) == debt
        f.tracked.transaction_tracking_start_date = date(2028, 4, 10)
        f.future.transaction_tracking_start_date = date(2028, 5, 1)
        await session.flush()
    stranger = uuid.uuid4()
    assert await group_service.list_transactions(session, group.id, uuid.uuid4(), stranger) is None
    assert await search_service.search_all(session, uuid.uuid4(), stranger, "signal", 20) == []
    assert await _ledger_snapshot(session) == before


@pytest.mark.asyncio
async def test_newly_imported_backdated_row_stays_persisted_but_hidden(session, surface_rows):
    f = surface_rows
    imported = Transaction(
        id=uuid.uuid4(), user_id=f.user.id, workspace_id=f.workspace.id,
        account_id=f.tracked.id, description="signal backdated", amount=Decimal("99"),
        currency="BRL", date=date(2028, 4, 2), effective_date=date(2028, 4, 30),
        type="debit", status="posted", source="sync", payee_id=f.payee.id,
    )
    session.add(imported)
    await session.commit()
    before = await _ledger_snapshot(session)
    hits = await search_service.search_all(session, f.workspace.id, f.user.id, "signal", 20)
    assert {h["id"] for h in hits if h["type"] == "transaction"} == {str(t.id) for t in f.visible}
    payees = await payee_service.get_payees(session, f.workspace.id)
    assert payees[0].transaction_count == 3
    assert (await session.execute(select(Transaction.id).where(Transaction.id == imported.id))).scalar_one() == imported.id
    assert await _ledger_snapshot(session) == before
