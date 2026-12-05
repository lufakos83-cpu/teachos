"""Υπενθυμίσεις: κάτι να γίνει σε συγκεκριμένη ώρα, με ειδοποίηση στο κινητό."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.models import utcnow
from app.db import Base

REPEATS = {"none": "Μία φορά", "daily": "Κάθε μέρα", "weekdays": "Καθημερινές (Δευ-Παρ)",
           "weekly": "Κάθε εβδομάδα", "monthly": "Κάθε μήνα", "yearly": "Κάθε χρόνο"}


class Reminder(Base):
    __tablename__ = "reminder"
    __table_args__ = (CheckConstraint(
        "repeat IN ('none','daily','weekdays','weekly','monthly','yearly')", name="ck_rem_repeat"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    text: Mapped[str] = mapped_column(String(300), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    area: Mapped[str | None] = mapped_column(String(60))  # π.χ. Έρευνα, Μισθός, Σπίτι
    due_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)  # UTC naive
    repeat: Mapped[str] = mapped_column(String(12), default="none", nullable=False)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(16), default="me", nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)
