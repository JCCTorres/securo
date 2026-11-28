"""Nullable account transaction-tracking read policy (no activation).

Revision ID: 067
Revises: 066
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "067"
down_revision: Union[str, None] = "066"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("transaction_tracking_start_date", sa.Date(),
                                      nullable=True))


def downgrade() -> None:
    op.drop_column("accounts", "transaction_tracking_start_date")
