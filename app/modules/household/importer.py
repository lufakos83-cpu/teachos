"""Εισαγωγή του μηνιαίου εξοδολογίου από Excel (ένα φύλλο ανά μήνα).

Η μορφή που αναγνωρίζεται (όπως το MANAGEMENT_NEW.xlsx):
- φύλλα με όνομα μήνα, π.χ. «ΝΟΕΜΒΡΙΟΣ 2026»,
- δύο μπλοκ στηλών: «ΠΗΓΗ ΕΣΟΔΟΥ | ΕΣΟΔΟ | ΠΛΗΡΩΜΗ» και «ΠΗΓΗ ΕΞΟΔΟΥ | ΕΞΟΔΟ | ΠΛΗΡΩΜΗ»,
- γραμμή «ΣΥΝΟΛΟ» στο τέλος.

Αρχείο με κωδικό ανοίγματος ξεκλειδώνεται τοπικά με τον κωδικό που δίνει ο χρήστης.
Ο κωδικός δεν αποθηκεύεται πουθενά.
"""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.text import fold
from app.modules.finance import service as fin
from app.modules.household import service as hh
from app.modules.household.models import BudgetCategory, RecurringItem, Transaction

MONTHS = {"ιανουαρ": 1, "φεβρουαρ": 2, "μαρτ": 3, "απριλ": 4, "μαι": 5, "ιουν": 6,
          "ιουλ": 7, "αυγουστ": 8, "σεπτεμβρ": 9, "οκτωβρ": 10, "νοεμβρ": 11, "δεκεμβρ": 12}

# Λέξεις κλειδιά για αυτόματη κατηγορία (σε μορφή fold: πεζά, χωρίς τόνους)
CATEGORY_HINTS = [
    ("Στέγαση", ["ενοικ", "κοινοχρηστ"]),
    ("Λογαριασμοί", ["elphome", "δεη", "ρευμα", "νερο", "ευδαπ", "δευα", "αεριο", "vodnet",
                     "cosmote", "vodafone", "nova", "wind", "internet", "κινητο", "τηλεφων"]),
    ("Συνδρομές", ["sony", "playstation", "netflix", "spotify", "claude", "chatgpt", "disney",
                   "τηλεοραση", "box", "youtube", "apple", "google"]),
    ("Παιδιά και σχολείο", ["παιδικ", "αγγλικ", "σχολ", "φροντιστ", "βρεφονηπ"]),
    ("Αυτοκίνητο και καύσιμα", ["αμαξ", "αυτοκιν", "βενζιν", "καυσιμ", "κτεο", "leasing"]),
    ("Φόροι και ΕΦΚΑ", ["εφκα", "τελος", "φορο", "εφορ", "ενφια", "αααδε", "αααδ", "ααδε"]),
    ("Δάνεια και κάρτες", ["δανει", "καρτα", "δοση", "δοσει"]),
    ("Ασφάλειες", ["ασφαλ", "προμηθε"]),
    ("Υγεία", ["φαρμακ", "γιατρ", "οδοντ"]),
]
INCOME_HINTS = [("Μισθός", ["μισθ"])]


class ImportError_(ValueError):
    pass


@dataclass
class Row:
    name: str
    expected_cents: int
    paid_cents: int


@dataclass
class Month:
    key: str
    sheet: str
    incomes: list[Row] = field(default_factory=list)
    expenses: list[Row] = field(default_factory=list)


@dataclass
class Name:
    """Μια «πηγή» όπως εμφανίζεται σε όλους τους μήνες, με την πρόταση για το τι είναι."""

    kind: str  # expense | income
    name: str
    action: str  # recurring | teaching | skip
    category: str | None
    months: list[str] = field(default_factory=list)
    amounts: list[int] = field(default_factory=list)
    existing_id: int | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{fold(self.name)}"

    @property
    def last_amount(self) -> int:
        return self.amounts[-1] if self.amounts else 0

    @property
    def variable(self) -> bool:
        return len({a for a in self.amounts if a}) > 1


@dataclass
class Preview:
    months: list[Month]
    names: list[Name]
    skipped_sheets: list[str]


def decrypt(data: bytes, password: str | None) -> bytes:
    """Αν το αρχείο έχει κωδικό ανοίγματος, το ξεκλειδώνει στη μνήμη."""
    if not data.startswith(b"\xd0\xcf\x11\xe0"):  # όχι κρυπτογραφημένο (κανονικό zip)
        return data
    import msoffcrypto

    if not password:
        raise ImportError_("Το αρχείο έχει κωδικό. Γράψε τον κωδικό για να ανοίξει.")
    office = msoffcrypto.OfficeFile(io.BytesIO(data))
    out = io.BytesIO()
    try:
        office.load_key(password=password)
        office.decrypt(out)
    except Exception as exc:  # noqa: BLE001
        raise ImportError_("Λάθος κωδικός ή το αρχείο δεν ανοίγει.") from exc
    return out.getvalue()


def month_from_title(title: str) -> str | None:
    t = fold(title)
    year = re.search(r"(20\d\d)", t)
    if not year:
        return None
    for stem, m in MONTHS.items():
        if stem in t:
            return f"{year.group(1)}-{m:02d}"
    return None


def _cents(value) -> int:  # noqa: ANN001
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        return round(float(value) * 100)
    try:
        return hh.parse_cents(str(value))
    except hh.BudgetError:
        return 0


def _blocks(ws) -> list[tuple[str, int, int]]:  # noqa: ANN001
    """Βρίσκει τα μπλοκ «ΠΗΓΗ ...» στις πρώτες γραμμές: (είδος, γραμμή, στήλη)."""
    found = []
    for row in ws.iter_rows(min_row=1, max_row=6):
        for cell in row:
            v = fold(str(cell.value or ""))
            if "πηγη" in v:
                kind = "expense" if "εξοδ" in v else "income"
                found.append((kind, cell.row, cell.column))
    if len(found) == 2 and found[0][0] == found[1][0]:  # δύο ίδιες επικεφαλίδες: η 2η είναι έξοδα
        found[1] = ("expense", found[1][1], found[1][2])
    return found


def read_workbook(data: bytes, password: str | None = None) -> tuple[list[Month], list[str]]:
    from openpyxl import load_workbook

    data = decrypt(data, password)
    try:
        wb = load_workbook(io.BytesIO(data), data_only=True, read_only=False)
    except Exception as exc:  # noqa: BLE001
        raise ImportError_("Δεν είναι αρχείο Excel (.xlsx).") from exc
    months, skipped = [], []
    for ws in wb.worksheets:
        key = month_from_title(ws.title)
        blocks = _blocks(ws) if key else []
        if not key or not blocks:
            skipped.append(ws.title)
            continue
        m = Month(key, ws.title)
        for kind, header_row, col in blocks:
            for r in range(header_row + 1, ws.max_row + 1):
                name = ws.cell(r, col).value
                if name is None or not str(name).strip():
                    continue
                name = str(name).strip()
                if fold(name).startswith("συνολ"):
                    break
                expected = _cents(ws.cell(r, col + 1).value)
                paid = _cents(ws.cell(r, col + 2).value)
                if not expected and not paid:
                    continue
                (m.incomes if kind == "income" else m.expenses).append(Row(name, expected, paid))
        months.append(m)
    months.sort(key=lambda m: m.key)
    if not months:
        raise ImportError_("Δεν βρέθηκαν φύλλα μηνών (π.χ. «ΝΟΕΜΒΡΙΟΣ 2026») με στήλες ΠΗΓΗ.")
    return months, skipped


def _guess_category(name: str, kind: str) -> str | None:
    f = fold(name)
    for cat, words in (INCOME_HINTS if kind == "income" else CATEGORY_HINTS):
        if any(w in f for w in words):
            return cat
    return "Λοιπά έσοδα" if kind == "income" else "Λοιπά έξοδα"


def _teaching_words(s: Session) -> set[str]:
    """Ονόματα που αντιστοιχούν σε μαθήματα: μαθητές, τίτλοι ημερολογίου, οργανισμοί."""
    from app.modules.directory.models import ClassGroup, Organization, Student
    from app.modules.schedule.models import CalendarAlias

    words = {"κολλεγ", "κολεγ", "ιεκ", "ιεκ", "online", "college", "ιδιαιτερ",
             "μαθημα"}
    for st in s.scalars(select(Student)):
        words.add(fold(st.first_name))
        if st.calendar_title:
            words.add(fold(st.calendar_title))
    for o in s.scalars(select(Organization)):
        words.add(fold(o.name))
    for g in s.scalars(select(ClassGroup)):
        if g.calendar_title:
            words.add(fold(g.calendar_title))
    for a in s.scalars(select(CalendarAlias).where(CalendarAlias.ignore.is_(False))):
        words.add(fold(a.title_key))
    return {w for w in words if len(w) >= 3}


def preview(s: Session, data: bytes, password: str | None = None,
            only: list[str] | None = None) -> Preview:
    months, skipped = read_workbook(data, password)
    if only:
        months = [m for m in months if m.key in set(only)]
        if not months:
            raise ImportError_("Δεν επιλέχτηκε κανένας μήνας.")
    teaching = _teaching_words(s)
    existing = {(r.kind, fold(r.name)): r.id for r in s.scalars(
        select(RecurringItem).where(RecurringItem.archived_at.is_(None)))}
    names: dict[str, Name] = {}
    for m in months:
        for kind, rows in (("income", m.incomes), ("expense", m.expenses)):
            for row in rows:
                k = f"{kind}:{fold(row.name)}"
                if k not in names:
                    f = fold(row.name)
                    is_teaching = kind == "income" and (
                        f in teaching or any(w in f or f in w for w in teaching if len(f) >= 3))
                    if kind == "income" and any(w in f for w in ("μισθ",)):
                        is_teaching = False
                    names[k] = Name(kind, row.name, "teaching" if is_teaching else "recurring",
                                    None if is_teaching else _guess_category(row.name, kind),
                                    existing_id=existing.get((kind, f)))
                n = names[k]
                n.months.append(m.key)
                n.amounts.append(row.expected_cents or row.paid_cents)
    ordered = sorted(names.values(), key=lambda n: (n.kind != "income", n.action, fold(n.name)))
    return Preview(months, ordered, skipped)


@dataclass
class Result:
    created: int = 0
    reused: int = 0
    transactions: int = 0
    already: int = 0


def commit(s: Session, data: bytes, password: str | None, choices: dict[str, str],
           categories: dict[str, str] | None = None, only: list[str] | None = None) -> Result:
    """choices: κλειδί ονόματος -> recurring | teaching | skip, categories: κλειδί -> κατηγορία.
    only: μόνο αυτοί οι μήνες (ΕΕΕΕ-ΜΜ)."""
    pv = preview(s, data, password, only)
    categories = categories or {}
    cats = {c.name: c.id for c in hh.categories(s)}
    last_key = pv.months[-1].key
    res = Result()
    items: dict[str, RecurringItem] = {}
    for n in pv.names:
        action = choices.get(n.key, n.action)
        if action != "recurring":
            continue
        item = s.get(RecurringItem, n.existing_id) if n.existing_id else None
        if item is None:
            first_paid = min(n.months)
            item = RecurringItem(
                kind=n.kind, name=n.name[:120], amount_cents=n.last_amount,
                category_id=cats.get(categories.get(n.key) or n.category or ""), every_months=1,
                due_day=28 if n.kind == "expense" else 10, start_month=first_paid,
                end_month=None if n.months[-1] == last_key else n.months[-1],
                variable=int(n.variable), reliable=1, notes=IMPORT_NOTE)
            s.add(item)
            s.flush()
            res.created += 1
        else:
            if item.notes == IMPORT_NOTE and item.start_month < min(n.months):
                item.start_month = min(n.months)
            res.reused += 1
        items[n.key] = item
    # οι πληρωμές κάθε μήνα
    for m in pv.months:
        for kind, rows in (("income", m.incomes), ("expense", m.expenses)):
            for row in rows:
                item = items.get(f"{kind}:{fold(row.name)}")
                if item is None:
                    continue
                if kind == "income" and row.paid_cents < row.expected_cents:
                    item.reliable = 0  # έσοδο που δεν ήρθε ολόκληρο: «συνήθως αργεί»
                if not row.paid_cents:
                    continue
                ref = hashlib.sha256(f"xls|{m.key}|{kind}|{fold(row.name)}".encode()).hexdigest()
                if s.scalar(select(Transaction.id).where(Transaction.import_ref == ref)):
                    res.already += 1
                    continue
                on = max(fin.month_first(m.key), min(hh.due_date(item, m.key), date.today()))
                s.add(Transaction(kind=kind, amount_cents=row.paid_cents, on_date=on,
                                  category_id=item.category_id, recurring_id=item.id,
                                  period=m.key, description=item.name, import_ref=ref))
                res.transactions += 1
    s.flush()
    from app.core import audit

    audit.record(s, actor="user", action="budget.import", entity="recurring_item",
                 after={"created": res.created, "transactions": res.transactions})
    return res


IMPORT_NOTE = "Από το Excel"


@dataclass
class Imported:
    items: int
    transactions: int


def imported(s: Session) -> Imported:
    return Imported(
        s.query(RecurringItem).filter(RecurringItem.notes == IMPORT_NOTE,
                                      RecurringItem.archived_at.is_(None)).count(),
        s.query(Transaction).filter(Transaction.import_ref.is_not(None)).count())


def undo(s: Session) -> Imported:
    """Σβήνει ό,τι μπήκε από το Excel: τις πληρωμές και τα σταθερά που δημιούργησε.
    Σταθερό στο οποίο έχει γίνει και κανονική πληρωμή μέσα από την εφαρμογή δεν σβήνεται,
    αφαιρείται μόνο από τη λίστα."""
    txs = s.query(Transaction).filter(Transaction.import_ref.is_not(None)).all()
    n_tx = len(txs)
    for t in txs:
        s.delete(t)
    s.flush()
    n_items = 0
    for item in s.query(RecurringItem).filter(RecurringItem.notes == IMPORT_NOTE).all():
        used = s.query(Transaction).filter(Transaction.recurring_id == item.id).count()
        if used:
            from datetime import UTC, datetime

            item.archived_at = datetime.now(UTC)
        else:
            s.delete(item)
        n_items += 1
    s.flush()
    from app.core import audit

    audit.record(s, actor="user", action="budget.import_undo", entity="recurring_item",
                 before={"items": n_items, "transactions": n_tx})
    return Imported(n_items, n_tx)


def reset_all(s: Session) -> Imported:
    """Σβήνει ΟΛΑ τα προσωπικά οικονομικά (σταθερά και κινήσεις). Κρατά τις κατηγορίες.
    Τα οικονομικά των μαθημάτων δεν επηρεάζονται."""
    n_tx = s.query(Transaction).delete()
    n_items = s.query(RecurringItem).delete()
    s.flush()
    from app.core import audit

    audit.record(s, actor="user", action="budget.reset", entity="recurring_item",
                 before={"items": n_items, "transactions": n_tx})
    return Imported(n_items, n_tx)


def default_month(months: list[Month], today: date | None = None) -> str:
    """Ο τρέχων μήνας αν υπάρχει στο αρχείο, αλλιώς ο πιο πρόσφατος που δεν είναι μελλοντικός."""
    current = fin.month_key(today or date.today())
    keys = [m.key for m in months]
    if current in keys:
        return current
    past = [k for k in keys if k <= current]
    return past[-1] if past else keys[0]


def category_names(s: Session) -> list[str]:
    return [c.name for c in s.scalars(select(BudgetCategory))]
