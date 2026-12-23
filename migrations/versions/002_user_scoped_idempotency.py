"""Scope idempotency keys per user/customer.

Revision ID: 002
Revises: 001
Create Date: 2026-12-23 00:00:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "002"
down_revision: Union[str, None] = "001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint("idempotency_keys_pkey", "idempotency_keys", type_="primary")
    op.create_primary_key("idempotency_keys_pkey", "idempotency_keys", ["user_id", "key"])

    op.drop_constraint("uq_orders_idempotency_key", "orders", type_="unique")
    op.create_unique_constraint(
        "uq_orders_customer_idempotency_key",
        "orders",
        ["customer_id", "idempotency_key"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_orders_customer_idempotency_key", "orders", type_="unique")
    op.create_unique_constraint("uq_orders_idempotency_key", "orders", ["idempotency_key"])

    op.drop_constraint("idempotency_keys_pkey", "idempotency_keys", type_="primary")
    op.create_primary_key("idempotency_keys_pkey", "idempotency_keys", ["key"])
