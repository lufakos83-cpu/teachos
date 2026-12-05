"""Προσωπικά οικονομικά: ο μήνας, οι λογαριασμοί, η Μισθός, και πόσα μαθήματα χρειάζομαι."""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.money import format_eur
from app.modules.finance import service as fin
from app.modules.household.models import (
    FREQUENCIES,
    BudgetCategory,
    RecurringItem,
    RecurringOverride,
    Transaction,
)
from app.modules.schedule import service as sch

DEFAULT_CATEGORIES = [
    ("Στέγαση", "expense", "#5b5bd6"), ("Λογαριασμοί", "expense", "#3b82f6"),
    ("Σούπερ μάρκετ", "expense", "#10b981"), ("Παιδιά και σχολείο", "expense", "#f59e0b"),
    ("Δάνεια και κάρτες", "expense", "#ef4444"), ("Ασφάλειες", "expense", "#8b5cf6"),
    ("Αυτοκίνητο και καύσιμα", "expense", "#0ea5e9"), ("Υγεία", "expense", "#ec4899"),
    ("Συνδρομές", "expense", "#14b8a6"), ("Φόροι και ΕΦΚΑ", "expense", "#64748b"),
    ("Έξοδοι και διασκέδαση", "expense", "#f97316"), ("Λοιπά έξοδα", "expense", "#94a3b8"),
    ("Μισθός", "income", "#16a34a"), ("Λοιπά έσοδα", "income", "#22c55e"),
]
SAVINGS_KEY = "budget.savings_target_cents"
LATE_GRACE_DAYS = 3


class BudgetError(ValueError):
    pass


def _today() -> date:
    return sch.local(sch.utc_now()).date()


def parse_cents(text: str | None) -> int:
    raw = (text or "").strip().replace("€", "").replace(" ", "")
    if not raw:
        raise BudgetError("Γράψε ποσό")
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    try:
        value = round(float(raw) * 100)
    except ValueError as exc:
        raise BudgetError(f"Μη έγκυρο ποσό: {text}") from exc
    if value < 0:
        raise BudgetError("Το ποσό δεν μπορεί να είναι αρνητικό")
    return value


# ---------------- Κατηγορίες ----------------

def ensure_categories(s: Session) -> None:
    if s.scalar(select(func.count(BudgetCategory.id))):
        return
    for pos, (name, kind, color) in enumerate(DEFAULT_CATEGORIES):
        s.add(BudgetCategory(name=name, kind=kind, color=color, position=pos))
    s.flush()


def categories(s: Session, kind: str | None = None) -> list[BudgetCategory]:
    ensure_categories(s)
    q = select(BudgetCategory).where(BudgetCategory.archived_at.is_(None))
    if kind:
        q = q.where(BudgetCategory.kind == kind)
    return list(s.scalars(q.order_by(BudgetCategory.position, BudgetCategory.name)))


def add_category(s: Session, name: str, kind: str = "expense") -> BudgetCategory:
    name = name.strip()[:80]
    if not name:
        raise BudgetError("Γράψε όνομα κατηγορίας")
    existing = s.scalar(select(BudgetCategory).where(BudgetCategory.name == name))
    if existing:
        existing.archived_at = None
        return existing
    pos = (s.scalar(select(func.max(BudgetCategory.position))) or 0) + 1
    cat = BudgetCategory(name=name, kind="income" if kind == "income" else "expense",
                         position=pos)
    s.add(cat)
    s.flush()
    return cat


# ---------------- Σταθερά ----------------

def months_due(item: RecurringItem, key: str) -> bool:
    """Αν το σταθερό «πέφτει» στον μήνα key."""
    if item.archived_at is not None or key < item.start_month:
        return False
    if item.end_month and key > item.end_month:
        return False
    a = fin.month_first(item.start_month)
    b = fin.month_first(key)
    diff = (b.year - a.year) * 12 + b.month - a.month
    return diff % max(1, item.every_months) == 0


def due_date(item: RecurringItem, key: str) -> date:
    first = fin.month_first(key)
    last_day = calendar.monthrange(first.year, first.month)[1]
    return first.replace(day=min(item.due_day, last_day))


def save_recurring(s: Session, item_id: int | None, *, kind: str, name: str, amount: str,
                   category_id: int | None, every_months: int, due_day: int, start_month: str,
                   end_month: str | None = None, variable: bool = False, reliable: bool = True,
                   notes: str | None = None) -> RecurringItem:
    if kind not in ("expense", "income"):
        raise BudgetError("Έξοδο ή έσοδο")
    if not name.strip():
        raise BudgetError("Γράψε όνομα")
    if every_months not in FREQUENCIES:
        raise BudgetError("Μη έγκυρη συχνότητα")
    if not 1 <= due_day <= 31:
        raise BudgetError("Η ημέρα είναι από 1 έως 31")
    fin.month_first(start_month)
    item = s.get(RecurringItem, item_id) if item_id else RecurringItem(kind=kind)
    if item is None:
        raise BudgetError("Δεν βρέθηκε")
    item.kind, item.name = kind, name.strip()[:120]
    item.amount_cents = parse_cents(amount)
    item.category_id = category_id
    item.every_months, item.due_day = every_months, due_day
    item.start_month, item.end_month = start_month, (end_month or None)
    item.variable, item.reliable = int(variable), int(reliable)
    item.notes = (notes or "").strip() or None
    s.add(item)
    s.flush()
    audit.record(s, actor="user", action="budget.recurring", entity="recurring_item",
                 entity_id=item.id, after={"name": item.name, "amount_cents": item.amount_cents})
    return item


def recurring(s: Session, kind: str | None = None) -> list[RecurringItem]:
    q = select(RecurringItem).where(RecurringItem.archived_at.is_(None))
    if kind:
        q = q.where(RecurringItem.kind == kind)
    return list(s.scalars(q.order_by(RecurringItem.kind, RecurringItem.due_day,
                                     RecurringItem.name)))


def archive_recurring(s: Session, item_id: int) -> None:
    item = s.get(RecurringItem, item_id)
    if item is None:
        raise BudgetError("Δεν βρέθηκε")
    item.archived_at = datetime.now(UTC)
    audit.record(s, actor="user", action="budget.recurring_archive", entity="recurring_item",
                 entity_id=item.id)


# ---------------- Κινήσεις ----------------

def add_transaction(s: Session, *, kind: str, amount: str | int, on_date: date | None = None,
                    category_id: int | None = None, recurring_id: int | None = None,
                    period: str | None = None, description: str | None = None,
                    import_ref: str | None = None) -> Transaction:
    cents = amount if isinstance(amount, int) else parse_cents(amount)
    if cents <= 0:
        raise BudgetError("Το ποσό πρέπει να είναι πάνω από μηδέν")
    if recurring_id:
        item = s.get(RecurringItem, recurring_id)
        if item is None:
            raise BudgetError("Δεν βρέθηκε το σταθερό")
        kind = item.kind
        category_id = category_id or item.category_id
        description = description or item.name
    tx = Transaction(kind=kind, amount_cents=cents, on_date=on_date or _today(),
                     category_id=category_id, recurring_id=recurring_id, period=period,
                     description=(description or "").strip()[:255] or None,
                     import_ref=import_ref)
    s.add(tx)
    s.flush()
    audit.record(s, actor="user", action="budget.tx", entity="budget_transaction",
                 entity_id=tx.id, after={"kind": kind, "amount_cents": cents})
    return tx


def void_transaction(s: Session, tx_id: int) -> Transaction:
    tx = s.get(Transaction, tx_id)
    if tx is None:
        raise BudgetError("Δεν βρέθηκε")
    tx.voided_at = datetime.now(UTC)
    audit.record(s, actor="user", action="budget.tx_void", entity="budget_transaction",
                 entity_id=tx.id, before={"amount_cents": tx.amount_cents})
    return tx


def transactions(s: Session, first: date, last: date, kind: str | None = None) -> list[Transaction]:
    q = select(Transaction).where(Transaction.voided_at.is_(None), Transaction.on_date >= first,
                                  Transaction.on_date <= last)
    if kind:
        q = q.where(Transaction.kind == kind)
    return list(s.scalars(q.order_by(Transaction.on_date.desc(), Transaction.id.desc())))


def overrides_for(s: Session, key: str) -> dict[int, int]:
    return {o.recurring_id: o.amount_cents for o in s.scalars(
        select(RecurringOverride).where(RecurringOverride.period == key))}


def make_line(s: Session, item: RecurringItem, key: str, today: date,
              overrides: dict[int, int] | None = None) -> Line:
    ov = overrides if overrides is not None else overrides_for(s, key)
    return Line(item, key, due_date(item, key), paid_for(s, item.id, key), today,
                ov.get(item.id))


def paid_for(s: Session, item_id: int, key: str) -> int:
    return s.scalar(select(func.coalesce(func.sum(Transaction.amount_cents), 0)).where(
        Transaction.recurring_id == item_id, Transaction.period == key,
        Transaction.voided_at.is_(None))) or 0


# ---------------- Μαθήματα σε ταμειακή βάση ----------------

@dataclass
class TeachingRow:
    name: str
    url: str
    expected_cents: int = 0
    paid_cents: int = 0
    note: str | None = None
    org: bool = False
    ref: str = ""  # «o:5» ή «s:12», για τη σελίδα λεπτομερειών


def _lessons_value(s: Session, agreement_ids: list[int], key: str) -> int:
    if not agreement_ids:
        return 0
    return sum(sch.lesson_value_cents(ln) for ln in sch.lessons_between(
        s, fin.month_first(key), fin.month_last(key))
        if ln.agreement_id in agreement_ids and ln.status != "cancelled")


def teaching_cash(s: Session, key: str, today: date | None = None) -> list[TeachingRow]:
    """Τα έσοδα από μαθήματα στον μήνα που ΠΛΗΡΩΝΟΝΤΑΙ (όπως στο εξοδολόγιο).

    - Οργανισμοί (πληρωμή τον επόμενο μήνα): ο μήνας δείχνει τα μαθήματα του προηγούμενου.
    - Ανά μάθημα: τα μαθήματα του ίδιου μήνα.
    - Προπληρωμή κύκλου: οι πληρωμές του μήνα, και για τον τρέχοντα μήνα ο κύκλος που λήγει.
    - «Πληρωμή»: ό,τι πληρώθηκε μέσα στον μήνα.
    """
    today = today or _today()
    current = fin.month_key(today)
    rows: dict[tuple[str, int], TeachingRow] = {}
    for org in fin.organizations(s):
        ags = fin.org_agreements(s, org)
        if not ags:
            continue
        arrears = [a.id for a in ags if a.pay_model == "monthly_arrears"]
        same = [a.id for a in ags if a.pay_model != "monthly_arrears"]
        exp = _lessons_value(s, arrears, fin.add_months(key, -1)) + _lessons_value(s, same, key)
        prev = fin.add_months(key, -1)
        rows[("o", org.id)] = TeachingRow(org.name, "/finance", exp,
                                          note=f"μαθήματα {fin.month_label(prev).lower()}"
                                          if arrears else None, org=True)
    now = sch.utc_now()
    for ag in fin.student_agreements(s):
        st = ag.student
        row = TeachingRow(st.first_name, f"/students/{st.id}")
        if ag.pay_model == "prepaid_cycle":
            if key == current:
                bal = fin.student_balance(s, ag, now)
                nl = bal.next_lesson
                if bal.payment_due and nl is not None and \
                        fin.month_key(sch.local(nl.start_at).date()) == key:
                    row.expected_cents += bal.due_amount_cents
                    row.note = "νέος κύκλος"
            elif key > current:
                row.expected_cents = _lessons_value(s, [ag.id], key)
                row.note = "εκτίμηση"
        else:
            row.expected_cents = _lessons_value(s, [ag.id], key)
        k = ("s", st.id)
        if k in rows:
            rows[k].expected_cents += row.expected_cents
        else:
            rows[k] = row
    for p in fin.payments_in_month(s, key):
        if p.voided_at is not None:
            continue
        if p.organization_id:
            k = ("o", p.organization_id)
            if k not in rows:
                rows[k] = TeachingRow(p.organization.name, "/finance", org=True)
        elif p.student_id:
            k = ("s", p.student_id)
            if k not in rows:
                rows[k] = TeachingRow(p.student.first_name, f"/students/{p.student_id}")
        else:
            continue
        rows[k].paid_cents += p.amount_cents
    for (kind, ident), r in rows.items():
        r.expected_cents = max(r.expected_cents, r.paid_cents)  # ό,τι πληρώθηκε πάνω
        r.ref = f"{kind}:{ident}"
    out = [r for r in rows.values() if r.expected_cents or r.paid_cents]
    return sorted(out, key=lambda r: (not r.org, r.name))


# ---------------- Ο μήνας ----------------

@dataclass
class Line:
    item: RecurringItem
    key: str
    due: date
    paid_cents: int
    today: date
    override_cents: int | None = None

    @property
    def expected_cents(self) -> int:
        return self.item.amount_cents if self.override_cents is None else self.override_cents

    @property
    def not_applicable(self) -> bool:
        return self.expected_cents == 0 and self.paid_cents == 0

    @property
    def remaining_cents(self) -> int:
        return max(0, self.expected_cents - self.paid_cents)

    @property
    def done(self) -> bool:
        if self.not_applicable:
            return True
        if self.override_cents is not None:  # ορίστηκε ποσό για τον μήνα: μετράει ακριβώς
            return self.remaining_cents == 0
        return self.paid_cents > 0 and (self.item.variable or self.remaining_cents == 0)

    @property
    def late(self) -> bool:
        return not self.done and self.today > self.due + timedelta(days=LATE_GRACE_DAYS
                                                                    if self.item.kind == "income"
                                                                    else 0)

    @property
    def status(self) -> str:
        if self.not_applicable:
            return "na"
        if self.done:
            return "done"
        if self.paid_cents:
            return "partial"
        if self.late:
            return "late"
        if self.due <= self.today + timedelta(days=3):
            return "soon"
        return "open"

    @property
    def status_label(self) -> str:
        income = self.item.kind == "income"
        return {"na": "Δεν ισχύει", "done": "Μπήκε" if income else "Πληρώθηκε",
                "partial": f"Μερικώς ({format_eur(self.paid_cents)})",
                "late": "Καθυστερεί" if income else "Ληξιπρόθεσμο",
                "soon": "Σύντομα", "open": "Αναμένεται" if income else "Ανοιχτό"}[self.status]


@dataclass
class Arrears:
    item: RecurringItem
    lines: list[Line] = field(default_factory=list)

    @property
    def total_cents(self) -> int:
        return sum(ln.remaining_cents for ln in self.lines)


@dataclass
class MonthPlan:
    key: str
    today: date
    bills: list[Line]
    incomes: list[Line]
    extra_expenses: list[Transaction]
    extra_incomes: list[Transaction]
    teaching_earned_cents: int
    teaching_expected_cents: int
    variable_avg_cents: int
    savings_target_cents: int
    hourly_cents: int
    arrears: list[Arrears]

    @property
    def label(self) -> str:
        return fin.month_label(self.key)

    @property
    def bills_total(self) -> int:
        return sum(max(ln.expected_cents, ln.paid_cents) for ln in self.bills)

    @property
    def bills_open(self) -> int:
        return sum(ln.remaining_cents for ln in self.bills if not ln.done)

    @property
    def spent_extra(self) -> int:
        return sum(t.amount_cents for t in self.extra_expenses)

    @property
    def spent_total(self) -> int:
        return sum(ln.paid_cents for ln in self.bills) + self.spent_extra

    @property
    def variable_expected(self) -> int:
        """Τα μη σταθερά του μήνα: όσα ξοδεύτηκαν ή ο μέσος όρος, ό,τι είναι μεγαλύτερο."""
        return max(self.spent_extra, self.variable_avg_cents)

    @property
    def needed_cents(self) -> int:
        return self.bills_total + self.variable_expected + self.savings_target_cents

    @property
    def sure_income_cents(self) -> int:
        """Σίγουρα έσοδα: σταθερά αξιόπιστα, όσα έχουν ήδη μπει, και τα μαθήματα του μήνα."""
        fixed = sum(max(ln.expected_cents, ln.paid_cents) if ln.item.reliable else ln.paid_cents
                    for ln in self.incomes)
        extra = sum(t.amount_cents for t in self.extra_incomes)
        return fixed + extra + self.teaching_expected_cents

    @property
    def uncertain_income_cents(self) -> int:
        return sum(ln.remaining_cents for ln in self.incomes if not ln.item.reliable)

    @property
    def gap_cents(self) -> int:
        return self.needed_cents - self.sure_income_cents

    @property
    def hours_needed(self) -> float:
        if self.gap_cents <= 0 or not self.hourly_cents:
            return 0.0
        return self.gap_cents / self.hourly_cents


def hourly_rate_cents(s: Session, today: date) -> int:
    """Μέση αμοιβή ανά ώρα στα ιδιαίτερα των τελευταίων 90 ημερών."""
    lessons = sch.lessons_between(s, today - timedelta(days=90), today)
    value = minutes = 0
    for ln in lessons:
        if ln.status == "cancelled" or ln.student_id is None:
            continue
        value += sch.lesson_value_cents(ln)
        minutes += sch.teaching_minutes(ln)
    return round(value * 60 / minutes) if minutes else 0


def _variable_avg(s: Session, key: str) -> int:
    first = fin.month_first(fin.add_months(key, -3))
    last = fin.month_first(key) - timedelta(days=1)
    total = s.scalar(select(func.coalesce(func.sum(Transaction.amount_cents), 0)).where(
        Transaction.kind == "expense", Transaction.recurring_id.is_(None),
        Transaction.voided_at.is_(None), Transaction.on_date >= first,
        Transaction.on_date <= last)) or 0
    return round(total / 3)


def arrears(s: Session, today: date, months_back: int = 12) -> list[Arrears]:
    """Σταθερά έσοδα που δεν έχουν μπει για προηγούμενους μήνες (π.χ. Μισθός)."""
    out = []
    current = fin.month_key(today)
    for item in recurring(s, "income"):
        a = Arrears(item)
        for i in range(months_back, -1, -1):
            key = fin.add_months(current, -i)
            if not months_due(item, key):
                continue
            ln = make_line(s, item, key, today)
            if ln.late or ln.status == "partial" and ln.due < today:
                a.lines.append(ln)
        if a.lines:
            out.append(a)
    return out


def month_plan(s: Session, key: str | None = None, today: date | None = None) -> MonthPlan:
    today = today or _today()
    key = key or fin.month_key(today)
    first, last = fin.month_first(key), fin.month_last(key)
    bills, incomes = [], []
    ov = overrides_for(s, key)
    for item in recurring(s):
        if months_due(item, key):
            ln = make_line(s, item, key, today, ov)
            (bills if item.kind == "expense" else incomes).append(ln)
    bills.sort(key=lambda ln: (ln.done, ln.due))
    incomes.sort(key=lambda ln: (ln.done, ln.due))
    txs = transactions(s, first, last)
    cash = teaching_cash(s, key, today)
    expected = sum(r.expected_cents for r in cash)
    earned = sum(r.paid_cents for r in cash)
    return MonthPlan(
        key=key, today=today, bills=bills, incomes=incomes,
        extra_expenses=[t for t in txs if t.kind == "expense" and t.recurring_id is None],
        extra_incomes=[t for t in txs if t.kind == "income" and t.recurring_id is None],
        teaching_earned_cents=earned, teaching_expected_cents=expected,
        variable_avg_cents=_variable_avg(s, key),
        savings_target_cents=int(sch.get_setting(s, SAVINGS_KEY, "0") or 0),
        hourly_cents=hourly_rate_cents(s, today), arrears=arrears(s, today))


def by_category(plan: MonthPlan) -> list[tuple[str, str, int]]:
    """Έξοδα του μήνα ανά κατηγορία (όνομα, χρώμα, ποσό), για το γράφημα."""
    totals: dict[tuple[str, str], int] = {}
    for ln in plan.bills:
        if ln.paid_cents:
            c = ln.item.category
            k = (c.name, c.color) if c else ("Χωρίς κατηγορία", "#94a3b8")
            totals[k] = totals.get(k, 0) + ln.paid_cents
    for t in plan.extra_expenses:
        c = t.category
        k = (c.name, c.color) if c else ("Χωρίς κατηγορία", "#94a3b8")
        totals[k] = totals.get(k, 0) + t.amount_cents
    return sorted(((n, col, v) for (n, col), v in totals.items()), key=lambda x: -x[2])


def set_savings_target(s: Session, amount: str) -> None:
    sch.set_setting(s, SAVINGS_KEY, str(parse_cents(amount) if amount.strip() else 0))


# ---------------- Πίνακας μήνα (στη λογική του Excel) ----------------

@dataclass
class SheetRow:
    name: str
    expected_cents: int
    paid_cents: int
    note: str | None = None
    url: str | None = None


@dataclass
class Sheet:
    key: str
    incomes: list[SheetRow]
    expenses: list[SheetRow]

    @property
    def label(self) -> str:
        return fin.month_label(self.key)

    @property
    def income_expected(self) -> int:
        return sum(r.expected_cents for r in self.incomes)

    @property
    def income_paid(self) -> int:
        return sum(r.paid_cents for r in self.incomes)

    @property
    def expense_expected(self) -> int:
        return sum(r.expected_cents for r in self.expenses)

    @property
    def expense_paid(self) -> int:
        return sum(r.paid_cents for r in self.expenses)

    @property
    def current(self) -> int:
        """ΤΡΕΧΩΝ: όσα μπήκαν μείον όσα πληρώθηκαν."""
        return self.income_paid - self.expense_paid

    @property
    def difference(self) -> int:
        """ΔΙΑΦΟΡΑ: αναμενόμενα έσοδα μείον αναμενόμενα έξοδα."""
        return self.income_expected - self.expense_expected


CLAUDE_KEY = "connector.household"


def claude_can_read(s: Session) -> bool:
    """Αν ο χρήστης επέτρεψε στο Claude να βλέπει τα προσωπικά οικονομικά."""
    return (sch.get_setting(s, CLAUDE_KEY) or "0") == "1"


def month_sheet(s: Session, key: str, today: date | None = None) -> Sheet:
    today = today or _today()
    teaching = [SheetRow(r.name, r.expected_cents, r.paid_cents, r.note,
                         f"/budget/teach/{r.ref.replace(':', '/')}/{key}")
                for r in teaching_cash(s, key, today)]
    plan = month_plan(s, key, today)
    incomes = [SheetRow(ln.item.name, ln.expected_cents, ln.paid_cents,
                        "δεν ισχύει" if ln.not_applicable else
                        (None if ln.item.reliable else "συνήθως αργεί"),
                        f"/budget/line/{ln.item.id}/{key}")
               for ln in plan.incomes]
    incomes += teaching
    extra_in: dict[tuple[str, int], int] = {}
    for t in plan.extra_incomes:
        k = (t.category.name if t.category else "Λοιπά έσοδα", t.category_id or 0)
        extra_in[k] = extra_in.get(k, 0) + t.amount_cents
    incomes += [SheetRow(n, v, v, "έκτακτα", f"/budget/extra/income/{cid}/{key}")
                for (n, cid), v in extra_in.items()]
    expenses = [SheetRow(ln.item.name, max(ln.expected_cents, ln.paid_cents) if ln.done
                         else ln.expected_cents, ln.paid_cents,
                         "δεν ισχύει" if ln.not_applicable else
                         ("περίπου" if ln.item.variable and not ln.done
                          and ln.override_cents is None else None),
                         f"/budget/line/{ln.item.id}/{key}")
                for ln in sorted(plan.bills, key=lambda ln: ln.due)]
    extra_out: dict[tuple[str, int], int] = {}
    for t in plan.extra_expenses:
        k = (t.category.name if t.category else "Λοιπά έξοδα", t.category_id or 0)
        extra_out[k] = extra_out.get(k, 0) + t.amount_cents
    expenses += [SheetRow(n, v, v, "έκτακτα", f"/budget/extra/expense/{cid}/{key}")
                 for (n, cid), v in sorted(extra_out.items())]
    return Sheet(key, incomes, expenses)



# ---------------- Ρύθμιση γραμμής μήνα ----------------

def set_month_amount(s: Session, item_id: int, key: str, amount_cents: int | None,
                     also_future: bool = False) -> None:
    """Αλλάζει το αναμενόμενο ποσό για τον μήνα. None: ξανά το προεπιλεγμένο.
    also_future: γίνεται το νέο προεπιλεγμένο από αυτόν τον μήνα και μετά (οι παλιότεροι
    μήνες κρατούν το ποσό που είχαν)."""
    item = s.get(RecurringItem, item_id)
    if item is None:
        raise BudgetError("Δεν βρέθηκε")
    fin.month_first(key)
    current = s.scalar(select(RecurringOverride).where(
        RecurringOverride.recurring_id == item_id, RecurringOverride.period == key))
    if also_future and amount_cents is not None:
        k = item.start_month
        while k < key:
            if months_due(item, k) and s.scalar(select(RecurringOverride.id).where(
                    RecurringOverride.recurring_id == item_id,
                    RecurringOverride.period == k)) is None:
                s.add(RecurringOverride(recurring_id=item_id, period=k,
                                        amount_cents=item.amount_cents))
            k = fin.add_months(k, 1)
        item.amount_cents = amount_cents
        for o in s.scalars(select(RecurringOverride).where(
                RecurringOverride.recurring_id == item_id, RecurringOverride.period >= key)):
            s.delete(o)
    elif amount_cents is None:
        if current is not None:
            s.delete(current)
    elif current is None:
        s.add(RecurringOverride(recurring_id=item_id, period=key, amount_cents=amount_cents))
    else:
        current.amount_cents = amount_cents
    s.flush()
    audit.record(s, actor="user", action="budget.month_amount", entity="recurring_item",
                 entity_id=item_id, after={"period": key, "amount_cents": amount_cents,
                                           "also_future": also_future})


def line_payments(s: Session, item_id: int, key: str) -> list[Transaction]:
    return list(s.scalars(select(Transaction).where(
        Transaction.recurring_id == item_id, Transaction.period == key,
        Transaction.voided_at.is_(None)).order_by(Transaction.on_date, Transaction.id)))


def update_transaction(s: Session, tx_id: int, amount: str, on_date: date | None,
                       description: str | None = None) -> Transaction:
    tx = s.get(Transaction, tx_id)
    if tx is None or tx.voided_at is not None:
        raise BudgetError("Δεν βρέθηκε")
    before = {"amount_cents": tx.amount_cents, "on_date": str(tx.on_date)}
    cents = parse_cents(amount)
    if cents <= 0:
        raise BudgetError("Το ποσό πρέπει να είναι πάνω από μηδέν")
    tx.amount_cents = cents
    if on_date:
        tx.on_date = on_date
    if description is not None:
        tx.description = description.strip()[:255] or None
    audit.record(s, actor="user", action="budget.tx_edit", entity="budget_transaction",
                 entity_id=tx.id, before=before, after={"amount_cents": cents})
    return tx


def extra_transactions(s: Session, kind: str, category_id: int | None, key: str) -> list[Transaction]:
    q = select(Transaction).where(
        Transaction.kind == kind, Transaction.recurring_id.is_(None),
        Transaction.voided_at.is_(None), Transaction.on_date >= fin.month_first(key),
        Transaction.on_date <= fin.month_last(key))
    q = q.where(Transaction.category_id.is_(None) if category_id is None
                else Transaction.category_id == category_id)
    return list(s.scalars(q.order_by(Transaction.on_date, Transaction.id)))
