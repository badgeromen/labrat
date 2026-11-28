# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Add node_exporter targets for the standalone integration."""

from typing import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "0019_exporter_targets"
down_revision: str | None = "0018_api_tokens"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create ``exporter_targets``: one row per configured exporter URL.

    Each holds that target's sensor readings and identity evidence. Nothing
    existing changes.
    """
    if sa.inspect(op.get_bind()).has_table("exporter_targets"):
        return
    op.create_table(
        "exporter_targets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_id", sa.Integer(), sa.ForeignKey("discovery_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_key", sa.String(length=300), nullable=False),
        sa.Column("state_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.current_timestamp()),
        sa.UniqueConstraint("source_id", "target_key"),
        sa.CheckConstraint("json_valid(state_json)", name="valid_exporter_state"),
    )
    op.create_index("ix_exporter_targets_source_id", "exporter_targets", ["source_id"])


def downgrade() -> None:
    """Drop the targets; standalone node_exporter readings are lost."""
    if sa.inspect(op.get_bind()).has_table("exporter_targets"):
        op.drop_index("ix_exporter_targets_source_id", table_name="exporter_targets")
        op.drop_table("exporter_targets")
