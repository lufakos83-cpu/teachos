"""Τα δεδομένα που βλέπει το Claude μέσα από τον connector. Μόνο ανάγνωση.

Κανόνες απορρήτου (συμφωνημένοι):
- Μαθητές μόνο με το μικρό όνομα. Ποτέ επώνυμο, τηλέφωνο, email, κηδεμόνες.
- Σημειώσεις μαθημάτων, στόχοι, υλικό και αρχεία: ναι.
- Οικονομικά: ναι (ποσά, υπόλοιπα, καταστάσεις), χωρίς στοιχεία πληρωτών.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.money import format_eur
from app.core.text import fold
from app.modules.agreements.models import Agreement
from app.modules.directory.models import ClassGroup, Organization, Student
from app.modules.finance import service as fin
from app.modules.materials import service as mat
from app.modules.materials.models import Material, MaterialLink
from app.modules.schedule import service as sch
from app.modules.schedule.models import Lesson
from app.modules.teaching import service as tch
from app.modules.teaching.models import Exercise, SyllabusItem

STATUS = {"scheduled": "προγραμματισμένο", "done": "έγινε", "cancelled": "ακυρώθηκε"}
CANCELLED_BY = {"student": "ο μαθητής", "teacher": "ο καθηγητής", "org": "ο οργανισμός"}
MAX_TEXT_CHARS = 120_000
MAX_IMAGE_BYTES = 4_000_000


class NotFound(LookupError):
    pass


def _when(dt: datetime) -> str:
    return sch.local(dt).strftime("%d/%m/%Y %H:%M")


def _student(s: Session, student_id: int) -> Student:
    st = s.get(Student, student_id)
    if st is None:
        raise NotFound(f"Δεν υπάρχει μαθητής με id {student_id}")
    return st


def _group(s: Session, group_id: int) -> ClassGroup:
    cg = s.get(ClassGroup, group_id)
    if cg is None:
        raise NotFound(f"Δεν υπάρχει τμήμα με id {group_id}")
    return cg


def _group_name(cg: ClassGroup) -> str:
    return f"{cg.organization.name} · {cg.name}"


def _target(lesson: Lesson) -> str:
    if lesson.student is not None:
        return lesson.student.first_name
    if lesson.class_group is not None:
        return _group_name(lesson.class_group)
    return "χωρίς αντιστοίχιση"


def lesson_dict(lesson: Lesson, *, with_target: bool = True) -> dict:
    out: dict = {"id": lesson.id, "πότε": _when(lesson.start_at),
                 "διάρκεια_λεπτά": lesson.minutes, "κατάσταση": STATUS.get(lesson.status,
                                                                           lesson.status)}
    if with_target:
        out["για"] = _target(lesson)
    if lesson.status == "cancelled" and lesson.cancelled_by:
        out["ακύρωσε"] = CANCELLED_BY.get(lesson.cancelled_by, lesson.cancelled_by)
    if lesson.makeup_required:
        out["χρειάζεται_αναπλήρωση"] = True
    if lesson.note is not None:
        if lesson.note.topic:
            out["τι_κάναμε"] = lesson.note.topic
        if lesson.note.homework:
            out["εργασία_επόμενη_φορά"] = lesson.note.homework
    if lesson.notes:
        out["σημείωση"] = lesson.notes
    return out


def material_dict(m: Material, links: list[MaterialLink] | None = None) -> dict:
    out = {"id": m.id, "τίτλος": m.title, "είδος": m.kind_label, "αρχείο": m.file_name,
           "μέγεθος_kb": round(m.size_bytes / 1024)}
    if m.subject:
        out["αντικείμενο"] = m.subject.name
    if m.tags:
        out["ετικέτες"] = m.tags
    if m.notes:
        out["σημειώσεις"] = m.notes
    if links is not None:
        given = []
        for ln in links:
            who = ln.student.first_name if ln.student else _group_name(ln.class_group)
            item = {"σε": who}
            if ln.given_on:
                item["στις"] = ln.given_on.strftime("%d/%m/%Y")
            if ln.note:
                item["σχόλιο"] = ln.note
            given.append(item)
        out["δόθηκε"] = given
    return out


def _agreement_dict(ag: Agreement) -> dict:
    out = {"δραστηριότητα": ag.activity.name}
    if ag.subject:
        out["αντικείμενο"] = ag.subject.name
    out["τρόπος"] = "online" if ag.delivery_mode == "online" else "δια ζώσης"
    return out


def _balance_dict(bal: fin.StudentBalance) -> dict:
    out = {"κατάσταση": bal.summary, "πληρώνει_στο_επόμενο": bal.payment_due}
    if bal.payment_due:
        out["ποσό"] = format_eur(bal.due_amount_cents)
    pays = [p for p in bal.payments if p.voided_at is None][-5:]
    if pays:
        out["τελευταίες_πληρωμές"] = [
            {"ημερομηνία": p.paid_on.strftime("%d/%m/%Y"), "ποσό": format_eur(p.amount_cents)}
            for p in reversed(pays)]
    return out


# ---------- Μαθητές και τμήματα ----------

def find_students(s: Session, query: str = "", include_archived: bool = False) -> list[dict]:
    q = select(Student)
    if not include_archived:
        q = q.where(Student.archived_at.is_(None))
    if query.strip():
        q = q.where(sch_fold(Student.first_name).like(f"%{fold(query)}%"))
    out = []
    for st in s.scalars(q.order_by(Student.first_name)):
        ags = s.scalars(select(Agreement).where(Agreement.student_id == st.id,
                                                Agreement.archived_at.is_(None))).all()
        item = {"id": st.id, "όνομα": st.first_name,
                "μαθήματα": [_agreement_dict(a) for a in ags]}
        if st.level:
            item["επίπεδο"] = st.level
        goals = [f"{g.title} ({g.status_label})" for g in st.goals]
        if goals:
            item["στόχοι"] = goals
        if st.archived_at:
            item["παλιός_μαθητής"] = True
        out.append(item)
    return out


def sch_fold(col):  # noqa: ANN001, ANN201
    from sqlalchemy import func

    return func.fold(col)


def list_groups(s: Session) -> list[dict]:
    out = []
    q = select(ClassGroup).join(Organization).where(ClassGroup.archived_at.is_(None))
    for cg in s.scalars(q.order_by(Organization.name, ClassGroup.name)):
        item = {"id": cg.id, "οργανισμός": cg.organization.name, "τμήμα": cg.name}
        if cg.subject:
            item["αντικείμενο"] = cg.subject.name
        if cg.notes:
            item["σημειώσεις"] = cg.notes
        out.append(item)
    return out


def _lessons_overview(lessons: list[Lesson], now: datetime, history: int) -> dict:
    past = [ln for ln in lessons if ln.start_at <= now]
    upcoming = [ln for ln in lessons if ln.start_at > now and ln.status == "scheduled"]
    return {
        "σύνολο_μαθημάτων_που_έγιναν": sum(1 for ln in past if ln.status == "done"),
        "πρόσφατα_μαθήματα": [lesson_dict(ln, with_target=False)
                              for ln in reversed(past[-history:])],
        "επόμενα_μαθήματα": [lesson_dict(ln, with_target=False) for ln in upcoming[:5]],
    }


def student_overview(s: Session, student_id: int, history: int = 10,
                     now: datetime | None = None) -> dict:
    now = now or sch.utc_now()
    st = _student(s, student_id)
    out: dict = {"id": st.id, "όνομα": st.first_name}
    if st.level:
        out["επίπεδο"] = st.level
    if st.notes:
        out["σημειώσεις_μαθητή"] = st.notes
    out["στόχοι"] = [goal_dict(s, g) for g in st.goals]
    ags = s.scalars(select(Agreement).where(Agreement.student_id == st.id,
                                            Agreement.archived_at.is_(None))).all()
    out["μαθήματα"] = []
    for ag in ags:
        item = _agreement_dict(ag)
        item["οικονομικά"] = _balance_dict(fin.student_balance(s, ag, now))
        out["μαθήματα"].append(item)
    out.update(_lessons_overview(sch.lessons_for_student(s, st.id), now, history))
    by_material: dict[int, list[MaterialLink]] = {}
    for ln in mat.links_for(s, student_id=st.id):
        by_material.setdefault(ln.material_id, []).append(ln)
    out["υλικό"] = [material_dict(links[0].material, links) for links in by_material.values()]
    return out


def group_overview(s: Session, group_id: int, history: int = 10,
                   now: datetime | None = None) -> dict:
    now = now or sch.utc_now()
    cg = _group(s, group_id)
    out: dict = {"id": cg.id, "οργανισμός": cg.organization.name, "τμήμα": cg.name}
    if cg.subject:
        out["αντικείμενο"] = cg.subject.name
    if cg.notes:
        out["σημειώσεις_τμήματος"] = cg.notes
    lessons = list(s.scalars(select(Lesson).where(Lesson.class_group_id == cg.id)
                             .order_by(Lesson.start_at)))
    out.update(_lessons_overview(lessons, now, history))
    p = tch.syllabus_progress(s, cg.id)
    if p.total:
        out["ύλη"] = {"ολοκλήρωση": f"{p.done}/{p.total} ({p.pct}%)",
                      "ενότητες": [syllabus_dict(i) for i in p.items],
                      "καθυστερούν": [i.topic for i in p.behind]}
    by_material: dict[int, list[MaterialLink]] = {}
    for ln in mat.links_for(s, class_group_id=cg.id):
        by_material.setdefault(ln.material_id, []).append(ln)
    out["υλικό"] = [material_dict(links[0].material, links) for links in by_material.values()]
    return out


# ---------- Πρόγραμμα ----------

def lessons(s: Session, from_date: date, to_date: date, student_id: int | None = None,
            group_id: int | None = None) -> list[dict]:
    if to_date < from_date:
        from_date, to_date = to_date, from_date
    if (to_date - from_date) > timedelta(days=366):
        raise ValueError("Το διάστημα μπορεί να είναι έως ένα έτος")
    out = []
    for ln in sch.lessons_between(s, from_date, to_date):
        if student_id and ln.student_id != student_id:
            continue
        if group_id and ln.class_group_id != group_id:
            continue
        out.append(lesson_dict(ln))
    return out


# ---------- Υλικό ----------

def find_materials(s: Session, query: str = "", student_id: int | None = None,
                   group_id: int | None = None) -> list[dict]:
    q = select(Material).where(Material.archived_at.is_(None))
    if query.strip():
        like = f"%{fold(query)}%"
        q = q.where(or_(sch_fold(Material.title).like(like), sch_fold(Material.tags).like(like),
                        sch_fold(Material.file_name).like(like),
                        sch_fold(Material.notes).like(like)))
    if student_id:
        q = q.where(Material.id.in_(select(MaterialLink.material_id)
                                    .where(MaterialLink.student_id == student_id)))
    if group_id:
        q = q.where(Material.id.in_(select(MaterialLink.material_id)
                                    .where(MaterialLink.class_group_id == group_id)))
    items = s.scalars(q.order_by(Material.created_at.desc(), Material.id.desc()).limit(100))
    return [material_dict(m, list(m.links)) for m in items]


@dataclass
class FileContent:
    """Αποτέλεσμα ανάγνωσης: κείμενο ή εικόνα (bytes + mime)."""

    header: str
    text: str | None = None
    image: bytes | None = None
    image_mime: str | None = None


TEXT_EXT = {"txt", "md", "py", "c", "h", "cpp", "hpp", "java", "js", "ts", "html", "css", "sql",
            "csv", "json", "xml", "yaml", "yml", "ipynb", "tex", "cs", "php", "rb", "go", "rs",
            "kt", "swift", "sh", "bat", "ps1", "ini", "cfg", "toml"}
IMAGE_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
              "webp": "image/webp"}


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1253", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    parts = []
    for i, page in enumerate(reader.pages, 1):
        parts.append(f"--- Σελίδα {i} ---\n{page.extract_text() or ''}")
    return "\n".join(parts)


def _docx_text(data: bytes) -> str:
    import docx

    d = docx.Document(io.BytesIO(data))
    parts = [p.text for p in d.paragraphs]
    for t in d.tables:
        for row in t.rows:
            parts.append(" | ".join(c.text for c in row.cells))
    return "\n".join(parts)


def _pptx_text(data: bytes) -> str:
    from pptx import Presentation

    pres = Presentation(io.BytesIO(data))
    parts = []
    for i, slide in enumerate(pres.slides, 1):
        parts.append(f"--- Διαφάνεια {i} ---")
        for shape in slide.shapes:
            if shape.has_text_frame:
                parts.append(shape.text_frame.text)
    return "\n".join(parts)


def _xlsx_text(data: bytes) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    parts = []
    for ws in wb.worksheets:
        parts.append(f"--- Φύλλο {ws.title} ---")
        for row in ws.iter_rows(values_only=True):
            if any(v is not None for v in row):
                parts.append(";".join("" if v is None else str(v) for v in row))
    return "\n".join(parts)


EXTRACTORS = {"pdf": _pdf_text, "docx": _docx_text, "pptx": _pptx_text, "xlsx": _xlsx_text}


def read_material(s: Session, settings: Settings, material_id: int) -> FileContent:
    m = s.get(Material, material_id)
    if m is None or m.archived_at is not None:
        raise NotFound(f"Δεν υπάρχει υλικό με id {material_id}")
    path = mat.material_path(settings, m)
    if not path.exists():
        raise NotFound("Το αρχείο λείπει από τον δίσκο")
    data = path.read_bytes()
    ext = m.extension
    header = f"{m.title} ({m.file_name}, {m.kind_label})"
    if ext in IMAGE_MIME:
        if len(data) > MAX_IMAGE_BYTES:
            return FileContent(header, text="Η εικόνα είναι πολύ μεγάλη για να σταλεί.")
        return FileContent(header, image=data, image_mime=IMAGE_MIME[ext])
    if ext in EXTRACTORS:
        try:
            text = EXTRACTORS[ext](data)
        except Exception as exc:  # noqa: BLE001
            return FileContent(header, text=f"Δεν διαβάστηκε το αρχείο: {exc}")
    elif ext in TEXT_EXT:
        text = _decode(data)
    else:
        return FileContent(header, text=f"Το είδος αρχείου .{ext} δεν διαβάζεται ως κείμενο.")
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS] + "\n\n[... το αρχείο κόπηκε εδώ λόγω μεγέθους ...]"
    return FileContent(header, text=text)


# ---------- Οικονομικά ----------

def finance_overview(s: Session, months: int = 6, now: datetime | None = None) -> dict:
    now = now or sch.utc_now()
    months = max(1, min(months, 24))
    last = fin.month_key(sch.local(now).date())
    first = fin.add_months(last, -(months - 1))
    income = []
    for mi in fin.income_by_month(s, first, last):
        income.append({"μήνας": mi.label, "αξία_μαθημάτων": format_eur(mi.earned_total),
                       "εισπράξεις": format_eur(mi.received_total),
                       "ώρες_διδασκαλίας": round(mi.teaching_minutes / 60, 1),
                       "ανά_δραστηριότητα": {k: format_eur(v) for k, v in mi.earned.items()}})
    students = []
    for ag in fin.student_agreements(s):
        bal = fin.student_balance(s, ag, now)
        item = {"μαθητής": ag.student.first_name, "student_id": ag.student_id,
                **_agreement_dict(ag), "κατάσταση": bal.summary}
        if bal.payment_due:
            item["πληρώνει_στο_επόμενο"] = format_eur(bal.due_amount_cents)
        students.append(item)
    orgs = []
    for org in fin.organizations(s):
        months_ = fin.org_months(s, org, now)
        if not months_:
            continue
        orgs.append({"οργανισμός": org.name, "μήνες": [
            {"μήνας": m.label, "κατάσταση": m.status_label,
             "αξία": format_eur(m.earned_cents), "πληρώθηκαν": format_eur(m.paid_cents),
             "υπόλοιπο": format_eur(m.remaining_cents),
             **({"προθεσμία": f"{m.due_from:%d/%m} έως {m.due_to:%d/%m}"}
                if m.due_from and m.due_to else {})}
            for m in months_[-months:]]})
    return {"ανά_μήνα": income, "μαθητές": students, "οργανισμοί": orgs}


def pick_lesson(s: Session, student_id: int | None, group_id: int | None,
                day: date | None = None, now: datetime | None = None) -> Lesson | None:
    """Το μάθημα όπου κουμπώνει ό,τι φτιάχνεται: της συγκεκριμένης μέρας αν δοθεί, αλλιώς
    το σημερινό, αλλιώς το επόμενο προγραμματισμένο (έως 30 μέρες μπροστά)."""
    if not student_id and not group_id:
        return None
    now = now or sch.utc_now()
    today = sch.local(now).date()
    q = select(Lesson).where(Lesson.status != "cancelled")
    q = q.where(Lesson.student_id == student_id) if student_id else \
        q.where(Lesson.class_group_id == group_id)
    if day is not None:
        start, end = sch.local_day_bounds(day)
        return s.scalar(q.where(Lesson.start_at >= start, Lesson.start_at < end)
                        .order_by(Lesson.start_at))
    start, end = sch.local_day_bounds(today)
    found = s.scalar(q.where(Lesson.start_at >= start, Lesson.start_at < end)
                     .order_by(Lesson.start_at))
    if found is not None:
        return found
    limit, _ = sch.local_day_bounds(today + timedelta(days=30))
    return s.scalar(q.where(Lesson.start_at >= now, Lesson.start_at < limit,
                            Lesson.status == "scheduled").order_by(Lesson.start_at))


def _attach(s: Session, material_id: int, student_id: int | None, group_id: int | None,
            lesson_id: int | None, lesson_date: date | None, note: str | None = None) -> dict:
    lesson = s.get(Lesson, lesson_id) if lesson_id else pick_lesson(s, student_id, group_id,
                                                                     lesson_date)
    if lesson_id and lesson is None:
        raise NotFound(f"Δεν υπάρχει μάθημα με id {lesson_id}")
    if lesson is None and lesson_date is not None:
        raise NotFound(f"Δεν βρέθηκε μάθημα στις {lesson_date:%d/%m/%Y} για αυτόν τον μαθητή "
                       "ή το τμήμα")
    if lesson is not None:
        link = mat.link_material(s, material_id, lesson_id=lesson.id, note=note, actor="agent")
    else:
        link = mat.link_material(s, material_id, student_id=student_id,
                                 class_group_id=None if student_id else group_id, note=note,
                                 actor="agent")
    out = {"δόθηκε_σε": link.student.first_name if link.student
           else _group_name(link.class_group)}
    if lesson is not None:
        out["κούμπωσε_στο_μάθημα"] = {"lesson_id": lesson.id, "πότε": _when(lesson.start_at)}
    else:
        out["κούμπωσε_στο_μάθημα"] = "κανένα (δεν υπάρχει σημερινό ή επόμενο μάθημα)"
    return out


# ---------- Γραφή (μόνο με άδεια γραφής) ----------

WRITE_EXT = {"md", "txt", "py", "sql", "c", "cpp", "h", "java", "js", "html", "css", "json",
             "csv", "ipynb", "docx"}
MAX_SAVE_BYTES = 2_000_000


def save_material(s: Session, settings: Settings, *, title: str, content: str, file_name: str,
                  kind: str = "other", student_id: int | None = None,
                  group_id: int | None = None, lesson_id: int | None = None,
                  lesson_date: date | None = None, subject: str | None = None,
                  tags: str | None = None, notes: str | None = None) -> dict:
    """Σώζει κείμενο ως αρχείο υλικού και το κουμπώνει στο μάθημα (σημερινό ή επόμενο).
    Με κατάληξη .docx το Markdown γίνεται Word."""
    from app.core.docx_writer import markdown_to_docx
    from app.modules.materials.models import MATERIAL_KINDS

    name = mat.safe_display_name(file_name.strip() or "arxeio.md")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in WRITE_EXT:
        raise ValueError(f"Επιτρέπονται αρχεία: {', '.join(sorted(WRITE_EXT))}")
    if kind not in MATERIAL_KINDS:
        raise ValueError(f"Είδος υλικού: {', '.join(MATERIAL_KINDS)}")
    if not content.strip():
        raise ValueError("Το περιεχόμενο είναι κενό")
    if student_id:
        _student(s, student_id)
    if group_id:
        _group(s, group_id)
    if lesson_date is not None and not lesson_id and \
            pick_lesson(s, student_id, group_id, lesson_date) is None:
        raise NotFound(f"Δεν βρέθηκε μάθημα στις {lesson_date:%d/%m/%Y} για αυτόν τον μαθητή "
                       "ή το τμήμα. Δεν σώθηκε τίποτα.")
    data = markdown_to_docx(content, title) if ext == "docx" else content.encode("utf-8")
    if len(data) > MAX_SAVE_BYTES:
        raise ValueError("Το αρχείο είναι πολύ μεγάλο (έως 2 MB)")
    res = mat.add_material(s, settings, data=data, file_name=name, title=title, kind=kind,
                           subject=subject, tags=tags, notes=notes, actor="agent")
    m = res.material
    out = {"id": m.id, "τίτλος": m.title, "αρχείο": m.file_name,
           "ήταν_ήδη_αποθηκευμένο": res.duplicate}
    if lesson_id or student_id or group_id:
        out.update(_attach(s, m.id, student_id, group_id, lesson_id, lesson_date))
    s.commit()
    return out


def save_lesson_note(s: Session, lesson_id: int, topic: str | None = None,
                     homework: str | None = None, append: bool = True) -> dict:
    """Γράφει «τι κάναμε» και «εργασία» σε μάθημα. Με append=True προσθέτει στο υπάρχον."""
    lesson = s.get(Lesson, lesson_id)
    if lesson is None:
        raise NotFound(f"Δεν υπάρχει μάθημα με id {lesson_id}")
    old_topic = lesson.note.topic if lesson.note else None
    old_hw = lesson.note.homework if lesson.note else None

    def merge(old: str | None, new: str | None) -> str | None:
        if new is None:
            return old
        if append and old and new.strip() not in old:
            return f"{old}\n{new.strip()}"
        return new

    sch.save_note(s, lesson.id, merge(old_topic, topic), merge(old_hw, homework), actor="agent")
    s.commit()
    return lesson_dict(lesson)


def give_material(s: Session, material_id: int, student_id: int | None = None,
                  group_id: int | None = None, lesson_id: int | None = None,
                  note: str | None = None, lesson_date: date | None = None) -> dict:
    m = s.get(Material, material_id)
    if m is None or m.archived_at is not None:
        raise NotFound(f"Δεν υπάρχει υλικό με id {material_id}")
    if not (student_id or group_id or lesson_id):
        raise ValueError("Πες σε ποιον μαθητή, τμήμα ή μάθημα")
    out = {"υλικό": m.title, **_attach(s, material_id, student_id, group_id, lesson_id,
                                        lesson_date, note)}
    s.commit()
    return out


# ---------- Πιστοποιήσεις, ασκήσεις, ύλη ----------

def goal_dict(s: Session, g) -> dict:  # noqa: ANN001
    r = tch.readiness(s, g)
    out = {"goal_id": g.id, "στόχος": g.title, "κατάσταση": g.status_label,
           "ετοιμότητα": r.label, "βάση": f"{r.pass_pct}%"}
    if g.notes:
        out["σημείωση"] = g.notes
    if r.exam_date:
        out["εξέταση"] = r.exam_date.strftime("%d/%m/%Y")
    if r.scores:
        out["test"] = [{"ημερομηνία": p.taken_on.strftime("%d/%m/%Y"), "test": p.source,
                        "βαθμός": f"{p.score_pct}%"} for p in r.scores[-10:]]
        out["μέσος_όρος_3_τελευταίων"] = f"{round(r.recent_avg)}%"
    return out


def certifications(s: Session) -> list[dict]:
    out = []
    for r in tch.cert_board(s):
        item = {"μαθητής": r.goal.student.first_name, "student_id": r.goal.student_id,
                **goal_dict(s, r.goal)}
        if r.days_left is not None:
            item["μέρες_μέχρι_την_εξέταση"] = r.days_left
        out.append(item)
    return out


def syllabus_dict(i: SyllabusItem) -> dict:
    out = {"item_id": i.id, "ενότητα": i.topic, "έγινε": i.done}
    if i.week:
        out["εβδομάδα"] = i.week
    if i.planned_on:
        out["προβλέπεται"] = i.planned_on.strftime("%d/%m/%Y")
    if i.done_on:
        out["ολοκληρώθηκε"] = i.done_on.strftime("%d/%m/%Y")
    if i.notes:
        out["σημείωση"] = i.notes
    return out


def exercise_dict(ex: Exercise, full: bool = True) -> dict:
    out = {"id": ex.id, "τίτλος": ex.title, "δυσκολία": ex.difficulty_label}
    if ex.subject:
        out["αντικείμενο"] = ex.subject.name
    if ex.topic:
        out["θέμα"] = ex.topic
    if ex.tags:
        out["ετικέτες"] = ex.tags
    if full:
        out["εκφώνηση"] = ex.body
        out["έχει_λύση"] = bool(ex.solution)
    given = []
    for u in ex.uses:
        who = u.student.first_name if u.student else _group_name(u.class_group)
        given.append(f"{who} ({u.given_on:%d/%m/%Y})")
    if given:
        out["δόθηκε"] = given
    return out


def find_exercises(s: Session, query: str = "", subject: str | None = None,
                   topic: str | None = None, difficulty: int | None = None,
                   not_given_student_id: int | None = None,
                   not_given_group_id: int | None = None) -> dict:
    items = tch.search_exercises(s, query, subject=subject, topic=topic, difficulty=difficulty,
                                 not_given_student_id=not_given_student_id,
                                 not_given_group_id=not_given_group_id, limit=60)
    return {"θέματα_στην_τράπεζα": tch.topics(s), "ασκήσεις": [exercise_dict(e) for e in items]}


def add_exercises(s: Session, exercises: list[dict], source_material_id: int | None = None) -> dict:
    created, existing = [], []
    for e in exercises:
        before = s.scalar(select(Exercise.id).order_by(Exercise.id.desc()))
        ex = tch.add_exercise(s, title=e.get("title", ""), body=e.get("body", ""),
                              solution=e.get("solution"), subject=e.get("subject"),
                              topic=e.get("topic"), difficulty=int(e.get("difficulty") or 2),
                              tags=e.get("tags"), source_material_id=source_material_id,
                              actor="agent")
        (created if before is None or ex.id > before else existing).append(ex.id)
    s.commit()
    return {"νέες": created, "υπήρχαν_ήδη": existing}


def build_test(s: Session, settings: Settings, exercise_ids: list[int], title: str,
               student_id: int | None = None, group_id: int | None = None,
               intro: str | None = None, with_solutions: bool = True,
               single_file: bool = True) -> dict:
    built = tch.build_test(s, settings, exercise_ids, title=title, student_id=student_id,
                           class_group_id=None if student_id else group_id, intro=intro,
                           with_solutions=with_solutions, single_file=single_file,
                           actor="agent")
    s.commit()
    return {"διαγώνισμα_material_id": built.test_material_id,
            "λύσεις_material_id": built.solutions_material_id,
            "ασκήσεις": len(built.exercise_ids)}


def add_practice_score(s: Session, student_id: int, goal: str, score_pct: int, source: str,
                       taken_on: date | None = None) -> dict:
    _student(s, student_id)
    g = tch.find_goal(s, student_id, goal)
    tch.add_score(s, g.id, score_pct=score_pct, source=source, taken_on=taken_on,
                  actor="agent")
    s.commit()
    return goal_dict(s, g)


def set_exam(s: Session, student_id: int, goal: str, exam_date: date | None,
             pass_pct: int | None = None) -> dict:
    _student(s, student_id)
    g = tch.find_goal(s, student_id, goal)
    current = tch.get_exam(s, g.id)
    tch.set_exam(s, g.id, exam_date=exam_date,
                 pass_pct=pass_pct or (current.pass_pct if current else 70), actor="agent")
    s.commit()
    return goal_dict(s, g)


def add_syllabus(s: Session, group_id: int, lines: str) -> dict:
    _group(s, group_id)
    items = tch.add_syllabus(s, group_id, lines, actor="agent")
    s.commit()
    return {"προστέθηκαν": [syllabus_dict(i) for i in items]}


def syllabus_done(s: Session, item_ids: list[int], lesson_id: int | None = None) -> dict:
    items = tch.mark_done(s, item_ids, lesson_id=lesson_id, actor="agent")
    s.commit()
    p = tch.syllabus_progress(s, items[0].class_group_id)
    return {"ολοκληρώθηκαν": [i.topic for i in items],
            "πρόοδος": f"{p.done}/{p.total} ({p.pct}%)"}


# ---------------- Email ----------------
# Το Claude δεν βλέπει ποτέ διευθύνσεις μαθητών ή κηδεμόνων: δίνει student_id και η εφαρμογή
# βρίσκει μόνη της τον παραλήπτη. Βλέπει μόνο διευθύνσεις που του έδωσε ο ίδιος ο χρήστης.

def mail_contacts(s: Session) -> dict:
    from app.modules.mail import service as ml

    return {"επαφές": [{"contact_id": c.id, "όνομα": c.name, "σχέση": c.relation}
                       for c in ml.contacts(s)],
            "ρυθμισμένο_gmail": ml.settings(s).ready,
            "απευθείας_αποστολή": ml.claude_may_send(s)}


def draft_email(s: Session, settings, *, subject: str, body: str,  # noqa: ANN001
                contact_id: int | None = None, student_id: int | None = None,
                to_guardian: bool | None = None, address: str | None = None,
                lesson_id: int | None = None, send_now: bool = False,
                material_ids: list[int] | None = None,
                attach_budget_month: str | None = None) -> dict:
    from app.modules.mail import service as ml

    chosen = [x for x in (contact_id, student_id, address) if x]
    if len(chosen) != 1:
        raise ValueError("Δώσε ακριβώς ένα από: contact_id, student_id ή address.")
    cfg = ml.settings(s)
    sid = cid = None
    if contact_id:
        c = next((c for c in ml.contacts(s) if c.id == contact_id), None)
        if c is None:
            raise NotFound(f"Δεν υπάρχει επαφή με id {contact_id}")
        to_addr, to_name, shown, cid = c.email, c.name, c.name, c.id
    elif student_id:
        st = _student(s, student_id)
        sid = st.id
        guardians = sorted((g for g in st.guardians if g.email), key=lambda g: not g.is_payer)
        if to_guardian or st.is_minor or (to_guardian is None and not st.email):
            if not guardians:
                raise NotFound(f"Ο κηδεμόνας του/της {st.first_name} δεν έχει email στο TeachOS.")
            to_addr, to_name = guardians[0].email, guardians[0].full_name
            shown = f"κηδεμόνας του/της {st.first_name}"
        else:
            if not st.email:
                raise NotFound(f"{st.first_name}: δεν υπάρχει email στο TeachOS.")
            to_addr, to_name, shown = st.email, st.first_name, st.first_name
    else:
        to_addr, to_name, shown = address.strip(), None, address.strip()
    text = body.rstrip()
    if cfg.signature and cfg.signature.strip() not in text[-200:]:
        text += "\n\n" + cfg.signature
    try:
        row = ml.create_draft(s, to_addr=to_addr, to_name=to_name, subject=subject, body=text,
                              student_id=sid, contact_id=cid, lesson_id=lesson_id,
                              created_by="claude")
        for mid in material_ids or []:
            ml.attach_material(s, row.id, mid)
        if attach_budget_month:
            attach_budget(s, settings, row.id, attach_budget_month)
    except PermissionError:
        s.rollback()
        raise
    except ml.MailError as exc:
        s.rollback()
        raise ValueError(str(exc)) from exc
    status = "περιμένει έγκριση στο TeachOS (Email → Προς αποστολή)"
    if send_now and ml.claude_may_send(s):
        s.commit()
        try:
            ml.send(s, row.id, None, settings)
            status = "στάλθηκε"
        except ml.MailError as exc:
            status = f"δεν στάλθηκε: {exc}. Έμεινε στα «Προς αποστολή»."
    s.commit()
    if row.status == "draft":
        _notify_draft(s, settings, row, shown)
    return {"email_id": row.id, "προς": shown, "θέμα": row.subject, "κατάσταση": status,
            "συνημμένα": [a.file_name for a in ml.attachments(s, row.id)]}


def _notify_draft(s: Session, settings, row, shown: str) -> None:  # noqa: ANN001
    from app.modules.notify import service as ntf

    try:
        ntf.deliver(s, ntf.Notice(f"mail_claude:{row.id}", "mail_review",
                                  "Email από το Claude προς έγκριση",
                                  f"Προς {shown}: {row.subject}", "/mail"),
                    ntf.webpush_sender(settings))
        s.commit()
    except Exception:  # noqa: BLE001
        s.rollback()



# ---------------- Προσωπικά οικονομικά (μόνο αν τα επέτρεψε ο χρήστης) ----------------

HOUSEHOLD_OFF = ("Ο χρήστης δεν έχει επιτρέψει στο Claude να βλέπει τα προσωπικά οικονομικά. "
                 "Ενεργοποιείται στο TeachOS: Οικονομικά → Σταθερά → Πρόσβαση του Claude.")


def _month(s: Session, month: str | None) -> str:
    from app.modules.finance import service as fin
    from app.modules.household import service as hh

    key = month or fin.month_key(hh._today())
    fin.month_first(key)
    return key


def household_month(s: Session, month: str | None = None) -> dict:
    from app.modules.household import service as hh

    if not hh.claude_can_read(s):
        raise PermissionError(HOUSEHOLD_OFF)
    sh = hh.month_sheet(s, _month(s, month))

    def rows(items) -> list[dict]:  # noqa: ANN001
        return [{"όνομα": r.name, "αναμενόμενο": format_eur(r.expected_cents),
                 "πληρώθηκε": format_eur(r.paid_cents),
                 "υπόλοιπο": format_eur(max(r.expected_cents - r.paid_cents, 0)),
                 **({"σημείωση": r.note} if r.note else {})} for r in items]

    return {"μήνας": sh.label, "έσοδα": rows(sh.incomes), "έξοδα": rows(sh.expenses),
            "σύνολα": {"αναμενόμενα_έσοδα": format_eur(sh.income_expected),
                       "έσοδα_που_μπήκαν": format_eur(sh.income_paid),
                       "αναμενόμενα_έξοδα": format_eur(sh.expense_expected),
                       "έξοδα_που_πληρώθηκαν": format_eur(sh.expense_paid),
                       "διαφορά": format_eur(sh.difference), "τρέχον": format_eur(sh.current)}}


def attach_budget(s: Session, settings, mail_id: int, month: str) -> str:  # noqa: ANN001
    from app.modules.household import report
    from app.modules.household import service as hh
    from app.modules.mail import service as ml

    if not hh.claude_can_read(s):
        raise PermissionError(HOUSEHOLD_OFF)
    sh = hh.month_sheet(s, _month(s, month))
    att = ml.attach_upload(s, settings, mail_id, report.file_name(sh), report.sheet_xlsx(sh),
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    return att.file_name


# ---------------- Υπενθυμίσεις ----------------

def add_reminder(s: Session, *, text: str, when: str, repeat: str = "none",
                 area: str | None = None, notes: str | None = None) -> dict:
    from datetime import datetime as _dt

    from app.modules.reminders import service as rem

    try:
        local_dt = _dt.fromisoformat(when.strip().replace("Z", ""))
    except ValueError as exc:
        raise ValueError("Η ώρα θέλει μορφή ΕΕΕΕ-ΜΜ-ΗΗTΩΩ:ΛΛ σε ώρα Ελλάδας.") from exc
    if local_dt.tzinfo is not None:
        local_dt = local_dt.astimezone(sch._tz).replace(tzinfo=None)
    try:
        r = rem.add(s, text=text, due_at=rem.to_utc(local_dt), repeat=repeat, area=area,
                    notes=notes, created_by="claude")
    except rem.ReminderError as exc:
        raise ValueError(str(exc)) from exc
    s.commit()
    past = r.due_at <= sch.utc_now()
    return {"reminder_id": r.id, "κείμενο": r.text, "πότε": rem.when_label(r),
            "επανάληψη": r.repeat,
            "σημείωση": "Η ώρα έχει ήδη περάσει: θα ειδοποιηθεί αμέσως." if past else
            "Θα έρθει ειδοποίηση στο κινητό εκείνη την ώρα."}


def list_reminders(s: Session, days: int = 14) -> dict:
    from app.modules.reminders import service as rem

    b = rem.board(s, days=max(1, min(days, 90)))

    def rows(items) -> list[dict]:  # noqa: ANN001
        return [{"id": r.id, "κείμενο": r.text, "πότε": rem.when_label(r),
                 **({"τομέας": r.area} if r.area else {}),
                 **({"επανάληψη": r.repeat} if r.repeat != "none" else {})} for r in items]

    return {"καθυστερημένες": rows(b.overdue), "σήμερα": rows(b.today),
            "επόμενες": rows(b.upcoming)}
