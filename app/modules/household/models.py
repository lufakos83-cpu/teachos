"""Προσωπικά οικονομικά: κατηγορίες, σταθερά έξοδα και έσοδα, κινήσεις.

Χωριστά από τα οικονομικά των μαθημάτων. Το Claude δεν τα βλέπει (connector).
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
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

FREQUENCIES = {1: "Κάθε μήνα", 2: "Κάθε 2 μήνες", 3: "Κάθε 3 μήνες", 6: "Κάθε 6 μήνες",
               12: "Κάθε χρόνο"}


class BudgetCategory(Base):
    __tablename__ = "budget_category"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(8), default="expense", nullable=False)
    color: Mapped[str] = mapped_column(String(16), default="#5b5bd6", nullable=False)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RecurringItem(Base):
    """Σταθερό έξοδο (ενοίκιο, ρεύμα, δάνειο) ή σταθερό έσοδο (Μισθός)."""

    __tablename__ = "recurring_item"
    __table_args__ = (
        CheckConstraint("kind IN ('expense', 'income')", name="ck_recurring_kind"),
        CheckConstraint("amount_cents >= 0", name="ck_recurring_amount"),
        CheckConstraint("due_day BETWEEN 1 AND 31", name="ck_recurring_day"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("budget_category.id"))
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    variable: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # π.χ. ρεύμα
    every_months: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    due_day: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    start_month: Mapped[str] = mapped_column(String(7), nullable=False)  # ΕΕΕΕ-ΜΜ
    end_month: Mapped[str | None] = mapped_column(String(7))
    reliable: Mapped[int] = mapped_column(Integer, default=1, nullable=False)  # έσοδο που αργεί
    notes: Mapped[str | None] = mapped_column(Text)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)

    category: Mapped[BudgetCategory | None] = relationship()


class Transaction(Base):
    """Μια πραγματική κίνηση: έξοδο που πληρώθηκε ή έσοδο που μπήκε."""

    __tablename__ = "budget_transaction"
    __table_args__ = (
        CheckConstraint("kind IN ('expense', 'income')", name="ck_tx_kind"),
        CheckConstraint("amount_cents > 0", name="ck_tx_amount"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    on_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("budget_category.id"))
    recurring_id: Mapped[int | None] = mapped_column(ForeignKey("recurring_item.id"), index=True)
    period: Mapped[str | None] = mapped_column(String(7))  # ποιον μήνα του σταθερού καλύπτει
    description: Mapped[str | None] = mapped_column(String(255))
    import_ref: Mapped[str | None] = mapped_column(String(64), unique=True)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)

    category: Mapped[BudgetCategory | None] = relationship()
    recurring: Mapped[RecurringItem | None] = relationship()


class RecurringOverride(Base):
    """Διαφορετικό αναμενόμενο ποσό για έναν μήνα (π.χ. ΔΕΗ 132 € αντί 170 €, ή 0 = δεν ισχύει)."""

    __tablename__ = "recurring_override"
    __table_args__ = (
        UniqueConstraint("recurring_id", "period", name="uq_override_period"),
        CheckConstraint("amount_cents >= 0", name="ck_override_amount"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    recurring_id: Mapped[int] = mapped_column(ForeignKey("recurring_item.id", ondelete="CASCADE"),
                                              nullable=False, index=True)
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[str | None] = mapped_column(String(255))
