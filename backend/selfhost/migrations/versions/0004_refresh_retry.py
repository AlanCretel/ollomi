"""Accept the last replaced refresh token for a short while."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    # 0001 creates the tables from the current models, so a new database
    # already has these columns.
    inspector = sa.inspect(op.get_bind())
    if "previous_refresh_hash" in {column["name"] for column in inspector.get_columns("sessions")}:
        return
    op.add_column("sessions", sa.Column("previous_refresh_hash", sa.String(64), nullable=True))
    op.add_column("sessions", sa.Column("previous_refresh_until", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_sessions_previous_refresh_hash", "sessions", ["previous_refresh_hash"])


def downgrade():
    op.drop_index("ix_sessions_previous_refresh_hash", "sessions")
    op.drop_column("sessions", "previous_refresh_until")
    op.drop_column("sessions", "previous_refresh_hash")
