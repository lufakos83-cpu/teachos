"""Συμφωνίες, ιστορικό τιμών, κανόνες ακύρωσης."""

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

from app.db import Base
from app.modules.directory.models import Activity, ClassGroup, Student, Subject

PAY_MODELS = {
    "prepaid_cycle": "Προπληρωμή κύκλου ωρών",
    "per_session": "Πληρωμή με κάθε μάθημα",
    "monthly_arrears": "Μηνιαία, τον επόμενο μήνα",
}


class CancellationRule(Base):
    """Τι γίνεται όταν ακυρώνεται μάθημα. Η προεπιλογή: καμία χρέωση."""

    __tablename__ = "cancellation_rule"
    __table_args__ = (CheckConstraint("charge_pct BETWEEN 0 AND 100", name="ck_cancel_pct"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    charge_pct: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    notice_hours: Mapped[int | None] = mapped_column(Integer)
    makeup_if_teacher: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class Agreement(Base):
    """Συμφωνία είτε με μαθητή (ατομική) είτε για τμήμα οργανισμού (θεσμική)."""

    __tablename__ = "agreement"
    __table_args__ = (
        CheckConstraint(
            "(student_id IS NOT NULL) + (class_group_id IS NOT NULL) = 1",
            name="ck_agreement_one_target",
        ),
        CheckConstraint(
            "pay_model IN ('prepaid_cycle','per_session','monthly_arrears')", name="ck_pay_model"
        ),
        CheckConstraint("delivery_mode IN ('online','in_person')", name="ck_delivery_mode"),
        CheckConstraint("amount_basis IN ('net','gross')", name="ck_amount_basis"),
        CheckConstraint("unit_minutes > 0", name="ck_unit_minutes"),
        CheckConstraint("discount_pct BETWEEN 0 AND 100", name="ck_discount"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    activity_id: Mapped[int] = mapped_column(ForeignKey("activity.id"), nullable=False)
    student_id: Mapped[int | None] = mapped_column(ForeignKey("student.id"))
    class_group_id: Mapped[int | None] = mapped_column(ForeignKey("class_group.id"))
    subject_id: Mapped[int | None] = mapped_column(ForeignKey("subject.id"))
    delivery_mode: Mapped[str] = mapped_column(String(16), default="online", nullable=False)
    pay_model: Mapped[str] = mapped_column(String(20), nullable=False)
    amount_basis: Mapped[str] = mapped_column(String(8), default="net", nullable=False)
    unit_minutes: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    cycle_minutes: Mapped[int | None] = mapped_column(Integer)  # μόνο για prepaid_cycle
    discount_pct: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pay_day_from: Mapped[int | None] = mapped_column(Integer)  # μόνο για monthly_arrears
    pay_day_to: Mapped[int | None] = mapped_column(Integer)
    cancellation_rule_id: Mapped[int | None] = mapped_column(ForeignKey("cancellation_rule.id"))
    starts_on: Mapped[date | None] = mapped_column(Date)
    ends_on: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    import_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batch.id"))

    activity: Mapped[Activity] = relationship()
    student: Mapped[Student | None] = relationship()
    class_group: Mapped[ClassGroup | None] = relationship()
    subject: Mapped[Subject | None] = relationship()
    cancellation_rule: Mapped[CancellationRule | None] = relationship()
    rates: Mapped[list[Rate]] = relationship(back_populates="agreement",
                                             cascade="all, delete-orphan",
                                             order_by="Rate.valid_from")

    @property
    def pay_model_label(self) -> str:
        return PAY_MODELS.get(self.pay_model, self.pay_model)


class Rate(Base):
    """Τιμή με ημερομηνία ισχύος. Μια αλλαγή τιμής δεν επηρεάζει παλαιότερα μαθήματα."""

    __tablename__ = "rate"
    __table_args__ = (CheckConstraint("amount_cents >= 0", name="ck_rate_amount"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agreement_id: Mapped[int] = mapped_column(ForeignKey("agreement.id"), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    valid_from: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)

    agreement: Mapped[Agreement] = relationship(back_populates="rates")
