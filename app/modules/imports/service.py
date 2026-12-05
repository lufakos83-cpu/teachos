"""Εισαγωγή μαθητών από CSV ή Excel: ανάγνωση, έλεγχος, προεπισκόπηση, οριστικοποίηση, αναίρεση.

Κάθε γραμμή του αρχείου γίνεται μαθητής + συμφωνία + τιμή (+ στόχοι, + κηδεμόνας).
Γραμμές με σφάλματα ή διπλότυπα δεν εισάγονται. Η εισαγωγή καταγράφεται ως batch
και αναιρείται ολόκληρη, όσο δεν υπάρχουν ακόμη μαθήματα πάνω σε αυτούς τους μαθητές.
"""

from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import audit
from app.core.money import MoneyError, parse_eur
from app.core.text import fold
from app.modules.agreements.models import Agreement
from app.modules.agreements.service import AgreementInput, create_agreement
from app.modules.directory.models import Activity, Student
from app.modules.directory.service import (
    StudentInput,
    ValidationError,
    add_goal,
    find_duplicates,
    save_student,
)
from app.modules.imports.models import ImportBatch

DEFAULT_ACTIVITY = "Online ιδιαίτερα"

# κανονικοποιημένη κεφαλίδα -> πεδίο
HEADER_SYNONYMS = {
    "first_name": ["ονομα", "first_name", "name", "μαθητης"],
    "last_name": ["επωνυμο", "last_name", "surname"],
    "is_minor": ["ανηλικος", "ανηλικη", "minor"],
    "subject": ["αντικειμενο", "μαθημα", "subject"],
    "level": ["επιπεδο", "ταξη", "level"],
    "rate": ["τιμη", "τιμη_ωρας", "αμοιβη", "rate"],
    "unit_minutes": ["λεπτα_μοναδας", "μοναδα_λεπτα", "unit_minutes"],
    "pay_model": ["τροπος_πληρωμης", "πληρωμη", "pay_model"],
    "cycle_hours": ["κυκλος_ωρων", "κυκλος", "ωρες_κυκλου", "cycle_hours"],
    "discount_pct": ["εκπτωση", "εκπτωση_%", "discount"],
    "goals": ["στοχοι", "στοχος", "πιστοποιησεις", "goals"],
    "calendar_title": ["τιτλος_ημερολογιου", "ημερολογιο", "calendar_title"],
    "email": ["email", "e-mail", "ηλεκτρονικο_ταχυδρομειο"],
    "phone": ["τηλεφωνο", "κινητο", "phone"],
    "guardian_name": ["γονεας", "γονεας_ονομα", "κηδεμονας", "guardian"],
    "guardian_phone": ["γονεας_τηλεφωνο", "τηλεφωνο_γονεα", "guardian_phone"],
    "guardian_email": ["γονεας_email", "email_γονεα", "guardian_email"],
    "notes": ["σημειωσεις", "notes"],
    "valid_from": ["ισχυς_απο", "απο", "valid_from"],
}

PAY_MODEL_WORDS = {
    "προπληρωμη": "prepaid_cycle", "προπληρωμη κυκλου": "prepaid_cycle",
    "prepaid": "prepaid_cycle", "prepaid_cycle": "prepaid_cycle",
    "ανα μαθημα": "per_session", "με καθε μαθημα": "per_session",
    "per_session": "per_session",
}
GOAL_WORDS = {
    "πετυχε": "passed", "περασε": "passed", "passed": "passed",
    "προετοιμασια": "preparing", "σε προετοιμασια": "preparing", "preparing": "preparing",
    "επομενο": "planned", "προγραμματισμενο": "planned", "planned": "planned",
    "αποτυχια": "failed", "failed": "failed",
}
YES = {"ναι", "ν", "yes", "y", "1", "true", "x"}


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFD", text.strip().lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    return text.replace(" ", "_").replace("-", "_")


def _norm_word(text: str) -> str:
    return _norm(text).replace("_", " ")


def map_headers(headers: list[str]) -> tuple[dict[int, str], list[str]]:
    """Στήλη -> πεδίο. Επιστρέφει και τις στήλες που δεν αναγνωρίστηκαν."""
    lookup = {_norm(syn): field_ for field_, syns in HEADER_SYNONYMS.items() for syn in syns}
    mapping, unknown = {}, []
    for i, h in enumerate(headers):
        key = lookup.get(_norm(h or ""))
        if key and key not in mapping.values():
            mapping[i] = key
        elif (h or "").strip():
            unknown.append(h)
    return mapping, unknown


def read_table(path: Path) -> list[list[str]]:
    if path.suffix.lower() in {".xlsx", ".xlsm"}:
        from openpyxl import load_workbook

        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb.worksheets[0]
        rows = [["" if v is None else str(v).strip() for v in row]
                for row in ws.iter_rows(values_only=True)]
        wb.close()
    else:
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1253")  # ελληνικά Windows / παλιό Excel
        header = text.splitlines()[0] if text else ""
        delimiter = max(";,\t", key=header.count)  # ο Excel στα ελληνικά βγάζει «;»
        rows = [[c.strip() for c in r]
                for r in csv.reader(io.StringIO(text), delimiter=delimiter)]
    return [r for r in rows if any(c for c in r)]


@dataclass
class RowResult:
    line: int
    values: dict
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    goals: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def display_name(self) -> str:
        return f"{self.values.get('first_name', '')} {self.values.get('last_name', '')}".strip()


@dataclass
class Preview:
    file_name: str
    rows: list[RowResult]
    unknown_columns: list[str]
    missing_required: list[str]

    @property
    def importable(self) -> list[RowResult]:
        return [r for r in self.rows if r.ok]

    @property
    def can_commit(self) -> bool:
        return not self.missing_required and bool(self.importable)


def _parse_date(text: str) -> date:
    text = text.strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    if " " in text:  # Excel: '2026-11-01 00:00:00'
        return _parse_date(text.split(" ")[0])
    raise ValueError(text)


def _parse_number(text: str) -> float:
    return float(text.replace(",", ".").replace("%", "").strip())


def _parse_goals(text: str) -> tuple[list[tuple[str, str]], list[str]]:
    goals, errors = [], []
    for part in [p.strip() for p in re.split(r"[;,|\n]", text) if p.strip()]:
        if "=" in part:
            title, status_word = (x.strip() for x in part.split("=", 1))
            status = GOAL_WORDS.get(_norm_word(status_word))
            if status is None:
                errors.append(f"Άγνωστη κατάσταση στόχου «{status_word}»")
                continue
        else:
            title, status = part, "preparing"
        goals.append((title, status))
    return goals, errors


def validate_rows(s: Session, table: list[list[str]], file_name: str,
                  today: date | None = None) -> Preview:
    today = today or date.today()
    if not table:
        return Preview(file_name, [], [], ["όνομα", "τιμή"])
    mapping, unknown = map_headers(table[0])
    missing = [label for key, label in (("first_name", "όνομα"), ("rate", "τιμή"))
               if key not in mapping.values()]
    results: list[RowResult] = []
    seen_names: dict[tuple[str, str], int] = {}
    for idx, raw in enumerate(table[1:], start=2):
        values = {key: (raw[i] if i < len(raw) else "") for i, key in mapping.items()}
        r = RowResult(line=idx, values=values)
        first = values.get("first_name", "").strip()
        last = values.get("last_name", "").strip()
        if not first:
            r.errors.append("Λείπει το όνομα")
        try:
            values["rate_cents"] = parse_eur(values.get("rate", ""))
        except MoneyError:
            r.errors.append(f"Μη έγκυρη τιμή «{values.get('rate', '')}»")
        try:
            values["unit_minutes_int"] = int(_parse_number(values.get("unit_minutes") or "60"))
            if values["unit_minutes_int"] <= 0:
                raise ValueError
        except ValueError:
            r.errors.append(f"Μη έγκυρα λεπτά μονάδας «{values.get('unit_minutes')}»")
        pm_word = _norm_word(values.get("pay_model") or "προπληρωμη")
        pay_model = PAY_MODEL_WORDS.get(pm_word)
        if pay_model is None:
            r.errors.append(f"Άγνωστος τρόπος πληρωμής «{values.get('pay_model')}»")
        values["pay_model_code"] = pay_model
        if pay_model == "prepaid_cycle":
            try:
                hours = _parse_number(values.get("cycle_hours") or "")
                if hours <= 0:
                    raise ValueError
                values["cycle_minutes"] = round(hours * 60)
            except ValueError:
                r.errors.append("Η προπληρωμή χρειάζεται κύκλο ωρών (π.χ. 6)")
        try:
            disc = _parse_number(values.get("discount_pct") or "0")
            if not 0 <= disc <= 100:
                raise ValueError
            values["discount_int"] = int(disc)
        except ValueError:
            r.errors.append(f"Μη έγκυρη έκπτωση «{values.get('discount_pct')}»")
        try:
            values["valid_from_date"] = (_parse_date(values["valid_from"])
                                         if values.get("valid_from") else today)
        except ValueError:
            r.errors.append(f"Μη έγκυρη ημερομηνία «{values.get('valid_from')}»")
        values["is_minor_bool"] = _norm_word(values.get("is_minor", "")) in YES
        if values["is_minor_bool"] and not values.get("guardian_name"):
            r.warnings.append("Ανήλικος χωρίς στοιχεία γονέα (μπορείς να τα προσθέσεις μετά)")
        if values.get("goals"):
            r.goals, goal_errors = _parse_goals(values["goals"])
            r.errors.extend(goal_errors)
        if first:
            key = (fold(first), fold(last))
            if key in seen_names:
                r.errors.append(f"Διπλότυπο μέσα στο αρχείο (ίδιο με γραμμή {seen_names[key]})")
            else:
                seen_names[key] = idx
            if find_duplicates(s, first, last):
                r.errors.append("Υπάρχει ήδη μαθητής με αυτό το όνομα")
        results.append(r)
    return Preview(file_name, results, unknown, missing)


def _individual_activity(s: Session) -> Activity:
    act = s.scalar(select(Activity).where(Activity.kind == "individual",
                                          Activity.archived_at.is_(None)).order_by(Activity.id))
    if act is None:
        act = Activity(name=DEFAULT_ACTIVITY, kind="individual")
        s.add(act)
        s.flush()
    return act


def commit_preview(s: Session, preview: Preview) -> ImportBatch:
    if not preview.can_commit:
        raise ValidationError("Δεν υπάρχουν έγκυρες γραμμές για εισαγωγή")
    batch = ImportBatch(kind="students", file_name=preview.file_name)
    s.add(batch)
    s.flush()
    activity = _individual_activity(s)
    created = 0
    for r in preview.importable:
        v = r.values
        st = save_student(s, StudentInput(
            first_name=v["first_name"], last_name=v.get("last_name", ""),
            is_minor=v["is_minor_bool"], level=v.get("level"), email=v.get("email"),
            phone=v.get("phone"), calendar_title=v.get("calendar_title"), notes=v.get("notes"),
            guardian_name=v.get("guardian_name"), guardian_phone=v.get("guardian_phone"),
            guardian_email=v.get("guardian_email"),
        ), import_batch_id=batch.id)
        create_agreement(s, AgreementInput(
            activity_id=activity.id, student_id=st.id, subject=v.get("subject"),
            pay_model=v["pay_model_code"], rate_cents=v["rate_cents"],
            unit_minutes=v["unit_minutes_int"], valid_from=v["valid_from_date"],
            cycle_minutes=v.get("cycle_minutes"), discount_pct=v["discount_int"],
            delivery_mode="online",
        ), import_batch_id=batch.id)
        for title, status in r.goals:
            add_goal(s, st.id, title, status)
        created += 1
    batch.rows_created = created
    batch.summary = json.dumps({"skipped": [r.line for r in preview.rows if not r.ok]})
    audit.record(s, actor="user", action="import.commit", entity="import_batch",
                 entity_id=batch.id, after={"file": preview.file_name, "created": created})
    s.flush()
    return batch


def rollback_batch(s: Session, batch_id: int) -> int:
    """Αναιρεί μια εισαγωγή. Αν κάτι έχει ήδη χτιστεί πάνω της, αρνείται και δεν αλλάζει τίποτα."""
    batch = s.get(ImportBatch, batch_id)
    if batch is None or batch.status != "committed":
        raise ValidationError("Η εισαγωγή δεν βρέθηκε ή έχει ήδη αναιρεθεί")
    students = list(s.scalars(select(Student).where(Student.import_batch_id == batch.id)))
    agreements = list(s.scalars(select(Agreement).where(Agreement.import_batch_id == batch.id)))
    try:
        with s.begin_nested():
            for ag in agreements:
                s.delete(ag)
            s.flush()
            for st in students:
                s.delete(st)
            s.flush()
    except IntegrityError as exc:
        raise ValidationError(
            "Η εισαγωγή δεν αναιρείται: υπάρχουν ήδη μαθήματα ή πληρωμές πάνω σε αυτά τα δεδομένα"
        ) from exc
    batch.status = "rolled_back"
    batch.rolled_back_at = datetime.now(UTC)
    audit.record(s, actor="user", action="import.rollback", entity="import_batch",
                 entity_id=batch.id, after={"students_removed": len(students)})
    return len(students)


def list_batches(s: Session) -> list[ImportBatch]:
    return list(s.scalars(select(ImportBatch).order_by(ImportBatch.id.desc())))


TEMPLATE_HEADERS = [
    "όνομα", "επώνυμο", "ανήλικος", "αντικείμενο", "τιμή", "λεπτά_μονάδας", "τρόπος_πληρωμής",
    "κύκλος_ωρών", "έκπτωση", "στόχοι", "τίτλος_ημερολογίου", "email", "τηλέφωνο",
    "γονέας", "γονέας_τηλέφωνο", "γονέας_email", "σημειώσεις", "ισχύς_από",
]


def template_csv() -> str:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(TEMPLATE_HEADERS)
    w.writerow(["Μαρία", "Παπαδοπούλου", "όχι", "Python", "25", "60", "προπληρωμή", "6", "0",
                "PCEP=πέτυχε, PCAP=προετοιμασία", "Μαρία", "", "", "", "", "", "", ""])
    return "﻿" + buf.getvalue()
