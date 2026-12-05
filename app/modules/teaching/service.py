"""Πιστοποιήσεις, τράπεζα ασκήσεων, ύλη ανά τμήμα."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.ai.tools import tool
from app.config import Settings
from app.core import audit
from app.core.text import fold
from app.modules.directory.models import ClassGroup, Student, StudentGoal, Subject
from app.modules.directory.service import ValidationError, get_or_create_subject
from app.modules.schedule import service as sch
from app.modules.schedule.models import Lesson
from app.modules.teaching.models import (
    DIFFICULTY,
    Exercise,
    ExerciseUse,
    GoalExam,
    PracticeScore,
    SyllabusItem,
)


def _today() -> date:
    return sch.local(sch.utc_now()).date()


# =================== Πιστοποιήσεις ===================

def get_goal(s: Session, goal_id: int) -> StudentGoal:
    g = s.get(StudentGoal, goal_id)
    if g is None:
        raise ValidationError("Ο στόχος δεν βρέθηκε")
    return g


def find_goal(s: Session, student_id: int, title: str) -> StudentGoal:
    """Βρίσκει στόχο μαθητή από το όνομα (π.χ. «pcap»), χωρίς τόνους και κεφαλαία."""
    goals = s.scalars(select(StudentGoal).where(StudentGoal.student_id == student_id)).all()
    key = fold(title)
    exact = [g for g in goals if fold(g.title) == key]
    partial = [g for g in goals if key in fold(g.title)]
    found = exact or partial
    if len(found) != 1:
        names = ", ".join(g.title for g in goals) or "κανένας"
        raise ValidationError(f"Δεν βρέθηκε ένας στόχος «{title}». Στόχοι μαθητή: {names}")
    return found[0]


def get_exam(s: Session, goal_id: int) -> GoalExam | None:
    return s.scalar(select(GoalExam).where(GoalExam.goal_id == goal_id))


def set_exam(s: Session, goal_id: int, *, exam_date: date | None, pass_pct: int = 70,
             notes: str | None = None, actor: str = "user") -> GoalExam:
    get_goal(s, goal_id)
    if not 1 <= pass_pct <= 100:
        raise ValidationError("Η βάση είναι από 1 έως 100")
    ex = get_exam(s, goal_id) or GoalExam(goal_id=goal_id)
    before = {"exam_date": str(ex.exam_date), "pass_pct": ex.pass_pct} if ex.id else None
    ex.exam_date, ex.pass_pct = exam_date, pass_pct
    ex.notes = (notes or "").strip() or None
    s.add(ex)
    s.flush()
    audit.record(s, actor=actor, action="goal.exam", entity="student_goal", entity_id=goal_id,
                 before=before, after={"exam_date": str(exam_date), "pass_pct": pass_pct})
    return ex


@tool(level=2)
def add_score(s: Session, goal_id: int, *, score_pct: int, source: str,
              taken_on: date | None = None, notes: str | None = None,
              actor: str = "user") -> PracticeScore:
    """Καταχωρεί βαθμό σε test προετοιμασίας για πιστοποίηση."""
    get_goal(s, goal_id)
    if not 0 <= score_pct <= 100:
        raise ValidationError("Ο βαθμός είναι ποσοστό από 0 έως 100")
    if not source.strip():
        raise ValidationError("Γράψε από πού είναι το test (π.χ. Udemy test 2)")
    ps = PracticeScore(goal_id=goal_id, score_pct=score_pct, source=source.strip()[:160],
                       taken_on=taken_on or _today(), notes=(notes or "").strip() or None)
    s.add(ps)
    s.flush()
    audit.record(s, actor=actor, action="goal.score", entity="student_goal", entity_id=goal_id,
                 after={"score_pct": score_pct, "source": ps.source})
    return ps


def void_score(s: Session, score_id: int) -> PracticeScore:
    ps = s.get(PracticeScore, score_id)
    if ps is None:
        raise ValidationError("Ο βαθμός δεν βρέθηκε")
    ps.voided_at = datetime.now(UTC)
    audit.record(s, actor="user", action="goal.score_void", entity="student_goal",
                 entity_id=ps.goal_id, before={"score_pct": ps.score_pct})
    return ps


def scores(s: Session, goal_id: int) -> list[PracticeScore]:
    return list(s.scalars(select(PracticeScore).where(
        PracticeScore.goal_id == goal_id, PracticeScore.voided_at.is_(None))
        .order_by(PracticeScore.taken_on, PracticeScore.id)))


READINESS = {
    "passed": "Πέτυχε",
    "ready": "Έτοιμος",
    "near": "Σχεδόν έτοιμος",
    "not_yet": "Όχι ακόμη",
    "no_data": "Χωρίς test",
}


@dataclass
class Readiness:
    goal: StudentGoal
    exam: GoalExam | None
    scores: list[PracticeScore] = field(default_factory=list)
    level: str = "no_data"
    recent_avg: float | None = None

    @property
    def label(self) -> str:
        return READINESS[self.level]

    @property
    def pass_pct(self) -> int:
        return self.exam.pass_pct if self.exam else 70

    @property
    def exam_date(self) -> date | None:
        return self.exam.exam_date if self.exam else None

    @property
    def days_left(self) -> int | None:
        return (self.exam_date - _today()).days if self.exam_date else None

    @property
    def last(self) -> PracticeScore | None:
        return self.scores[-1] if self.scores else None

    @property
    def trend(self) -> int | None:
        """Διαφορά τελευταίου από τον μέσο όρο των προηγούμενων (σε μονάδες)."""
        if len(self.scores) < 2:
            return None
        prev = [p.score_pct for p in self.scores[:-1]][-3:]
        return round(self.scores[-1].score_pct - sum(prev) / len(prev))


def readiness(s: Session, goal: StudentGoal) -> Readiness:
    """Έτοιμος: μέσος όρος των 3 τελευταίων ≥ βάση + 10 και κανένα κάτω από τη βάση.
    Σχεδόν: μέσος όρος ≥ βάση. Αλλιώς όχι ακόμη."""
    r = Readiness(goal=goal, exam=get_exam(s, goal.id), scores=scores(s, goal.id))
    if goal.status == "passed":
        r.level = "passed"
        return r
    if not r.scores:
        return r
    recent = [p.score_pct for p in r.scores[-3:]]
    r.recent_avg = sum(recent) / len(recent)
    if r.recent_avg >= r.pass_pct + 10 and min(recent) >= r.pass_pct and len(recent) >= 2:
        r.level = "ready"
    elif r.recent_avg >= r.pass_pct:
        r.level = "near"
    else:
        r.level = "not_yet"
    return r


@tool(level=1)
def cert_board(s: Session) -> list[Readiness]:
    """Όλοι οι ενεργοί στόχοι πιστοποίησης με ετοιμότητα, ταξινομημένοι κατά ημερομηνία."""
    q = select(StudentGoal).join(Student).where(
        Student.archived_at.is_(None), StudentGoal.status.in_(("planned", "preparing")))
    out = [readiness(s, g) for g in s.scalars(q)]
    out.sort(key=lambda r: (r.exam_date is None, r.exam_date or date.max,
                            r.goal.student.first_name))
    return out


# =================== Τράπεζα ασκήσεων ===================

def _norm_topic(topic: str | None) -> str | None:
    t = (topic or "").strip()
    return t[:120] if t else None


@tool(level=2)
def add_exercise(s: Session, *, title: str, body: str, solution: str | None = None,
                 subject: str | None = None, topic: str | None = None, difficulty: int = 2,
                 tags: str | None = None, source_material_id: int | None = None,
                 actor: str = "user") -> Exercise:
    """Προσθέτει άσκηση στην τράπεζα."""
    if not title.strip() or not body.strip():
        raise ValidationError("Χρειάζονται τίτλος και εκφώνηση")
    if difficulty not in DIFFICULTY:
        raise ValidationError("Δυσκολία 1 (εύκολη), 2 (μέτρια) ή 3 (δύσκολη)")
    subj = get_or_create_subject(s, subject)
    # το ίδιο κείμενο δεν μπαίνει δεύτερη φορά
    dup = s.scalar(select(Exercise).where(Exercise.archived_at.is_(None),
                                          func.fold(Exercise.body) == fold(body.strip())))
    if dup is not None:
        return dup
    ex = Exercise(title=title.strip()[:200], body=body.strip(),
                  solution=(solution or "").strip() or None,
                  subject_id=subj.id if subj else None, topic=_norm_topic(topic),
                  difficulty=difficulty, tags=(tags or "").strip() or None,
                  source_material_id=source_material_id,
                  created_by="agent" if actor == "agent" else "user")
    s.add(ex)
    s.flush()
    audit.record(s, actor=actor, action="exercise.add", entity="exercise", entity_id=ex.id,
                 after={"title": ex.title, "topic": ex.topic})
    return ex


def update_exercise(s: Session, exercise_id: int, **fields) -> Exercise:  # noqa: ANN003
    ex = get_exercise(s, exercise_id)
    if "subject" in fields:
        subj = get_or_create_subject(s, fields.pop("subject"))
        ex.subject_id = subj.id if subj else None
    if "topic" in fields:
        ex.topic = _norm_topic(fields.pop("topic"))
    for key in ("title", "body", "solution", "tags"):
        if key in fields:
            val = (fields.pop(key) or "").strip() or None
            if key in ("title", "body") and not val:
                raise ValidationError("Χρειάζονται τίτλος και εκφώνηση")
            setattr(ex, key, val)
    if "difficulty" in fields:
        d = int(fields.pop("difficulty"))
        if d not in DIFFICULTY:
            raise ValidationError("Δυσκολία 1, 2 ή 3")
        ex.difficulty = d
    audit.record(s, actor="user", action="exercise.update", entity="exercise", entity_id=ex.id)
    return ex


def get_exercise(s: Session, exercise_id: int) -> Exercise:
    ex = s.get(Exercise, exercise_id)
    if ex is None:
        raise ValidationError(f"Η άσκηση {exercise_id} δεν βρέθηκε")
    return ex


def delete_exercises(s: Session, exercise_ids: list[int]) -> int:
    """Βγάζει ασκήσεις από την τράπεζα. Όσες δεν δόθηκαν ποτέ σβήνονται οριστικά. Όσες
    δόθηκαν κρατιούνται κρυφές, για να μένει σωστό το ιστορικό του μαθητή."""
    n = 0
    for eid in exercise_ids:
        ex = get_exercise(s, eid)
        title = ex.title
        if ex.uses:
            ex.archived_at = datetime.now(UTC)
        else:
            s.delete(ex)
        audit.record(s, actor="user", action="exercise.delete", entity="exercise",
                     entity_id=eid, before={"title": title})
        n += 1
    s.flush()
    return n


def move_exercises(s: Session, exercise_ids: list[int], subject: str | None,
                   topic: str | None = None) -> int:
    subj = get_or_create_subject(s, subject)
    for eid in exercise_ids:
        ex = get_exercise(s, eid)
        ex.subject_id = subj.id if subj else None
        if topic is not None and topic.strip():
            ex.topic = _norm_topic(topic)
    s.flush()
    audit.record(s, actor="user", action="exercise.move", entity="exercise",
                 after={"ids": exercise_ids, "subject": subject, "topic": topic})
    return len(exercise_ids)


@dataclass
class Category:
    subject: Subject | None
    count: int
    topics: int

    @property
    def name(self) -> str:
        return self.subject.name if self.subject else "Χωρίς κατηγορία"

    @property
    def key(self) -> str:
        return self.subject.name if self.subject else "-"


def categories(s: Session) -> list[Category]:
    """Οι κατηγορίες της τράπεζας (αντικείμενα) με πλήθος ασκήσεων και θεμάτων."""
    rows = s.execute(select(Exercise.subject_id, func.count(Exercise.id),
                            func.count(func.distinct(Exercise.topic)))
                     .where(Exercise.archived_at.is_(None)).group_by(Exercise.subject_id)).all()
    counts = {sid: (n, t) for sid, n, t in rows}
    out = []
    for subj in s.scalars(select(Subject)):
        n, t = counts.get(subj.id, (0, 0))
        out.append(Category(subj, n, t))
    if None in counts:
        out.append(Category(None, *counts[None]))
    out.sort(key=lambda c: (c.subject is None, c.count == 0, fold(c.name)))
    return out


def by_topic(exercises: list[Exercise]) -> list[tuple[str, list[Exercise]]]:
    groups: dict[str, list[Exercise]] = {}
    for ex in exercises:
        groups.setdefault(ex.topic or "Γενικά", []).append(ex)
    return sorted(groups.items(), key=lambda kv: (kv[0] == "Γενικά", fold(kv[0])))


def archive_exercise(s: Session, exercise_id: int, archive: bool = True) -> Exercise:
    ex = get_exercise(s, exercise_id)
    ex.archived_at = datetime.now(UTC) if archive else None
    audit.record(s, actor="user", action="exercise.archive" if archive else "exercise.restore",
                 entity="exercise", entity_id=ex.id)
    return ex


@tool(level=1)
def search_exercises(s: Session, query: str = "", *, subject: str | None = None,
                     topic: str | None = None, difficulty: int | None = None,
                     not_given_student_id: int | None = None,
                     not_given_group_id: int | None = None, limit: int = 200) -> list[Exercise]:
    """Αναζήτηση στην τράπεζα, με φίλτρα και «όχι όσες έχουν ήδη δοθεί σε...»."""
    q = select(Exercise).where(Exercise.archived_at.is_(None))
    if query.strip():
        like = f"%{fold(query)}%"
        q = q.where(or_(func.fold(Exercise.title).like(like), func.fold(Exercise.body).like(like),
                        func.fold(Exercise.tags).like(like), func.fold(Exercise.topic).like(like)))
    if subject == "-":
        q = q.where(Exercise.subject_id.is_(None))
    elif subject:
        q = q.join(Subject, Exercise.subject_id == Subject.id).where(
            func.fold(Subject.name) == fold(subject))
    if topic:
        q = q.where(func.fold(Exercise.topic) == fold(topic))
    if difficulty:
        q = q.where(Exercise.difficulty == difficulty)
    if not_given_student_id:
        q = q.where(Exercise.id.not_in(select(ExerciseUse.exercise_id).where(
            ExerciseUse.student_id == not_given_student_id)))
    if not_given_group_id:
        q = q.where(Exercise.id.not_in(select(ExerciseUse.exercise_id).where(
            ExerciseUse.class_group_id == not_given_group_id)))
    q = q.order_by(Exercise.topic, Exercise.difficulty, Exercise.id).limit(limit)
    return list(s.scalars(q))


def topics(s: Session) -> list[str]:
    found = s.scalars(select(Exercise.topic).where(
        Exercise.archived_at.is_(None), Exercise.topic.is_not(None)).distinct())
    return sorted(found, key=fold)


def record_use(s: Session, exercise_ids: list[int], *, student_id: int | None = None,
               class_group_id: int | None = None, material_id: int | None = None,
               given_on: date | None = None, actor: str = "user") -> int:
    if (student_id is None) == (class_group_id is None):
        raise ValidationError("Διάλεξε μαθητή ή τμήμα")
    n = 0
    for eid in exercise_ids:
        get_exercise(s, eid)
        s.add(ExerciseUse(exercise_id=eid, student_id=student_id, class_group_id=class_group_id,
                          material_id=material_id, given_on=given_on or _today()))
        n += 1
    s.flush()
    audit.record(s, actor=actor, action="exercise.use", entity="exercise",
                 after={"ids": exercise_ids, "student_id": student_id,
                        "class_group_id": class_group_id})
    return n


@dataclass
class BuiltTest:
    test_material_id: int
    solutions_material_id: int | None
    exercise_ids: list[int]


def _single_markdown(exercises: list[Exercise], intro: str | None,
                     with_solutions: bool) -> str:
    text = _test_markdown(exercises, "", intro, False)
    if with_solutions:
        text += "\n---\n# Λύσεις\n\n" + _test_markdown(exercises, "", None, True)
    return text


def _test_markdown(exercises: list[Exercise], title: str, intro: str | None,
                   solutions: bool) -> str:
    parts = [intro.strip(), ""] if intro and not solutions else []
    for i, ex in enumerate(exercises, 1):
        parts.append(f"## {'Λύση ' if solutions else 'Άσκηση '}{i}. {ex.title}")
        parts.append("")
        parts.append((ex.solution or "(δεν υπάρχει λύση)") if solutions else ex.body)
        parts.append("")
    return "\n".join(parts)


@tool(level=3)
def build_test(s: Session, settings: Settings, exercise_ids: list[int], *, title: str,
               student_id: int | None = None, class_group_id: int | None = None,
               intro: str | None = None, with_solutions: bool = True,
               single_file: bool = True, actor: str = "user") -> BuiltTest:
    """Φτιάχνει διαγώνισμα (Word) από ασκήσεις της τράπεζας. Με single_file οι λύσεις μπαίνουν
    στο τέλος του ίδιου αρχείου, αλλιώς σε χωριστό αρχείο.
    Τα αρχεία μπαίνουν στο Υλικό και σημειώνεται σε ποιον δόθηκαν οι ασκήσεις."""
    from app.core.docx_writer import markdown_to_docx
    from app.modules.materials import service as mat

    if not exercise_ids:
        raise ValidationError("Διάλεξε τουλάχιστον μία άσκηση")
    if (student_id is None) == (class_group_id is None):
        raise ValidationError("Διάλεξε μαθητή ή τμήμα")
    exercises = [get_exercise(s, i) for i in exercise_ids]
    subject = next((e.subject.name for e in exercises if e.subject), None)
    stamp = _today().strftime("%Y%m%d")
    safe = re.sub(r"[^\w\-]+", "_", title, flags=re.UNICODE).strip("_")[:60] or "diagonisma"
    body = (_single_markdown(exercises, intro, with_solutions) if single_file
            else _test_markdown(exercises, title, intro, False))
    test = mat.add_material(
        s, settings, data=markdown_to_docx(body, title),
        file_name=f"{safe}_{stamp}.docx", title=title, kind="test", subject=subject,
        actor=actor).material
    mat.link_material(s, test.id, student_id=student_id, class_group_id=class_group_id,
                      actor=actor)
    sol_id = None
    if with_solutions and not single_file:
        sol = mat.add_material(
            s, settings,
            data=markdown_to_docx(_test_markdown(exercises, title, None, True),
                                  f"{title}: λύσεις"),
            file_name=f"{safe}_{stamp}_lyseis.docx", title=f"{title}: λύσεις",
            kind="solutions", subject=subject, actor=actor).material
        mat.link_material(s, sol.id, student_id=student_id, class_group_id=class_group_id,
                          actor=actor)
        sol_id = sol.id
    record_use(s, exercise_ids, student_id=student_id, class_group_id=class_group_id,
               material_id=test.id, actor=actor)
    return BuiltTest(test.id, sol_id, list(exercise_ids))


# =================== Ύλη ανά τμήμα ===================

_LINE = re.compile(
    r"^\s*(?:(?:εβδ(?:ομάδα)?\.?|week|w)\s*)?(?:(?P<week>\d{1,2})(?:\s*[.):\-]\s*|\s+))?"
    r"(?P<topic>.+?)"
    r"(?:\s*[|,]\s*(?P<date>\d{1,2}/\d{1,2}(?:/\d{2,4})?))?\s*$", re.IGNORECASE)


def _parse_date(text: str, ref: date) -> date:
    parts = [int(p) for p in text.split("/")]
    d, m = parts[0], parts[1]
    if len(parts) > 2:
        y = parts[2] + 2000 if parts[2] < 100 else parts[2]
        return date(y, m, d)
    # χωρίς έτος: η πιο κοντινή επόμενη (π.χ. τον Νοέμβριο, το «12/01» είναι Ιανουάριος)
    out = date(ref.year, m, d)
    return date(ref.year + 1, m, d) if (ref - out).days > 60 else out


def parse_syllabus(text: str, ref: date | None = None) -> list[dict]:
    """Μία ενότητα ανά γραμμή. Προαιρετικά: αριθμός εβδομάδας μπροστά και ημερομηνία στο τέλος.
    Π.χ. «3. Λίστες και tuples | 12/01»."""
    ref = ref or _today()
    out = []
    for raw in text.splitlines():
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        m = _LINE.match(raw)
        if not m or not m.group("topic").strip():
            continue
        item = {"topic": m.group("topic").strip()[:255],
                "week": int(m.group("week")) if m.group("week") else None, "planned_on": None}
        if m.group("date"):
            try:
                item["planned_on"] = _parse_date(m.group("date"), ref)
            except ValueError:
                item["topic"] = raw.strip()[:255]
        out.append(item)
    return out


def _group(s: Session, group_id: int) -> ClassGroup:
    cg = s.get(ClassGroup, group_id)
    if cg is None:
        raise ValidationError("Το τμήμα δεν βρέθηκε")
    return cg


def syllabus(s: Session, group_id: int) -> list[SyllabusItem]:
    return list(s.scalars(select(SyllabusItem).where(
        SyllabusItem.class_group_id == group_id, SyllabusItem.archived_at.is_(None))
        .order_by(SyllabusItem.position, SyllabusItem.id)))


@tool(level=2)
def add_syllabus(s: Session, group_id: int, text: str, actor: str = "user") -> list[SyllabusItem]:
    """Προσθέτει ενότητες ύλης σε τμήμα, μία ανά γραμμή."""
    _group(s, group_id)
    items = parse_syllabus(text)
    if not items:
        raise ValidationError("Γράψε μία ενότητα ανά γραμμή")
    pos = s.scalar(select(func.max(SyllabusItem.position)).where(
        SyllabusItem.class_group_id == group_id)) or 0
    created = []
    for it in items:
        pos += 1
        si = SyllabusItem(class_group_id=group_id, position=pos, **it)
        s.add(si)
        created.append(si)
    s.flush()
    audit.record(s, actor=actor, action="syllabus.add", entity="class_group", entity_id=group_id,
                 after={"count": len(created)})
    return created


def get_item(s: Session, item_id: int) -> SyllabusItem:
    it = s.get(SyllabusItem, item_id)
    if it is None or it.archived_at is not None:
        raise ValidationError(f"Η ενότητα {item_id} δεν βρέθηκε")
    return it


@tool(level=2)
def mark_done(s: Session, item_ids: list[int], *, lesson_id: int | None = None,
              done_on: date | None = None, actor: str = "user") -> list[SyllabusItem]:
    """Σημειώνει ενότητες της ύλης ως ολοκληρωμένες (σε συγκεκριμένο μάθημα ή ημερομηνία)."""
    lesson = None
    if lesson_id is not None:
        lesson = s.get(Lesson, lesson_id)
        if lesson is None:
            raise ValidationError("Το μάθημα δεν βρέθηκε")
    out = []
    for iid in item_ids:
        it = get_item(s, iid)
        if lesson is not None and lesson.class_group_id != it.class_group_id:
            raise ValidationError("Το μάθημα είναι άλλου τμήματος")
        it.done_lesson_id = lesson.id if lesson else None
        it.done_on = done_on or (sch.local(lesson.start_at).date() if lesson else _today())
        out.append(it)
    s.flush()
    audit.record(s, actor=actor, action="syllabus.done", entity="syllabus_item",
                 after={"ids": item_ids, "lesson_id": lesson_id})
    return out


def undo_done(s: Session, item_id: int) -> SyllabusItem:
    it = get_item(s, item_id)
    it.done_lesson_id, it.done_on = None, None
    audit.record(s, actor="user", action="syllabus.undo", entity="syllabus_item",
                 entity_id=it.id)
    return it


def update_item(s: Session, item_id: int, *, topic: str, week: int | None,
                planned_on: date | None, notes: str | None) -> SyllabusItem:
    it = get_item(s, item_id)
    if not topic.strip():
        raise ValidationError("Η ενότητα χρειάζεται τίτλο")
    it.topic, it.week, it.planned_on = topic.strip()[:255], week, planned_on
    it.notes = (notes or "").strip() or None
    audit.record(s, actor="user", action="syllabus.update", entity="syllabus_item",
                 entity_id=it.id)
    return it


def move_item(s: Session, item_id: int, direction: int) -> None:
    it = get_item(s, item_id)
    items = syllabus(s, it.class_group_id)
    idx = next(i for i, x in enumerate(items) if x.id == it.id)
    j = idx + (1 if direction > 0 else -1)
    if 0 <= j < len(items):
        items[idx].position, items[j].position = items[j].position, items[idx].position
        s.flush()


def archive_item(s: Session, item_id: int) -> None:
    it = get_item(s, item_id)
    it.archived_at = datetime.now(UTC)
    audit.record(s, actor="user", action="syllabus.archive", entity="syllabus_item",
                 entity_id=it.id)


@dataclass
class SyllabusProgress:
    items: list[SyllabusItem]
    today: date

    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def done(self) -> int:
        return sum(1 for i in self.items if i.done)

    @property
    def pct(self) -> int:
        return round(100 * self.done / self.total) if self.total else 0

    @property
    def behind(self) -> list[SyllabusItem]:
        return [i for i in self.items if not i.done and i.planned_on and i.planned_on < self.today]

    @property
    def upcoming(self) -> list[SyllabusItem]:
        return [i for i in self.items if not i.done][:3]


@tool(level=1)
def syllabus_progress(s: Session, group_id: int) -> SyllabusProgress:
    """Πρόοδος ύλης τμήματος: πόσα έγιναν, τι καθυστερεί, τι ακολουθεί."""
    return SyllabusProgress(syllabus(s, group_id), _today())


def groups_with_syllabus(s: Session) -> list[tuple[ClassGroup, SyllabusProgress]]:
    q = select(ClassGroup).where(ClassGroup.archived_at.is_(None)).order_by(ClassGroup.name)
    out = []
    for cg in s.scalars(q):
        p = syllabus_progress(s, cg.id)
        out.append((cg, p))
    return out
