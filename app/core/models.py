"""Βασικοί πίνακες συστήματος (Βήμα 0).

Οι πίνακες του domain (μαθητές, συμφωνίες, μαθήματα, οικονομικά) έρχονται
στα επόμενα βήματα, ο καθένας με δικό του migration.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class User(Base):
    """Ένας μόνο λογαριασμός διαχειριστή."""

    __tablename__ = "user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=True)


class AuditLog(Base):
    """Ιστορικό ενεργειών: ποιος (χρήστης, σύστημα, agent) άλλαξε τι, πότε και γιατί."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=True)
    actor: Mapped[str] = mapped_column(String(16), nullable=False)  # user | system | agent
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity: Mapped[str | None] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    before_json: Mapped[str | None] = mapped_column(Text)
    after_json: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)


class Setting(Base):
    __tablename__ = "setting"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class BackupLog(Base):
    """Κάθε προσπάθεια backup, επιτυχής ή όχι."""

    __tablename__ = "backup_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # nightly | manual | pre-migrate
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # ok | suspect | failed
    file_name: Mapped[str | None] = mapped_column(String(255))
    sha256: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    message: Mapped[str | None] = mapped_column(Text)
