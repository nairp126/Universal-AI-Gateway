"""Add a monthly spending limit to tenants.

Revision ID: a1b2c3d4e5f6
Revises: d7dc54106316
"""

import sqlalchemy as sa
from alembic import op

revision = "a1b2c3d4e5f6"
down_revision = "d7dc54106316"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("monthly_cost_limit", sa.Numeric(12, 4), nullable=True))


def downgrade() -> None:
    op.drop_column("tenants", "monthly_cost_limit")
