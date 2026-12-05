"""Υλικό μαθημάτων: αρχεία και σε ποιον δόθηκαν."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.models import utcnow
from app.db import Base
from app.modules.directory.models import ClassGroup, Student, Subject
from app.modules.schedule.models import Lesson

MATERIAL_KINDS = {
    "notes": "Σημειώσεις", "exercises": "Ασκήσεις", "solutions": "Λύσεις",
    "test": "Διαγώνισμα", "student_work": "Εργασία μαθητή", "other": "Άλλο",
}


class Material(Base):
    __tablename__ = "material"
    __table_args__ = (CheckConstraint("size_bytes >= 0", name="ck_material_size"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), default="other", nullable=False)
    subject_id: Mapped[int | None] = mapped_column(ForeignKey("subject.id"))
    tags: Mapped[str | None] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)  # αρχικό όνομα
    stored_name: Mapped[str] = mapped_column(String(80), nullable=False)  # <sha256>.<ext>
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    mime: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    drive_uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    subject: Mapped[Subject | None] = relationship()
    links: Mapped[list[MaterialLink]] = relationship(back_populates="material",
                                                     cascade="all, delete-orphan")

    @property
    def kind_label(self) -> str:
        return MATERIAL_KINDS.get(self.kind, self.kind)

    @property
    def extension(self) -> str:
        return self.file_name.rsplit(".", 1)[-1].lower() if "." in self.file_name else ""


class MaterialLink(Base):
    """Το υλικό δόθηκε σε μαθητή ή τμήμα, προαιρετικά σε συγκεκριμένο μάθημα."""

    __tablename__ = "material_link"
    __table_args__ = (
        CheckConstraint("(student_id IS NULL) != (class_group_id IS NULL)",
                        name="ck_material_link_target"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    material_id: Mapped[int] = mapped_column(ForeignKey("material.id"), nullable=False,
                                             index=True)
    student_id: Mapped[int | None] = mapped_column(ForeignKey("student.id"), index=True)
    class_group_id: Mapped[int | None] = mapped_column(ForeignKey("class_group.id"), index=True)
    lesson_id: Mapped[int | None] = mapped_column(ForeignKey("lesson.id", ondelete="SET NULL"))
    given_on: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)

    material: Mapped[Material] = relationship(back_populates="links")
    student: Mapped[Student | None] = relationship()
    class_group: Mapped[ClassGroup | None] = relationship()
    lesson: Mapped[Lesson | None] = relationship()

    @property
    def target_name(self) -> str:
        if self.student is not None:
            return self.student.full_name
        return f"{self.class_group.organization.name} · {self.class_group.name}"
