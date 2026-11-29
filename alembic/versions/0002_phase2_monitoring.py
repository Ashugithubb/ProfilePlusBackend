"""Phase 2 schema additions: field_statuses on monitored_profiles and blocked_handles.

Revision ID: 0002_phase2_monitoring
Revises: 0001_initial_schema
Create Date: 2026-11-29 03:45:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0002_phase2_monitoring"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "monitored_profiles",
        sa.Column("field_statuses", postgresql.JSON(), nullable=True),
    )

    op.create_table(
        "blocked_handles",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("platform", sa.String(30), nullable=False, server_default="instagram"),
        sa.Column("username", sa.String(255), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("requested_by_email", sa.String(320), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("platform", "username", name="uq_blocked_platform_username"),
    )
    op.create_index("ix_blocked_handles_username", "blocked_handles", ["username"])


def downgrade() -> None:
    op.drop_index("ix_blocked_handles_username", table_name="blocked_handles")
    op.drop_table("blocked_handles")
    op.drop_column("monitored_profiles", "field_statuses")
