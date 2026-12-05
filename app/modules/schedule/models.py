"""Μαθήματα και αντίγραφο των γεγονότων του Google Calendar.

Όλες οι ώρες αποθηκεύονται σε UTC χωρίς ζώνη (naive). Η μετατροπή σε ώρα Ελλάδας
γίνεται μόνο στην εμφάνιση.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.models import utcnow
from app.db import Base
from app.modules.agreements.models import Agreement
from app.modules.directory.models import ClassGroup, Student

LESSON_STATUSES = ("scheduled", "done", "cancelled")
LESSON_STATUS_LABELS = {"scheduled": "Προγραμματισμένο", "done": "Έγινε",
                        "cancelled": "Ακυρώθηκε"}
CANCELLED_BY_LABELS = {"teacher": "από εμένα", "student": "από τον μαθητή",
                       "organization": "από τον οργανισμό"}
EVENT_KINDS = ("lesson", "ignored", "unmatched", "all_day", "dismissed")


class CalendarEvent(Base):
    """Τελευταία εικόνα ενός γεγονότος του Google Calendar."""

    __tablename__ = "calendar_event"
    __table_args__ = (UniqueConstraint("calendar_id", "google_id", name="uq_calendar_event"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    calendar_id: Mapped[str] = mapped_column(String(255), nullable=False)
    google_id: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    start_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    end_at: Mapped[datetime | None] = mapped_column(DateTime)
    all_day: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="confirmed", nullable=False)
    kind: Mapped[str] = mapped_column(String(16), default="unmatched", nullable=False)
    google_updated: Mapped[str | None] = mapped_column(String(40))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)


class CalendarAlias(Base):
    """Επιπλέον τίτλος γεγονότος που αντιστοιχεί σε μαθητή ή τμήμα, ή αγνοείται."""

    __tablename__ = "calendar_alias"
    __table_args__ = (
        CheckConstraint(
            "(ignore = 1 AND student_id IS NULL AND class_group_id IS NULL) OR "
            "(ignore = 0 AND ((student_id IS NULL) != (class_group_id IS NULL)))",
            name="ck_alias_target"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    ignore: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    student_id: Mapped[int | None] = mapped_column(ForeignKey("student.id"))
    class_group_id: Mapped[int | None] = mapped_column(ForeignKey("class_group.id"))
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)


class Lesson(Base):
    __tablename__ = "lesson"
    __table_args__ = (
        CheckConstraint("status IN ('scheduled','done','cancelled')", name="ck_lesson_status"),
        CheckConstraint("cancelled_by IS NULL OR cancelled_by IN "
                        "('teacher','student','organization')", name="ck_lesson_cancelled_by"),
        CheckConstraint("end_at > start_at", name="ck_lesson_times"),
        CheckConstraint("(student_id IS NULL) != (class_group_id IS NULL)",
                        name="ck_lesson_target"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agreement_id: Mapped[int | None] = mapped_column(ForeignKey("agreement.id"), index=True)
    student_id: Mapped[int | None] = mapped_column(ForeignKey("student.id"), index=True)
    class_group_id: Mapped[int | None] = mapped_column(ForeignKey("class_group.id"), index=True)
    start_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    end_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="scheduled", nullable=False)
    cancelled_by: Mapped[str | None] = mapped_column(String(16))
    cancel_reason: Mapped[str | None] = mapped_column(Text)
    makeup_required: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    makeup_for_id: Mapped[int | None] = mapped_column(ForeignKey("lesson.id"))
    source: Mapped[str] = mapped_column(String(16), default="google", nullable=False)
    calendar_event_id: Mapped[int | None] = mapped_column(ForeignKey("calendar_event.id"),
                                                          unique=True)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    review_reason: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)

    agreement: Mapped[Agreement | None] = relationship()
    student: Mapped[Student | None] = relationship()
    class_group: Mapped[ClassGroup | None] = relationship()
    calendar_event: Mapped[CalendarEvent | None] = relationship()
    makeup_for: Mapped[Lesson | None] = relationship(remote_side="Lesson.id",
                                                     foreign_keys=[makeup_for_id])
    note: Mapped[LessonNote | None] = relationship(back_populates="lesson", uselist=False,
                                                   cascade="all, delete-orphan")

    @property
    def minutes(self) -> int:
        return round((self.end_at - self.start_at).total_seconds() / 60)

    @property
    def target_name(self) -> str:
        if self.student is not None:
            return self.student.full_name
        if self.class_group is not None:
            return f"{self.class_group.organization.name} · {self.class_group.name}"
        return ""

    @property
    def status_label(self) -> str:
        label = LESSON_STATUS_LABELS[self.status]
        if self.status == "cancelled" and self.cancelled_by:
            label += f" {CANCELLED_BY_LABELS[self.cancelled_by]}"
        return label


class LessonNote(Base):
    """Τι έγινε στο μάθημα και τι μένει για την επόμενη φορά."""

    __tablename__ = "lesson_note"

    lesson_id: Mapped[int] = mapped_column(ForeignKey("lesson.id", ondelete="CASCADE"),
                                           primary_key=True)
    topic: Mapped[str | None] = mapped_column(Text)  # τι κάναμε
    homework: Mapped[str | None] = mapped_column(Text)  # για την επόμενη φορά / εργασία
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                        onupdate=utcnow)

    lesson: Mapped[Lesson] = relationship(back_populates="note")
