"""Πιστοποιήσεις (εξετάσεις και test), τράπεζα ασκήσεων, ύλη ανά τμήμα."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.models import utcnow
from app.db import Base
from app.modules.directory.models import ClassGroup, Student, StudentGoal, Subject
from app.modules.materials.models import Material
from app.modules.schedule.models import Lesson

DIFFICULTY = {1: "Εύκολη", 2: "Μέτρια", 3: "Δύσκολη"}


class GoalExam(Base):
    """Στοιχεία εξέτασης για έναν στόχο (π.χ. PCAP): ημερομηνία και βάση επιτυχίας."""

    __tablename__ = "goal_exam"
    __table_args__ = (CheckConstraint("pass_pct BETWEEN 1 AND 100", name="ck_goal_exam_pass"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    goal_id: Mapped[int] = mapped_column(ForeignKey("student_goal.id"), unique=True,
                                         nullable=False)
    exam_date: Mapped[date | None] = mapped_column(Date)
    pass_pct: Mapped[int] = mapped_column(Integer, default=70, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)

    goal: Mapped[StudentGoal] = relationship()


class PracticeScore(Base):
    """Βαθμός σε test προετοιμασίας (Udemy, δικά μου διαγωνίσματα κ.λπ.)."""

    __tablename__ = "practice_score"
    __table_args__ = (CheckConstraint("score_pct BETWEEN 0 AND 100", name="ck_practice_pct"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    goal_id: Mapped[int] = mapped_column(ForeignKey("student_goal.id"), nullable=False,
                                         index=True)
    taken_on: Mapped[date] = mapped_column(Date, nullable=False)
    source: Mapped[str] = mapped_column(String(160), nullable=False)
    score_pct: Mapped[int] = mapped_column(Integer, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    goal: Mapped[StudentGoal] = relationship()


class Exercise(Base):
    """Μία άσκηση της τράπεζας, με εκφώνηση, λύση, θέμα και δυσκολία."""

    __tablename__ = "exercise"
    __table_args__ = (CheckConstraint("difficulty BETWEEN 1 AND 3", name="ck_exercise_diff"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    solution: Mapped[str | None] = mapped_column(Text)
    subject_id: Mapped[int | None] = mapped_column(ForeignKey("subject.id"))
    topic: Mapped[str | None] = mapped_column(String(120), index=True)
    difficulty: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    tags: Mapped[str | None] = mapped_column(String(255))
    source_material_id: Mapped[int | None] = mapped_column(ForeignKey("material.id"))
    created_by: Mapped[str] = mapped_column(String(16), default="user", nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    subject: Mapped[Subject | None] = relationship()
    source_material: Mapped[Material | None] = relationship()
    uses: Mapped[list[ExerciseUse]] = relationship(back_populates="exercise",
                                                   order_by="ExerciseUse.given_on")

    @property
    def difficulty_label(self) -> str:
        return DIFFICULTY.get(self.difficulty, str(self.difficulty))


class ExerciseUse(Base):
    """Σε ποιον δόθηκε η άσκηση και πότε (μόνη της ή μέσα σε διαγώνισμα)."""

    __tablename__ = "exercise_use"
    __table_args__ = (
        CheckConstraint("(student_id IS NULL) != (class_group_id IS NULL)",
                        name="ck_exercise_use_target"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    exercise_id: Mapped[int] = mapped_column(ForeignKey("exercise.id"), nullable=False,
                                             index=True)
    student_id: Mapped[int | None] = mapped_column(ForeignKey("student.id"), index=True)
    class_group_id: Mapped[int | None] = mapped_column(ForeignKey("class_group.id"), index=True)
    material_id: Mapped[int | None] = mapped_column(ForeignKey("material.id"))
    given_on: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)

    exercise: Mapped[Exercise] = relationship(back_populates="uses")
    student: Mapped[Student | None] = relationship()
    class_group: Mapped[ClassGroup | None] = relationship()
    material: Mapped[Material | None] = relationship()


class SyllabusItem(Base):
    """Μία ενότητα της ύλης ενός τμήματος, με την εβδομάδα που προβλέπεται και πότε έγινε."""

    __tablename__ = "syllabus_item"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    class_group_id: Mapped[int] = mapped_column(ForeignKey("class_group.id"), nullable=False,
                                                index=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    week: Mapped[int | None] = mapped_column(Integer)
    planned_on: Mapped[date | None] = mapped_column(Date)
    topic: Mapped[str] = mapped_column(String(255), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    done_lesson_id: Mapped[int | None] = mapped_column(
        ForeignKey("lesson.id", ondelete="SET NULL"))
    done_on: Mapped[date | None] = mapped_column(Date)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    class_group: Mapped[ClassGroup] = relationship()
    done_lesson: Mapped[Lesson | None] = relationship()

    @property
    def done(self) -> bool:
        return self.done_on is not None
