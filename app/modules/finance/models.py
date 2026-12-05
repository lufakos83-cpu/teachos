"""Πληρωμές και αρχικά υπόλοιπα.

Τα υπόλοιπα δεν αποθηκεύονται: υπολογίζονται κάθε φορά από τα μαθήματα και τις
πληρωμές, ώστε να μην μπορούν να «ξεσυγχρονιστούν».
"""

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
from app.modules.agreements.models import Agreement
from app.modules.directory.models import Organization, Student

PAYMENT_KINDS = {"lesson": "Μαθήματα", "bonus": "Δώρο / επίδομα", "other": "Άλλο"}
PAYMENT_METHODS = {"bank": "Τράπεζα", "iris": "IRIS", "cash": "Μετρητά", "card": "Κάρτα",
                   "other": "Άλλο"}


class FinanceStart(Base):
    """Από πότε παρακολουθούμε τα οικονομικά μιας συμφωνίας ή ενός οργανισμού."""

    __tablename__ = "finance_start"
    __table_args__ = (
        CheckConstraint("(agreement_id IS NULL) != (organization_id IS NULL)",
                        name="ck_finance_start_target"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agreement_id: Mapped[int | None] = mapped_column(ForeignKey("agreement.id"), unique=True)
    organization_id: Mapped[int | None] = mapped_column(ForeignKey("organization.id"),
                                                        unique=True)
    from_date: Mapped[date] = mapped_column(Date, nullable=False)
    # προπληρωμή: λεπτά που είχαν μείνει πληρωμένα την from_date (μπορεί και αρνητικά)
    opening_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # ανά μάθημα: ποσό που χρωστούσε την from_date
    opening_cents: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)


class Payment(Base):
    __tablename__ = "payment"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_payment_amount"),
        CheckConstraint("(student_id IS NULL) != (organization_id IS NULL)",
                        name="ck_payment_payer"),
        CheckConstraint("kind IN ('lesson','bonus','other')", name="ck_payment_kind"),
        CheckConstraint("method IN ('bank','iris','cash','card','other')",
                        name="ck_payment_method"),
        CheckConstraint("minutes_purchased IS NULL OR minutes_purchased > 0",
                        name="ck_payment_minutes"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    paid_on: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    student_id: Mapped[int | None] = mapped_column(ForeignKey("student.id"), index=True)
    organization_id: Mapped[int | None] = mapped_column(ForeignKey("organization.id"),
                                                        index=True)
    agreement_id: Mapped[int | None] = mapped_column(ForeignKey("agreement.id"))
    kind: Mapped[str] = mapped_column(String(16), default="lesson", nullable=False)
    period: Mapped[str | None] = mapped_column(String(7))  # «2026-11» για μηνιαίες εκκαθαρίσεις
    settles_period: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    minutes_purchased: Mapped[int | None] = mapped_column(Integer)
    method: Mapped[str] = mapped_column(String(8), default="bank", nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    void_reason: Mapped[str | None] = mapped_column(Text)

    student: Mapped[Student | None] = relationship()
    organization: Mapped[Organization | None] = relationship()
    agreement: Mapped[Agreement | None] = relationship()

    @property
    def payer_name(self) -> str:
        if self.student is not None:
            return self.student.full_name
        return self.organization.name if self.organization else ""

    @property
    def kind_label(self) -> str:
        return PAYMENT_KINDS[self.kind]

    @property
    def method_label(self) -> str:
        return PAYMENT_METHODS[self.method]
