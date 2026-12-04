"""Add jobs.not_before and jobs.defer_deadline for delayed recovery jobs (#478).

`not_before` is the earliest claim time of a queued job; `defer_deadline`
caps how long an operator recovery may be put back in the queue while the
transcription chain cannot serve.
"""

import sqlalchemy as sa
from alembic import op

revision = "o9p0q1r2s012"
down_revision = "n8o9p0q1r011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("not_before", sa.DateTime(timezone=True), nullable=True))
    op.add_column("jobs", sa.Column("defer_deadline", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "defer_deadline")
    op.drop_column("jobs", "not_before")
