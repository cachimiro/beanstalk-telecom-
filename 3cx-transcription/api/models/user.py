import uuid
from datetime import datetime
from typing import Optional
from sqlalchemy import Boolean, String, DateTime, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from api.db.base import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    full_name: Mapped[str] = mapped_column(String, nullable=False)
    email: Mapped[str] = mapped_column(String, nullable=False)
    extension: Mapped[str] = mapped_column(String, nullable=False)
    company: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    password_hash: Mapped[Optional[str]] = mapped_column(String, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, server_default=text("NOW()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, server_default=text("NOW()"), onupdate=datetime.utcnow
    )

    jobs: Mapped[list["RecordingJob"]] = relationship("RecordingJob", back_populates="matched_user")
    speech_profile: Mapped["UserSpeechProfile | None"] = relationship(  # type: ignore[name-defined]
        "UserSpeechProfile", back_populates="user", uselist=False, cascade="all, delete-orphan"
    )
