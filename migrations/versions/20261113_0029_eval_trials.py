"""Persist Eval job checkpoints, frozen trial artifacts and append-only grades."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261113_0029"
down_revision = "20260903_0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("eval_runs", sa.Column("job", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))
    op.add_column("eval_runs", sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.alter_column("eval_runs", "total_tokens", nullable=True)
    op.create_table(
        "eval_trial_artifacts",
        sa.Column("run_id", sa.Text(), sa.ForeignKey("eval_runs.run_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("trial_id", sa.Text(), primary_key=True),
        sa.Column("payload", JSONB(), nullable=False),
    )
    op.create_table(
        "eval_trial_grades",
        sa.Column("run_id", sa.Text(), primary_key=True),
        sa.Column("trial_id", sa.Text(), primary_key=True),
        sa.Column("grade_id", sa.Text(), primary_key=True),
        sa.Column("payload", JSONB(), nullable=False),
        sa.ForeignKeyConstraint(["run_id", "trial_id"], ["eval_trial_artifacts.run_id", "eval_trial_artifacts.trial_id"], ondelete="CASCADE"),
    )


def downgrade() -> None:
    op.drop_table("eval_trial_grades")
    op.drop_table("eval_trial_artifacts")
    op.execute("UPDATE eval_runs SET total_tokens = 0 WHERE total_tokens IS NULL")
    op.alter_column("eval_runs", "total_tokens", nullable=False)
    op.drop_column("eval_runs", "cancel_requested")
    op.drop_column("eval_runs", "job")
