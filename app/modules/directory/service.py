"""Λογική για δραστηριότητες, οργανισμούς, τμήματα, μαθητές, κηδεμόνες, στόχους."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.ai.tools import tool
from app.core import audit
from app.core.text import fold
from app.modules.directory.models import (
    ACTIVITY_KINDS,
    GOAL_STATUSES,
    Activity,
    ClassGroup,
    Guardian,
    Organization,
    Student,
    StudentGoal,
    Subject,
)


class ValidationError(ValueError):
    pass


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


# ---------- Δραστηριότητες, οργανισμοί, αντικείμενα ----------

# Διακριτά χρώματα για κάθε νέα δραστηριότητα (η πρώτη κρατά το αρχικό πράσινο)
ACTIVITY_PALETTE = ["#2f6f5e", "#3563a8", "#c26a1b", "#7a4fb0", "#c2416b", "#0f8a8a", "#8a6d1f"]


def get_or_create_activity(s: Session, name: str, kind: str) -> Activity:
    if kind not in ACTIVITY_KINDS:
        raise ValidationError(f"Άγνωστο είδος δραστηριότητας: {kind}")
    act = s.scalar(select(Activity).where(Activity.name == name))
    if act is None:
        used = set(s.scalars(select(Activity.color)))
        color = next((c for c in ACTIVITY_PALETTE if c not in used), ACTIVITY_PALETTE[0])
        act = Activity(name=name, kind=kind, color=color)
        s.add(act)
        s.flush()
        audit.record(s, actor="user", action="activity.create", entity="activity",
                     entity_id=act.id, after={"name": name, "kind": kind})
    return act


def get_or_create_organization(s: Session, name: str, activity: Activity) -> Organization:
    org = s.scalar(select(Organization).where(Organization.name == name))
    if org is None:
        org = Organization(name=name, activity_id=activity.id)
        s.add(org)
        s.flush()
        audit.record(s, actor="user", action="organization.create", entity="organization",
                     entity_id=org.id, after={"name": name})
    return org


def get_or_create_subject(s: Session, name: str | None) -> Subject | None:
    name = _clean(name)
    if not name:
        return None
    subj = s.scalar(select(Subject).where(func.fold(Subject.name) == fold(name)))
    if subj is None:
        subj = Subject(name=name)
        s.add(subj)
        s.flush()
    return subj


def list_activities(s: Session) -> list[Activity]:
    return list(s.scalars(select(Activity).where(Activity.archived_at.is_(None))
                          .order_by(Activity.kind, Activity.name)))


def list_organizations(s: Session) -> list[Organization]:
    return list(s.scalars(select(Organization).where(Organization.archived_at.is_(None))
                          .order_by(Organization.name)))


def list_subjects(s: Session) -> list[Subject]:
    return list(s.scalars(select(Subject).order_by(Subject.name)))


# ---------- Τμήματα ----------

def save_class_group(
    s: Session,
    *,
    organization_id: int,
    name: str,
    subject: str | None = None,
    calendar_title: str | None = None,
    units_per_meeting: int = 2,
    notes: str | None = None,
    group_id: int | None = None,
) -> ClassGroup:
    name = _clean(name)
    if not name:
        raise ValidationError("Το όνομα τμήματος είναι υποχρεωτικό")
    if units_per_meeting < 1:
        raise ValidationError("Οι διδακτικές ώρες ανά συνάντηση πρέπει να είναι τουλάχιστον 1")
    subj = get_or_create_subject(s, subject)
    if group_id is None:
        cg = ClassGroup(organization_id=organization_id)
        s.add(cg)
        before = None
    else:
        cg = s.get(ClassGroup, group_id)
        if cg is None:
            raise ValidationError("Το τμήμα δεν βρέθηκε")
        before = _class_group_dict(cg)
    cg.name = name
    cg.subject_id = subj.id if subj else None
    cg.calendar_title = _clean(calendar_title) or name
    cg.units_per_meeting = units_per_meeting
    cg.notes = _clean(notes)
    s.flush()
    audit.record(s, actor="user", action="class_group.save", entity="class_group",
                 entity_id=cg.id, before=before, after=_class_group_dict(cg))
    return cg


def _class_group_dict(cg: ClassGroup) -> dict:
    return {"name": cg.name, "calendar_title": cg.calendar_title,
            "units_per_meeting": cg.units_per_meeting, "subject_id": cg.subject_id}


# ---------- Μαθητές ----------

@dataclass
class StudentInput:
    first_name: str
    last_name: str = ""
    is_minor: bool = False
    level: str | None = None
    email: str | None = None
    phone: str | None = None
    calendar_title: str | None = None
    notes: str | None = None
    guardian_name: str | None = None
    guardian_relation: str | None = None
    guardian_phone: str | None = None
    guardian_email: str | None = None


def _student_dict(st: Student) -> dict:
    return {
        "first_name": st.first_name, "last_name": st.last_name, "is_minor": st.is_minor,
        "level": st.level, "email": st.email, "phone": st.phone,
        "calendar_title": st.calendar_title, "notes": st.notes,
    }


def find_duplicates(s: Session, first_name: str, last_name: str,
                    exclude_id: int | None = None) -> list[Student]:
    q = select(Student).where(
        func.fold(Student.first_name) == fold(first_name),
        func.fold(Student.last_name) == fold(last_name),
    )
    if exclude_id is not None:
        q = q.where(Student.id != exclude_id)
    return list(s.scalars(q))


def save_student(s: Session, data: StudentInput, student_id: int | None = None,
                 import_batch_id: int | None = None) -> Student:
    first = _clean(data.first_name)
    if not first:
        raise ValidationError("Το όνομα είναι υποχρεωτικό")
    last = _clean(data.last_name) or ""
    if find_duplicates(s, first, last, exclude_id=student_id):
        raise ValidationError(f"Υπάρχει ήδη μαθητής με όνομα «{first} {last}».".replace(" »", "»"))
    if student_id is None:
        st = Student(import_batch_id=import_batch_id)
        s.add(st)
        before = None
    else:
        st = s.get(Student, student_id)
        if st is None:
            raise ValidationError("Ο μαθητής δεν βρέθηκε")
        before = _student_dict(st)
    st.first_name, st.last_name = first, last
    st.is_minor = bool(data.is_minor)
    st.level = _clean(data.level)
    st.email = _clean(data.email)
    st.phone = _clean(data.phone)
    st.calendar_title = _clean(data.calendar_title) or first
    st.notes = _clean(data.notes)
    s.flush()

    gname = _clean(data.guardian_name)
    if gname:
        g = st.guardians[0] if st.guardians else Guardian(student_id=st.id)
        g.full_name = gname
        g.relation = _clean(data.guardian_relation)
        g.phone = _clean(data.guardian_phone)
        g.email = _clean(data.guardian_email)
        if g not in st.guardians:
            st.guardians.append(g)
    if st.is_minor and not st.guardians and student_id is not None:
        # σε επεξεργασία επιτρέπεται, αλλά το δείχνουμε στην καρτέλα ως εκκρεμότητα
        pass
    s.flush()
    audit.record(s, actor="user", action="student.save", entity="student", entity_id=st.id,
                 before=before, after=_student_dict(st))
    return st


@tool(level=1)
def find_students(s: Session, query: str = "", include_archived: bool = False) -> list[Student]:
    """Αναζήτηση μαθητών με όνομα, επώνυμο ή τίτλο ημερολογίου."""
    q = select(Student)
    if not include_archived:
        q = q.where(Student.archived_at.is_(None))
    query = query.strip()
    if query:
        like = f"%{fold(query)}%"
        q = q.where(or_(func.fold(Student.first_name).like(like),
                        func.fold(Student.last_name).like(like),
                        func.fold(Student.calendar_title).like(like),
                        func.fold(Student.email).like(like)))
    return list(s.scalars(q.order_by(Student.first_name, Student.last_name)))


def archive_student(s: Session, student_id: int, archive: bool = True) -> Student:
    st = s.get(Student, student_id)
    if st is None:
        raise ValidationError("Ο μαθητής δεν βρέθηκε")
    st.archived_at = datetime.now(UTC) if archive else None
    audit.record(s, actor="user", action="student.archive" if archive else "student.unarchive",
                 entity="student", entity_id=st.id)
    return st


# ---------- Στόχοι ----------

def add_goal(s: Session, student_id: int, title: str, status: str = "preparing",
             achieved_on: date | None = None, notes: str | None = None) -> StudentGoal:
    title = _clean(title)
    if not title:
        raise ValidationError("Ο τίτλος στόχου είναι υποχρεωτικός")
    if status not in GOAL_STATUSES:
        raise ValidationError(f"Άγνωστη κατάσταση στόχου: {status}")
    goal = StudentGoal(student_id=student_id, title=title, status=status,
                       achieved_on=achieved_on, notes=_clean(notes))
    s.add(goal)
    s.flush()
    audit.record(s, actor="user", action="goal.add", entity="student_goal", entity_id=goal.id,
                 after={"student_id": student_id, "title": title, "status": status})
    return goal


def update_goal_status(s: Session, goal_id: int, status: str,
                       achieved_on: date | None = None) -> StudentGoal:
    if status not in GOAL_STATUSES:
        raise ValidationError(f"Άγνωστη κατάσταση στόχου: {status}")
    goal = s.get(StudentGoal, goal_id)
    if goal is None:
        raise ValidationError("Ο στόχος δεν βρέθηκε")
    before = {"status": goal.status, "achieved_on": goal.achieved_on}
    goal.status = status
    goal.achieved_on = achieved_on if status == "passed" else None
    audit.record(s, actor="user", action="goal.update", entity="student_goal", entity_id=goal.id,
                 before=before, after={"status": status, "achieved_on": goal.achieved_on})
    return goal
