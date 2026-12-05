"""Υλικό: αποθήκευση αρχείων, ανάθεση σε μαθητές/τμήματα, πακέτο για Claude.

Τα αρχεία αποθηκεύονται με όνομα το sha256 τους, άρα:
- το ίδιο αρχείο δεν αποθηκεύεται δύο φορές,
- κανένα αρχείο δεν αντικαθίσταται ποτέ,
- το αρχικό όνομα κρατιέται στη βάση και επιστρέφει στο κατέβασμα.
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.ai.tools import tool
from app.config import Settings
from app.core import audit
from app.core.text import fold
from app.modules.directory.models import ClassGroup, Student
from app.modules.directory.service import ValidationError, get_or_create_subject
from app.modules.materials.models import MATERIAL_KINDS, Material, MaterialLink
from app.modules.schedule import service as sch
from app.modules.schedule.models import Lesson

MAX_BYTES = 50 * 1024 * 1024
BLOCKED_EXT = {"exe", "bat", "cmd", "com", "msi", "scr", "ps1", "vbs", "js", "jar", "lnk",
               "dll", "reg", "hta"}
INLINE_TYPES = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg",
                "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
                "txt": "text/plain; charset=utf-8", "py": "text/plain; charset=utf-8",
                "c": "text/plain; charset=utf-8", "java": "text/plain; charset=utf-8",
                "cpp": "text/plain; charset=utf-8", "sql": "text/plain; charset=utf-8",
                "md": "text/plain; charset=utf-8", "csv": "text/plain; charset=utf-8"}


def _ext(file_name: str) -> str:
    return file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""


def safe_display_name(file_name: str) -> str:
    name = Path(file_name.replace("\\", "/")).name.strip() or "αρχείο"
    return re.sub(r"[\x00-\x1f]", "", name)[:200]


def storage_dir(settings: Settings) -> Path:
    return settings.files_dir / "materials"


def material_path(settings: Settings, m: Material) -> Path:
    return storage_dir(settings) / m.stored_name[:2] / m.stored_name


def store_file(settings: Settings, data: bytes, file_name: str) -> tuple[str, str]:
    """Αποθηκεύει τα bytes. Επιστρέφει (stored_name, sha256)."""
    ext = _ext(file_name)
    if ext in BLOCKED_EXT:
        raise ValidationError(f"Αρχεία .{ext} δεν επιτρέπονται για λόγους ασφαλείας")
    if not data:
        raise ValidationError("Το αρχείο είναι άδειο")
    if len(data) > MAX_BYTES:
        raise ValidationError("Το αρχείο είναι πολύ μεγάλο (όριο 50 MB)")
    sha = hashlib.sha256(data).hexdigest()
    stored = f"{sha}.{ext}" if ext and ext.isalnum() and len(ext) <= 8 else sha
    path = storage_dir(settings) / stored[:2] / stored
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        tmp = path.with_suffix(path.suffix + ".part")
        with open(tmp, "wb") as f:
            f.write(data)
        tmp.replace(path)
    return stored, sha


@dataclass
class AddResult:
    material: Material
    duplicate: bool


def add_material(s: Session, settings: Settings, *, data: bytes, file_name: str,
                 title: str | None = None, kind: str = "other", subject: str | None = None,
                 tags: str | None = None, notes: str | None = None,
                 actor: str = "user") -> AddResult:
    if kind not in MATERIAL_KINDS:
        raise ValidationError("Άγνωστο είδος υλικού")
    name = safe_display_name(file_name)
    stored, sha = store_file(settings, data, name)
    existing = s.scalar(select(Material).where(Material.sha256 == sha,
                                               Material.archived_at.is_(None)))
    if existing is not None:
        return AddResult(existing, duplicate=True)
    m = Material(title=(title or "").strip() or name.rsplit(".", 1)[0], kind=kind,
                 subject_id=get_or_create_subject(s, subject).id if subject and subject.strip()
                 else None,
                 tags=(tags or "").strip() or None, notes=(notes or "").strip() or None,
                 file_name=name, stored_name=stored, sha256=sha, size_bytes=len(data),
                 mime=mimetypes.guess_type(name)[0])
    s.add(m)
    s.flush()
    audit.record(s, actor=actor, action="material.add", entity="material", entity_id=m.id,
                 after={"title": m.title, "file_name": name, "sha256": sha, "size": len(data)})
    return AddResult(m, duplicate=False)


def update_material(s: Session, material_id: int, *, title: str, kind: str,
                    subject: str | None, tags: str | None, notes: str | None) -> Material:
    m = get(s, material_id)
    if not title.strip():
        raise ValidationError("Ο τίτλος δεν μπορεί να είναι κενός")
    if kind not in MATERIAL_KINDS:
        raise ValidationError("Άγνωστο είδος υλικού")
    m.title, m.kind = title.strip(), kind
    m.subject_id = get_or_create_subject(s, subject).id if subject and subject.strip() else None
    m.tags, m.notes = (tags or "").strip() or None, (notes or "").strip() or None
    audit.record(s, actor="user", action="material.update", entity="material", entity_id=m.id)
    return m


def get(s: Session, material_id: int) -> Material:
    m = s.get(Material, material_id)
    if m is None:
        raise ValidationError("Το υλικό δεν βρέθηκε")
    return m


def archive_material(s: Session, material_id: int, archive: bool = True) -> Material:
    """Αρχειοθέτηση. Το αρχείο δεν σβήνεται ποτέ από την εφαρμογή."""
    m = get(s, material_id)
    m.archived_at = datetime.now(UTC) if archive else None
    audit.record(s, actor="user", action="material.archive" if archive else "material.restore",
                 entity="material", entity_id=m.id)
    return m


@tool(level=2)
def link_material(s: Session, material_id: int, *, student_id: int | None = None,
                  class_group_id: int | None = None, lesson_id: int | None = None,
                  given_on: date | None = None, note: str | None = None,
                  actor: str = "user") -> MaterialLink:
    """Σημειώνει ότι το υλικό δόθηκε σε μαθητή ή τμήμα (προαιρετικά σε μάθημα)."""
    get(s, material_id)
    if lesson_id is not None:
        lesson = s.get(Lesson, lesson_id)
        if lesson is None:
            raise ValidationError("Το μάθημα δεν βρέθηκε")
        student_id, class_group_id = lesson.student_id, lesson.class_group_id
        given_on = given_on or sch.local(lesson.start_at).date()
    if (student_id is None) == (class_group_id is None):
        raise ValidationError("Διάλεξε μαθητή ή τμήμα")
    def same(col, value):  # noqa: ANN001, ANN202
        return col.is_(None) if value is None else col == value

    q = select(MaterialLink).where(MaterialLink.material_id == material_id,
                                   same(MaterialLink.student_id, student_id),
                                   same(MaterialLink.class_group_id, class_group_id),
                                   same(MaterialLink.lesson_id, lesson_id))
    existing = s.scalar(q)
    if existing is not None:
        return existing
    link = MaterialLink(material_id=material_id, student_id=student_id,
                        class_group_id=class_group_id, lesson_id=lesson_id,
                        given_on=given_on or date.today(), note=(note or "").strip() or None)
    s.add(link)
    s.flush()
    audit.record(s, actor=actor, action="material.link", entity="material",
                 entity_id=material_id, after={"student_id": student_id,
                                               "class_group_id": class_group_id,
                                               "lesson_id": lesson_id})
    return link


def unlink(s: Session, link_id: int) -> int:
    link = s.get(MaterialLink, link_id)
    if link is None:
        raise ValidationError("Η σύνδεση δεν βρέθηκε")
    mid = link.material_id
    s.delete(link)
    audit.record(s, actor="user", action="material.unlink", entity="material", entity_id=mid,
                 before={"student_id": link.student_id, "class_group_id": link.class_group_id})
    return mid


@tool(level=1)
def search_materials(s: Session, query: str = "", kind: str | None = None,
                     include_archived: bool = False) -> list[Material]:
    """Αναζήτηση στη βιβλιοθήκη υλικού (τίτλος, ετικέτες, όνομα αρχείου)."""
    q = select(Material)
    if not include_archived:
        q = q.where(Material.archived_at.is_(None))
    if kind:
        q = q.where(Material.kind == kind)
    if query.strip():
        like = f"%{fold(query)}%"
        q = q.where(or_(_fold_col(Material.title).like(like), _fold_col(Material.tags).like(like),
                        _fold_col(Material.file_name).like(like)))
    return list(s.scalars(q.order_by(Material.created_at.desc(), Material.id.desc())))


def _fold_col(col):  # noqa: ANN001, ANN202
    from sqlalchemy import func

    return func.fold(col)


def links_for(s: Session, *, student_id: int | None = None,
              class_group_id: int | None = None) -> list[MaterialLink]:
    q = select(MaterialLink).join(Material).where(Material.archived_at.is_(None))
    q = q.where(MaterialLink.student_id == student_id) if student_id else \
        q.where(MaterialLink.class_group_id == class_group_id)
    return list(s.scalars(q.order_by(MaterialLink.given_on.desc(), MaterialLink.id.desc())))


def links_for_lesson(s: Session, lesson_id: int) -> list[MaterialLink]:
    return list(s.scalars(select(MaterialLink).where(MaterialLink.lesson_id == lesson_id)))


# ---------- Πακέτο για Claude ----------

PACK_REQUESTS = {
    "notes": "σημειώσεις θεωρίας με παραδείγματα κώδικα",
    "exercises": "ασκήσεις διαβαθμισμένης δυσκολίας με λύσεις σε χωριστό αρχείο",
    "test": "διαγώνισμα με κλίμακα βαθμολόγησης και λύσεις σε χωριστό αρχείο",
    "review": "φύλλο επανάληψης με τα σημεία που χρειάζονται ενίσχυση",
    "plan": "πλάνο για τα επόμενα μαθήματα, με βάση την πρόοδο μέχρι τώρα",
}


def _hours(minutes: int) -> str:
    h = minutes / 60
    return f"{h:g}".replace(".", ",")


@tool(level=1)
def claude_pack(s: Session, *, student_id: int | None = None, class_group_id: int | None = None,
                request: str = "exercises", topic: str = "", use_name: bool = False,
                lessons: int = 6) -> str:
    """Κείμενο για επικόλληση σε συνομιλία με το Claude, για παραγωγή υλικού.

    Δεν περιέχει επώνυμο, τηλέφωνα, email ή κηδεμόνες. Το μικρό όνομα μπαίνει
    μόνο αν το ζητήσει ο χρήστης.
    """
    lines: list[str] = []
    what = PACK_REQUESTS.get(request, request)
    if student_id is not None:
        st = s.get(Student, student_id)
        if st is None:
            raise ValidationError("Ο μαθητής δεν βρέθηκε")
        who = st.first_name if use_name else "ο μαθητής"
        q = select(Lesson).where(Lesson.student_id == st.id)
        lines.append("Είμαι καθηγητής πληροφορικής και κάνω ιδιαίτερα μαθήματα online.")
        lines.append(f"Θέλω να μου ετοιμάσεις {what} για έναν μαθητή μου.")
        lines.append("")
        lines.append("ΣΤΟΙΧΕΙΑ ΜΑΘΗΤΗ")
        lines.append(f"- Όνομα στο υλικό: {who}")
        if st.level:
            lines.append(f"- Επίπεδο: {st.level}")
        from app.modules.agreements.service import agreements_for_student

        subjects = {a.subject.name for a in agreements_for_student(s, st.id) if a.subject}
        if subjects:
            lines.append(f"- Αντικείμενο: {', '.join(sorted(subjects))}")
        if st.is_minor:
            lines.append("- Μαθητής σχολικής ηλικίας: απλή γλώσσα, χωρίς αναφορές σε στοιχεία "
                         "ταυτότητας")
        if st.goals:
            goals = []
            for g in st.goals:
                extra = f" ({g.achieved_on:%m/%Y})" if g.achieved_on else ""
                goals.append(f"{g.title}: {g.status_label.lower()}{extra}")
            lines.append(f"- Στόχοι και πιστοποιήσεις: {'; '.join(goals)}")
    else:
        g = s.get(ClassGroup, class_group_id)
        if g is None:
            raise ValidationError("Το τμήμα δεν βρέθηκε")
        q = select(Lesson).where(Lesson.class_group_id == g.id)
        kind = "ΙΕΚ" if "ΙΕΚ" in g.organization.name else "κολλέγιο/φροντιστήριο"
        lines.append(f"Είμαι καθηγητής πληροφορικής και διδάσκω σε τμήμα ({kind}).")
        lines.append(f"Θέλω να μου ετοιμάσεις {what} για το τμήμα.")
        lines.append("")
        lines.append("ΣΤΟΙΧΕΙΑ ΤΜΗΜΑΤΟΣ")
        lines.append(f"- Μάθημα: {g.subject.name if g.subject else g.name}")
        lines.append(f"- Συναντήσεις: {g.units_per_meeting} διδακτικές ώρες των 45 λεπτών")
    recent = list(s.scalars(q.where(Lesson.status == "done")
                            .order_by(Lesson.start_at.desc()).limit(lessons)))
    noted = [x for x in reversed(recent) if x.note]
    if noted:
        lines.append("")
        lines.append("ΤΕΛΕΥΤΑΙΑ ΜΑΘΗΜΑΤΑ")
        for x in noted:
            parts = [f"- {sch.local(x.start_at):%d/%m} ({_hours(x.minutes)} ώρα)"]
            if x.note.topic:
                parts.append(f"κάναμε: {x.note.topic}")
            if x.note.homework:
                parts.append(f"για μετά: {x.note.homework}")
            lines.append(" · ".join(parts))
    given = links_for(s, student_id=student_id, class_group_id=class_group_id)[:12]
    if given:
        lines.append("")
        lines.append("ΥΛΙΚΟ ΠΟΥ ΕΧΕΙ ΗΔΗ ΠΑΡΕΙ (να μην επαναληφθεί)")
        for link in given:
            when = f", {link.given_on:%d/%m}" if link.given_on else ""
            lines.append(f"- «{link.material.title}» ({link.material.kind_label.lower()}{when})")
    lines.append("")
    lines.append("ΤΙ ΘΕΛΩ")
    lines.append(f"- {what[0].upper() + what[1:]}"
                 + (f" με θέμα: {topic.strip()}" if topic.strip() else ""))
    lines.append("- Στα ελληνικά. Κώδικας και μηνύματα κώδικα στα αγγλικά.")
    lines.append("- Να συνεχίζει από εκεί που μείναμε και να μην επαναλαμβάνει όσα έχει ήδη.")
    lines.append("- Παράδοση ως έγγραφο Word (.docx) που μπορώ να επεξεργαστώ.")
    return "\n".join(lines)
