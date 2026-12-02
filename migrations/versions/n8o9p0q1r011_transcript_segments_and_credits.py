"""Store timed transcript segments, ElevenLabs credits per transcript and the
ElevenLabs credit ledger."""

import sqlalchemy as sa
from alembic import op

revision = "n8o9p0q1r011"
down_revision = "m7n8o9p0q010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("transcripts", sa.Column("transcript_segments", sa.JSON(), nullable=True))
    op.add_column("transcripts", sa.Column("transcribe_credits", sa.Integer(), nullable=True))
    op.create_table(
        "elevenlabs_credit_ledger",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("estimate", sa.Integer(), nullable=False),
        sa.Column("credits", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_elevenlabs_credit_ledger_job_id", "elevenlabs_credit_ledger", ["job_id"])
    op.create_index("ix_elevenlabs_credit_ledger_created_at", "elevenlabs_credit_ledger", ["created_at"])


def downgrade() -> None:
    op.drop_table("elevenlabs_credit_ledger")
    op.drop_column("transcripts", "transcribe_credits")
    op.drop_column("transcripts", "transcript_segments")
