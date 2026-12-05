"""Email: προσωπικές επαφές και τα email που ετοιμάζει ή στέλνει η εφαρμογή."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.models import utcnow
from app.db import Base


class MailContact(Base):
    """Επαφή που δεν είναι μαθητής ή κηδεμόνας (π.χ. σύζυγος, λογιστής)."""

    __tablename__ = "mail_contact"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(200), nullable=False)
    relation: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutgoingEmail(Base):
    """Ένα email: πρόχειρο προς έγκριση, σταλμένο, αποτυχημένο ή απορριφθέν."""

    __tablename__ = "outgoing_email"
    __table_args__ = (
        CheckConstraint("status IN ('draft','sent','failed','dropped')", name="ck_mail_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str | None] = mapped_column(String(160), unique=True)  # για να μη γίνεται διπλό
    rule: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="draft", nullable=False, index=True)
    to_addr: Mapped[str] = mapped_column(String(200), nullable=False)
    to_name: Mapped[str | None] = mapped_column(String(160))
    subject: Mapped[str] = mapped_column(String(250), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    lesson_id: Mapped[int | None] = mapped_column(ForeignKey("lesson.id", ondelete="SET NULL"))
    student_id: Mapped[int | None] = mapped_column(ForeignKey("student.id", ondelete="SET NULL"))
    contact_id: Mapped[int | None] = mapped_column(
        ForeignKey("mail_contact.id", ondelete="SET NULL"))
    created_by: Mapped[str] = mapped_column(String(16), default="app", nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)


class OutgoingAttachment(Base):
    """Συνημμένο: είτε αρχείο του Υλικού είτε αρχείο που ανέβηκε μόνο για αυτό το email."""

    __tablename__ = "outgoing_attachment"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email_id: Mapped[int] = mapped_column(ForeignKey("outgoing_email.id", ondelete="CASCADE"),
                                          nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    material_id: Mapped[int | None] = mapped_column(ForeignKey("material.id", ondelete="SET NULL"))
    stored_path: Mapped[str | None] = mapped_column(String(300))  # σχετικό με το files_dir
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    mime: Mapped[str | None] = mapped_column(String(100))
