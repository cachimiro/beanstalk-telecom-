"""accuracy improvements — company on users, language_code on jobs, user_speech_profiles table

Revision ID: 0004
Revises: 0003
Create Date: 2026-05-18
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    # Company name on users — used for word boost and speaker classification
    op.add_column("users", sa.Column("company", sa.String(255), nullable=False, server_default=""))

    # Detected language code (e.g. "en", "es") stored per job for reuse on future submissions
    op.add_column("recording_jobs", sa.Column("language_code", sa.String(10), nullable=True))

    # Per-agent speech profile — built automatically from past transcripts
    op.create_table(
        "user_speech_profiles",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("common_phrases", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("vocabulary", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("speaking_style", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("typical_languages", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("call_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
    )


def downgrade():
    op.drop_table("user_speech_profiles")
    op.drop_column("recording_jobs", "language_code")
    op.drop_column("users", "company")
