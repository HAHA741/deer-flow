"""Store plugin schedule drafts, frozen inputs and business results."""

import sqlalchemy as sa
from alembic import op

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0059_extension_schedules"
down_revision = "0058_mcp_browser_oauth"
branch_labels = None
depends_on = None


def upgrade():
    safe_add_column("scheduled_tasks", sa.Column("extension_task", sa.JSON(), nullable=True))
    safe_add_column(
        "scheduled_task_runs",
        sa.Column("extension_execution", sa.JSON(), nullable=True),
    )
    safe_add_column("scheduled_task_runs", sa.Column("business_result", sa.JSON(), nullable=True))
    if not sa.inspect(op.get_bind()).has_table("scheduled_task_drafts"):
        op.create_table(
            "scheduled_task_drafts",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("owner_id", sa.String(64), nullable=False),
            sa.Column("definition", sa.JSON(), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("confirmed_task_id", sa.String(64), nullable=True),
        )
    if "ix_scheduled_task_drafts_owner_id" not in {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("scheduled_task_drafts")}:
        op.create_index("ix_scheduled_task_drafts_owner_id", "scheduled_task_drafts", ["owner_id"])


def downgrade():
    if sa.inspect(op.get_bind()).has_table("scheduled_task_drafts"):
        op.drop_table("scheduled_task_drafts")
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("scheduled_tasks") and "extension_task" in {column["name"] for column in inspector.get_columns("scheduled_tasks")}:
        op.execute("UPDATE scheduled_tasks SET status = 'paused', next_run_at = NULL WHERE extension_task IS NOT NULL AND CAST(extension_task AS TEXT) <> 'null'")
    safe_drop_column("scheduled_task_runs", "business_result")
    safe_drop_column("scheduled_task_runs", "extension_execution")
    safe_drop_column("scheduled_tasks", "extension_task")
