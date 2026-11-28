"""Explicit-ID read policy must not restrict the underlying ledger writes."""
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.transaction_attachment import TransactionAttachment
from app.models.workspace import Workspace
from app.services import attachment_service, transaction_service

CUTOFF = date(2025, 4, 1)
BEFORE = date(2025, 3, 31)


async def seed(session, user, account, **overrides):
    values = dict(user_id=user.id, workspace_id=account.workspace_id,
                  account_id=account.id, description="Synthetic boundary",
                  amount=Decimal("10"), amount_primary=Decimal("10"),
                  currency=user.primary_currency, date=CUTOFF,
                  type="debit", source="manual", status="posted",
                  notes="Retain ledger metadata")
    values.update(overrides)
    tx = Transaction(**values)
    session.add(tx)
    await session.commit()
    return tx


async def sibling(session, user, workspace_id):
    account = Account(user_id=user.id, workspace_id=workspace_id,
                      name="Synthetic sibling", type="checking", currency=user.primary_currency)
    session.add(account)
    await session.commit()
    return account


async def snapshot(session):
    return (
        (await session.execute(select(*Transaction.__table__.c).order_by(Transaction.id))).all(),
        (await session.execute(select(*TransactionAttachment.__table__.c).order_by(TransactionAttachment.id))).all(),
    )


@pytest.mark.parametrize("route", ["transfer-candidates", "transfer-pair"])
async def test_hidden_and_foreign_anchors_are_404(
    session, test_user, test_account, client, auth_headers, route,
):
    hidden = await seed(session, test_user, test_account, date=BEFORE)
    test_account.transaction_tracking_start_date = CUTOFF
    foreign_ws = Workspace(name="Synthetic denied", kind="personal", created_by_user_id=test_user.id)
    session.add(foreign_ws)
    await session.commit()
    foreign_account = await sibling(session, test_user, foreign_ws.id)
    foreign = await seed(session, test_user, foreign_account)
    before = await snapshot(session)
    for txid in (hidden.id, foreign.id, uuid.uuid4()):
        response = await client.get(f"/api/transactions/{txid}/{route}", headers=auth_headers)
        assert response.status_code == 404
    assert await snapshot(session) == before
    stored = await transaction_service.get_transaction(session, hidden.id, test_account.workspace_id)
    assert stored is not None and stored.id == hidden.id


async def test_candidates_filter_before_limit_and_follow_candidate_account(
    session, test_user, test_account, client, auth_headers,
):
    other = await sibling(session, test_user, test_account.workspace_id)
    anchor = await seed(session, test_user, test_account)
    hidden = await seed(session, test_user, other, type="credit", date=CUTOFF)
    visible = await seed(session, test_user, other, type="credit", date=date(2025, 4, 2))
    other.transaction_tracking_start_date = date(2025, 4, 2)
    await session.commit()
    before = await snapshot(session)
    response = await client.get(f"/api/transactions/{anchor.id}/transfer-candidates?limit=1", headers=auth_headers)
    assert response.status_code == 200
    assert [tx["id"] for tx in response.json()] == [str(visible.id)]
    # Internal matching remains full-ledger, including its best-ranked hidden row.
    candidates = await transaction_service.get_transfer_candidates(session, test_account.workspace_id, anchor.id, limit=1)
    assert [tx.id for tx in candidates] == [hidden.id]
    assert await snapshot(session) == before


@pytest.mark.parametrize("counterpart_hidden", [False, True])
async def test_pair_read_is_nullable_without_unlinking_ledger(
    session, test_user, test_account, client, auth_headers, counterpart_hidden,
):
    other = await sibling(session, test_user, test_account.workspace_id)
    pair_id = uuid.uuid4()
    anchor = await seed(session, test_user, test_account, transfer_pair_id=pair_id)
    counterpart = await seed(session, test_user, other, type="credit", date=BEFORE,
                             transfer_pair_id=pair_id)
    if counterpart_hidden:
        other.transaction_tracking_start_date = CUTOFF
    await session.commit()
    before = await snapshot(session)
    response = await client.get(f"/api/transactions/{anchor.id}/transfer-pair", headers=auth_headers)
    assert response.status_code == 200
    if counterpart_hidden:
        assert response.json() is None
    else:
        assert response.json()["id"] == str(counterpart.id)
    internal = await transaction_service.get_transfer_pair(session, test_account.workspace_id, anchor.id)
    assert internal is not None
    assert internal.id == counterpart.id and internal.transfer_pair_id == pair_id
    assert await snapshot(session) == before
    # NULL restores read access, not data: links and metadata remain byte-for-byte.
    other.transaction_tracking_start_date = None
    await session.commit()
    restored = await client.get(f"/api/transactions/{anchor.id}/transfer-pair", headers=auth_headers)
    assert restored.json()["id"] == str(counterpart.id)
    assert await snapshot(session) == before


@pytest.mark.parametrize("read", ["list", "download"])
@pytest.mark.parametrize("parent_state", ["hidden", "visible", "foreign"])
async def test_attachment_reads_validate_actual_parent_before_storage(
    session, test_user, test_account, client, auth_headers, monkeypatch, read, parent_state,
):
    parent_account = test_account
    if parent_state == "foreign":
        foreign_ws = Workspace(name="Synthetic denied", kind="personal", created_by_user_id=test_user.id)
        session.add(foreign_ws)
        await session.commit()
        parent_account = await sibling(session, test_user, foreign_ws.id)
    parent = await seed(session, test_user, parent_account,
                        date=BEFORE if parent_state == "hidden" else CUTOFF)
    test_account.transaction_tracking_start_date = CUTOFF
    # Deliberately inconsistent attachment scope proves actual-parent workspace checking.
    attachment = TransactionAttachment(user_id=test_user.id, workspace_id=test_account.workspace_id,
        transaction_id=parent.id, filename="synthetic.pdf", storage_key="synthetic/key",
        content_type="application/pdf", size=9)
    session.add(attachment)
    await session.commit()
    storage = AsyncMock()
    storage.download.return_value = b"synthetic"
    monkeypatch.setattr(attachment_service, "get_storage_provider", lambda: storage)
    before = await snapshot(session)
    path = f"/api/transactions/{parent.id}/attachments"
    if read == "download":
        path += f"/{attachment.id}"
    response = await client.get(path, headers=auth_headers)
    assert response.status_code == (200 if parent_state == "visible" else 404)
    if parent_state == "visible":
        if read == "list":
            assert [row["id"] for row in response.json()] == [str(attachment.id)]
        else:
            assert response.content == b"synthetic"
            storage.download.assert_awaited_once_with("synthetic/key")
    else:
        storage.download.assert_not_awaited()
        # A visible path parent cannot launder a hidden attachment's actual parent.
        if read == "download":
            visible = await seed(session, test_user, test_account)
            response = await client.get(f"/api/transactions/{visible.id}/attachments/{attachment.id}", headers=auth_headers)
            assert response.status_code == 404
            storage.download.assert_not_awaited()
            await session.delete(visible)
            await session.commit()
    assert await snapshot(session) == before


async def test_hidden_ledger_link_update_and_attachment_write_flows_remain_available(
    session, test_user, test_account, client, auth_headers, monkeypatch,
):
    other = await sibling(session, test_user, test_account.workspace_id)
    hidden = await seed(session, test_user, test_account, date=BEFORE)
    counterpart = await seed(session, test_user, other, type="credit", date=BEFORE)
    test_account.transaction_tracking_start_date = CUTOFF
    await session.commit()
    linked = await client.post("/api/transactions/link-transfer", headers=auth_headers,
        json={"transaction_ids": [str(hidden.id), str(counterpart.id)]})
    assert linked.status_code == 200
    assert linked.json()["debit"]["id"] == str(hidden.id)
    assert linked.json()["transfer_pair_id"]
    updated = await client.patch(f"/api/transactions/{hidden.id}", headers=auth_headers,
                                 json={"notes": "Intentional ledger edit"})
    assert updated.status_code == 200 and updated.json()["notes"] == "Intentional ledger edit"
    storage = AsyncMock()
    storage.upload.side_effect = lambda key, data, ct: SimpleNamespace(storage_key=key, size=len(data), content_type=ct)
    monkeypatch.setattr(attachment_service, "get_storage_provider", lambda: storage)
    uploaded = await client.post(f"/api/transactions/{hidden.id}/attachments", headers=auth_headers,
                                 files={"file": ("synthetic.pdf", b"synthetic", "application/pdf")})
    assert uploaded.status_code == 201
    attachment_id = uploaded.json()["id"]
    renamed = await client.patch(f"/api/transactions/{hidden.id}/attachments/{attachment_id}",
                                 headers=auth_headers, json={"filename": "renamed.pdf"})
    assert renamed.status_code == 200 and renamed.json()["filename"] == "renamed.pdf"
    deleted = await client.delete(f"/api/transactions/{hidden.id}/attachments/{attachment_id}", headers=auth_headers)
    assert deleted.status_code == 204
    storage.upload.assert_awaited_once()
    storage.delete.assert_awaited_once()
    assert (await client.get(f"/api/transactions/{hidden.id}", headers=auth_headers)).status_code == 404
