"""Δραστηριότητες, οργανισμοί, τμήματα, μαθητές, κηδεμόνες, στόχοι."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.models import utcnow
from app.db import Base

ACTIVITY_KINDS = ("individual", "institutional")
GOAL_STATUSES = ("planned", "preparing", "passed", "failed")
GOAL_STATUS_LABELS = {
    "planned": "Προγραμματισμένο",
    "preparing": "Σε προετοιμασία",
    "passed": "Πέτυχε",
    "failed": "Δεν πέτυχε",
}


class Activity(Base):
    """Επαγγελματική δραστηριότητα: π.χ. Online ιδιαίτερα, Κολέγιο."""

    __tablename__ = "activity"
    __table_args__ = (CheckConstraint("kind IN ('individual','institutional')", name="ck_activity_kind"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    color: Mapped[str] = mapped_column(String(16), default="#2f6f5e")
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Organization(Base):
    __tablename__ = "organization"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    activity_id: Mapped[int] = mapped_column(ForeignKey("activity.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    activity: Mapped[Activity] = relationship()
    class_groups: Mapped[list[ClassGroup]] = relationship(back_populates="organization",
                                                          order_by="ClassGroup.name")


class AcademicPeriod(Base):
    """Εξάμηνο ή εκπαιδευτική περίοδος ενός οργανισμού."""

    __tablename__ = "academic_period"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organization.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    starts_on: Mapped[date | None] = mapped_column(Date)
    ends_on: Mapped[date | None] = mapped_column(Date)


class Subject(Base):
    """Αντικείμενο διδασκαλίας: Python, SQL, ΑΕΠΠ..."""

    __tablename__ = "subject"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)


class ClassGroup(Base):
    """Τμήμα σε οργανισμό. Το calendar_title είναι ο τίτλος του στο Google Calendar."""

    __tablename__ = "class_group"
    __table_args__ = (CheckConstraint("units_per_meeting > 0", name="ck_class_group_units"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organization.id"), nullable=False)
    period_id: Mapped[int | None] = mapped_column(ForeignKey("academic_period.id"))
    subject_id: Mapped[int | None] = mapped_column(ForeignKey("subject.id"))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    calendar_title: Mapped[str | None] = mapped_column(String(120))
    units_per_meeting: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    organization: Mapped[Organization] = relationship(back_populates="class_groups")
    subject: Mapped[Subject | None] = relationship()


class Student(Base):
    __tablename__ = "student"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    first_name: Mapped[str] = mapped_column(String(80), nullable=False)
    last_name: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    is_minor: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    level: Mapped[str | None] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(40))
    calendar_title: Mapped[str | None] = mapped_column(String(120))
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    import_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batch.id"))

    guardians: Mapped[list[Guardian]] = relationship(back_populates="student",
                                                     cascade="all, delete-orphan")
    goals: Mapped[list[StudentGoal]] = relationship(back_populates="student",
                                                    cascade="all, delete-orphan",
                                                    order_by="StudentGoal.id")

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class Guardian(Base):
    """Γονέας ή κηδεμόνας ανήλικου μαθητή."""

    __tablename__ = "guardian"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("student.id"), nullable=False)
    full_name: Mapped[str] = mapped_column(String(160), nullable=False)
    relation: Mapped[str | None] = mapped_column(String(40))
    phone: Mapped[str | None] = mapped_column(String(40))
    email: Mapped[str | None] = mapped_column(String(200))
    is_payer: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    student: Mapped[Student] = relationship(back_populates="guardians")


class StudentGoal(Base):
    """Στόχος: πιστοποίηση (PCEP, PCAP, PCPP1, ECDL) ή εξέταση (Πανελλαδικές)."""

    __tablename__ = "student_goal"
    __table_args__ = (
        CheckConstraint("status IN ('planned','preparing','passed','failed')", name="ck_goal_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("student.id"), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="preparing", nullable=False)
    achieved_on: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)

    student: Mapped[Student] = relationship(back_populates="goals")

    @property
    def status_label(self) -> str:
        return GOAL_STATUS_LABELS.get(self.status, self.status)
