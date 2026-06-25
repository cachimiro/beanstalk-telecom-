import uuid
from datetime import datetime
from sqlalchemy import ForeignKey, Integer, Text, DateTime, text
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from api.db.base import Base


class UserSpeechProfile(Base):
    """Per-agent speech profile built automatically from past transcripts.

    Updated after every completed call using a rolling window of the last 20 calls.
    Used to improve AssemblyAI word boost and OpenAI speaker classification.
    """
    __tablename__ = "user_speech_profiles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # Lists of strings stored as JSONB
    common_phrases: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    vocabulary: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    speaking_style: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    typical_languages: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="'[]'::jsonb")
    call_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.utcnow, server_default=text("NOW()"), onupdate=datetime.utcnow
    )

    user: Mapped["User"] = relationship("User", back_populates="speech_profile")  # type: ignore[name-defined]
