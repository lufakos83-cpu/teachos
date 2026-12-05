"""Οικονομικά: υπόλοιπα, οφειλές, έσοδα.

Κανόνες:
- Προπληρωμή κύκλου: ο κύκλος μετριέται σε ώρες που έγιναν, όχι σε ημερολογιακούς
  μήνες. Ο μαθητής πληρώνει στο πρώτο μάθημα του νέου κύκλου. Το υπόλοιπο
  κρατιέται σε λεπτά: πληρωμένα λεπτά μείον λεπτά μαθημάτων που έγιναν.
- Ανά μάθημα (Λέανδρος): κάθε μάθημα που έγινε χρεώνεται, οι πληρωμές αφαιρούνται.
- Μηνιαία εκκαθάριση (ΙΕΚ, College, Online): τα μαθήματα του μήνα πληρώνονται
  στο παράθυρο ημερών του επόμενου μήνα (π.χ. 8 έως 10).
- Ακυρωμένο μάθημα δεν χρεώνεται ποτέ.
- Πριν από την ημερομηνία έναρξης (αρχικό υπόλοιπο) τίποτα δεν μετράει, ώστε να μη
  φαίνονται ψεύτικα χρέη από μαθήματα που έχουν ήδη πληρωθεί.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import ClassVar

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai.tools import tool
from app.core import audit
from app.core.money import apply_discount, charge_for_minutes, format_eur
from app.modules.agreements.models import Agreement
from app.modules.agreements.service import current_rate
from app.modules.directory.models import ClassGroup, Organization, Student
from app.modules.directory.service import ValidationError
from app.modules.finance.models import PAYMENT_KINDS, PAYMENT_METHODS, FinanceStart, Payment
from app.modules.schedule import service as sch
from app.modules.schedule.models import Lesson

MONTHS = ["Ιανουάριος", "Φεβρουάριος", "Μάρτιος", "Απρίλιος", "Μάιος", "Ιούνιος",
          "Ιούλιος", "Αύγουστος", "Σεπτέμβριος", "Οκτώβριος", "Νοέμβριος", "Δεκέμβριος"]


# ---------- Μήνες ----------

def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def month_first(key: str) -> date:
    y, m = (int(x) for x in key.split("-"))
    return date(y, m, 1)


def month_last(key: str) -> date:
    first = month_first(key)
    return date(first.year, first.month, calendar.monthrange(first.year, first.month)[1])


def add_months(key: str, n: int) -> str:
    first = month_first(key)
    idx = first.year * 12 + first.month - 1 + n
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def month_label(key: str) -> str:
    first = month_first(key)
    return f"{MONTHS[first.month - 1]} {first.year}"


def months_between(a: str, b: str) -> list[str]:
    out, k = [], a
    while k <= b:
        out.append(k)
        k = add_months(k, 1)
    return out


def _clamp_day(key: str, day: int) -> date:
    first = month_first(key)
    return date(first.year, first.month, min(day, calendar.monthrange(first.year,
                                                                       first.month)[1]))


# ---------- Αρχικό υπόλοιπο ----------

def get_start(s: Session, *, agreement_id: int | None = None,
              organization_id: int | None = None) -> FinanceStart | None:
    if agreement_id is not None:
        return s.scalar(select(FinanceStart).where(FinanceStart.agreement_id == agreement_id))
    return s.scalar(select(FinanceStart).where(FinanceStart.organization_id == organization_id))


def set_start(s: Session, *, agreement_id: int | None = None,
              organization_id: int | None = None, from_date: date,
              opening_minutes: int = 0, opening_cents: int = 0,
              notes: str | None = None) -> FinanceStart:
    if (agreement_id is None) == (organization_id is None):
        raise ValidationError("Αρχικό υπόλοιπο για συμφωνία ή οργανισμό")
    row = get_start(s, agreement_id=agreement_id, organization_id=organization_id)
    before = None
    if row is None:
        row = FinanceStart(agreement_id=agreement_id, organization_id=organization_id,
                           from_date=from_date)
        s.add(row)
    else:
        before = {"from_date": row.from_date, "opening_minutes": row.opening_minutes,
                  "opening_cents": row.opening_cents}
    row.from_date, row.opening_minutes, row.opening_cents = from_date, opening_minutes, \
        opening_cents
    row.notes = notes
    s.flush()
    audit.record(s, actor="user", action="finance.set_start", entity="finance_start",
                 entity_id=row.id, before=before,
                 after={"agreement_id": agreement_id, "organization_id": organization_id,
                        "from_date": from_date, "opening_minutes": opening_minutes,
                        "opening_cents": opening_cents})
    return row


def _from_utc(d: date) -> datetime:
    start, _ = sch.local_day_bounds(d)
    return start


def _done_lessons(s: Session, agreement_ids: list[int], since: date,
                  until: date | None = None) -> list[Lesson]:
    if not agreement_ids:
        return []
    q = select(Lesson).where(Lesson.agreement_id.in_(agreement_ids), Lesson.status == "done",
                             Lesson.start_at >= _from_utc(since))
    if until is not None:
        _, end = sch.local_day_bounds(until)
        q = q.where(Lesson.start_at < end)
    return list(s.scalars(q.order_by(Lesson.start_at)))


def _payments(s: Session, **where) -> list[Payment]:  # noqa: ANN003
    q = select(Payment).where(Payment.voided_at.is_(None))
    for key, value in where.items():
        q = q.where(getattr(Payment, key) == value)
    return list(s.scalars(q.order_by(Payment.paid_on, Payment.id)))


# ---------- Κατάσταση μαθητή ----------

@dataclass
class StudentBalance:
    agreement: Agreement
    start: FinanceStart | None
    mode: str  # prepaid | per_lesson
    next_lesson: Lesson | None = None
    # προπληρωμή
    cycle_minutes: int | None = None
    cycle_price_cents: int | None = None
    bought_minutes: int = 0
    used_minutes: int = 0
    # ανά μάθημα
    charged_cents: int = 0
    paid_cents: int = 0
    owed_cents: int = 0
    payments: list[Payment] = field(default_factory=list)

    @property
    def remaining_minutes(self) -> int:
        return self.bought_minutes - self.used_minutes

    @property
    def needs_start(self) -> bool:
        return self.start is None

    @property
    def payment_due(self) -> bool:
        """Πρέπει να πληρώσει στο επόμενο μάθημα (ή ήδη χρωστάει)."""
        if self.start is None:
            return False
        if self.mode == "prepaid":
            need = self.next_lesson.minutes if self.next_lesson else 1
            return self.remaining_minutes < need
        return self.owed_cents > 0

    @property
    def due_amount_cents(self) -> int:
        if self.mode == "prepaid":
            return self.cycle_price_cents or 0
        return self.owed_cents

    @property
    def summary(self) -> str:
        if self.start is None:
            return "Χρειάζεται αρχικό υπόλοιπο"
        if self.mode == "prepaid":
            rem = self.remaining_minutes
            if rem <= 0:
                extra = f" (έχει κάνει {_hours(-rem)} ώρες χωρίς πληρωμή)" if rem < 0 else ""
                return f"Νέος κύκλος: {format_eur(self.cycle_price_cents or 0)}{extra}"
            return f"Έχουν μείνει {_hours(rem)} από τις {_hours(self.cycle_minutes or 0)} ώρες"
        if self.owed_cents > 0:
            return f"Χρωστάει {format_eur(self.owed_cents)}"
        if self.owed_cents < 0:
            return f"Έχει προκαταβάλει {format_eur(-self.owed_cents)}"
        return "Εξοφλημένος"


def _hours(minutes: int) -> str:
    h = minutes / 60
    return f"{h:.0f}" if h == int(h) else f"{h:.1f}".replace(".", ",")


def _next_lesson(s: Session, ag: Agreement, now: datetime) -> Lesson | None:
    return s.scalar(select(Lesson).where(Lesson.agreement_id == ag.id,
                                         Lesson.status == "scheduled",
                                         Lesson.end_at > now).order_by(Lesson.start_at))


def cycle_price_cents(ag: Agreement, today: date | None = None) -> int | None:
    if not ag.cycle_minutes:
        return None
    rate = current_rate(ag, today or date.today())
    if rate is None:
        return None
    return apply_discount(charge_for_minutes(rate, ag.unit_minutes, ag.cycle_minutes),
                          ag.discount_pct)


def student_balance(s: Session, ag: Agreement, now: datetime | None = None) -> StudentBalance:
    now = now or sch.utc_now()
    start = get_start(s, agreement_id=ag.id)
    mode = "prepaid" if ag.pay_model == "prepaid_cycle" else "per_lesson"
    out = StudentBalance(agreement=ag, start=start, mode=mode,
                         next_lesson=_next_lesson(s, ag, now))
    out.payments = _payments(s, agreement_id=ag.id)
    if mode == "prepaid":
        out.cycle_minutes = ag.cycle_minutes
        out.cycle_price_cents = cycle_price_cents(ag, sch.local(now).date())
    if start is None:
        return out
    since = [p for p in out.payments if p.paid_on >= start.from_date]
    lessons = _done_lessons(s, [ag.id], start.from_date)
    if mode == "prepaid":
        out.bought_minutes = start.opening_minutes + sum(p.minutes_purchased or 0
                                                         for p in since)
        out.used_minutes = sum(lesson.minutes for lesson in lessons)
    else:
        out.charged_cents = sum(sch.lesson_value_cents(lesson) for lesson in lessons)
        out.paid_cents = sum(p.amount_cents for p in since if p.kind == "lesson")
        out.owed_cents = start.opening_cents + out.charged_cents - out.paid_cents
    return out


def student_agreements(s: Session, include_archived: bool = False) -> list[Agreement]:
    q = select(Agreement).join(Student, Agreement.student_id == Student.id).where(
        Agreement.archived_at.is_(None))
    if not include_archived:
        q = q.where(Student.archived_at.is_(None))
    return list(s.scalars(q.order_by(Student.first_name)))


# ---------- Οργανισμοί ----------

@dataclass
class OrgMonth:
    key: str
    earned_cents: int = 0
    expected_cents: int = 0  # έγιναν + προγραμματισμένα (για τον τρέχοντα μήνα)
    teaching_minutes: int = 0
    paid_cents: int = 0
    settled: bool = False
    status: str = "open"
    due_from: date | None = None
    due_to: date | None = None
    payments: list[Payment] = field(default_factory=list)

    STATUS_LABELS: ClassVar[dict[str, str]] = {"open": "Τρέχων μήνας", "waiting": "Αναμένεται", "due": "Πληρωμή τώρα",
                     "late": "Καθυστερεί", "partial": "Μερική πληρωμή", "paid": "Πληρώθηκε"}

    @property
    def label(self) -> str:
        return month_label(self.key)

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS[self.status]

    @property
    def remaining_cents(self) -> int:
        return max(self.earned_cents - self.paid_cents, 0)


def org_agreements(s: Session, org: Organization) -> list[Agreement]:
    return list(s.scalars(select(Agreement).join(ClassGroup).where(
        ClassGroup.organization_id == org.id, Agreement.archived_at.is_(None))))


def org_months(s: Session, org: Organization, now: datetime | None = None) -> list[OrgMonth]:
    now = now or sch.utc_now()
    today = sch.local(now).date()
    start = get_start(s, organization_id=org.id)
    if start is None:
        return []
    ags = org_agreements(s, org)
    pay_from = next((a.pay_day_from for a in ags if a.pay_day_from), 1)
    pay_to = next((a.pay_day_to for a in ags if a.pay_day_to), pay_from)
    ids = [a.id for a in ags]
    payments = _payments(s, organization_id=org.id)
    out: list[OrgMonth] = []
    for key in months_between(month_key(start.from_date), month_key(today)):
        m = OrgMonth(key=key)
        first = max(month_first(key), start.from_date)
        last = month_last(key)
        for lesson in _done_lessons(s, ids, first, last):
            m.earned_cents += sch.lesson_value_cents(lesson)
            m.teaching_minutes += sch.teaching_minutes(lesson)
        m.expected_cents = m.earned_cents
        if key == month_key(today):
            for lesson in sch.lessons_between(s, first, last):
                if lesson.agreement_id in ids and lesson.status == "scheduled":
                    m.expected_cents += sch.lesson_value_cents(lesson)
        m.payments = [p for p in payments if p.period == key and p.kind == "lesson"]
        m.paid_cents = sum(p.amount_cents for p in m.payments)
        m.settled = any(p.settles_period for p in m.payments)
        nxt = add_months(key, 1)
        m.due_from, m.due_to = _clamp_day(nxt, pay_from), _clamp_day(nxt, pay_to)
        if m.settled:
            m.status = "paid"
        elif today <= last:
            m.status = "open"
        elif m.paid_cents > 0:
            m.status = "partial"
        elif today < m.due_from:
            m.status = "waiting"
        elif today <= m.due_to:
            m.status = "due"
        else:
            m.status = "late"
        if m.earned_cents == 0 and m.expected_cents == 0 and not m.payments:
            continue
        out.append(m)
    return out


def org_bonuses(s: Session, org: Organization) -> list[Payment]:
    return [p for p in _payments(s, organization_id=org.id) if p.kind != "lesson"]


def organizations(s: Session) -> list[Organization]:
    return list(s.scalars(select(Organization).where(Organization.archived_at.is_(None))
                          .order_by(Organization.name)))


# ---------- Πληρωμές ----------

@tool(level=4)
def record_payment(s: Session, *, amount_cents: int, paid_on: date,
                   student_id: int | None = None, organization_id: int | None = None,
                   agreement_id: int | None = None, kind: str = "lesson",
                   period: str | None = None, settles_period: bool = True,
                   minutes_purchased: int | None = None, method: str = "bank",
                   notes: str | None = None, actor: str = "user") -> Payment:
    """Καταχώριση πληρωμής. Οικονομική ενέργεια: ο agent χρειάζεται πάντα έγκριση."""
    if amount_cents <= 0:
        raise ValidationError("Το ποσό πρέπει να είναι θετικό")
    if (student_id is None) == (organization_id is None):
        raise ValidationError("Η πληρωμή πρέπει να είναι από μαθητή ή από οργανισμό")
    if kind not in PAYMENT_KINDS:
        raise ValidationError("Άγνωστο είδος πληρωμής")
    if method not in PAYMENT_METHODS:
        raise ValidationError("Άγνωστος τρόπος πληρωμής")
    if period is not None:
        try:
            month_first(period)
        except ValueError as exc:
            raise ValidationError("Μη έγκυρος μήνας") from exc
    if organization_id is not None and kind == "lesson" and not period:
        raise ValidationError("Διάλεξε για ποιον μήνα είναι η πληρωμή")
    if agreement_id is not None:
        ag = s.get(Agreement, agreement_id)
        if ag is None or (student_id is not None and ag.student_id != student_id):
            raise ValidationError("Η συμφωνία δεν ανήκει σε αυτόν τον μαθητή")
        if ag.pay_model == "prepaid_cycle" and kind == "lesson" and not minutes_purchased:
            raise ValidationError("Γράψε πόσες ώρες καλύπτει η πληρωμή")
    if paid_on > sch.local(sch.utc_now()).date():
        raise ValidationError("Η ημερομηνία πληρωμής είναι στο μέλλον")
    p = Payment(amount_cents=amount_cents, paid_on=paid_on, student_id=student_id,
                organization_id=organization_id, agreement_id=agreement_id, kind=kind,
                period=period, settles_period=settles_period,
                minutes_purchased=minutes_purchased, method=method,
                notes=(notes or "").strip() or None)
    s.add(p)
    s.flush()
    audit.record(s, actor=actor, action="payment.create", entity="payment", entity_id=p.id,
                 after={"amount_cents": amount_cents, "paid_on": paid_on,
                        "student_id": student_id, "organization_id": organization_id,
                        "period": period, "minutes_purchased": minutes_purchased,
                        "kind": kind})
    return p


def void_payment(s: Session, payment_id: int, reason: str) -> Payment:
    """Ακύρωση πληρωμής που καταχωρίστηκε λάθος. Δεν σβήνεται, μένει στο ιστορικό."""
    p = s.get(Payment, payment_id)
    if p is None:
        raise ValidationError("Η πληρωμή δεν βρέθηκε")
    if p.voided_at is not None:
        raise ValidationError("Η πληρωμή έχει ήδη ακυρωθεί")
    if not (reason or "").strip():
        raise ValidationError("Γράψε γιατί ακυρώνεται η πληρωμή")
    p.voided_at = datetime.now(UTC)
    p.void_reason = reason.strip()
    audit.record(s, actor="user", action="payment.void", entity="payment", entity_id=p.id,
                 reason=reason)
    return p


def payments_in_month(s: Session, key: str) -> list[Payment]:
    return list(s.scalars(select(Payment).where(
        Payment.paid_on >= month_first(key), Payment.paid_on <= month_last(key))
        .order_by(Payment.paid_on.desc(), Payment.id.desc())))


# ---------- Έσοδα ----------

def _payment_activity(p: Payment) -> str:
    if p.agreement is not None:
        return p.agreement.activity.name
    if p.organization is not None:
        return p.organization.activity.name
    return "Άλλα"


@dataclass
class MonthIncome:
    key: str
    earned: dict[str, int] = field(default_factory=dict)
    received: dict[str, int] = field(default_factory=dict)
    teaching_minutes: int = 0

    @property
    def label(self) -> str:
        return month_label(self.key)

    @property
    def earned_total(self) -> int:
        return sum(self.earned.values())

    @property
    def received_total(self) -> int:
        return sum(self.received.values())


@tool(level=1)
def income_by_month(s: Session, first: str, last: str) -> list[MonthIncome]:
    """Αξία μαθημάτων που έγιναν και χρήματα που μπήκαν, ανά μήνα και δραστηριότητα."""
    out = []
    for key in months_between(first, last):
        mi = MonthIncome(key=key)
        for lesson in sch.lessons_between(s, month_first(key), month_last(key)):
            if lesson.status != "done" or lesson.agreement is None:
                continue
            name = lesson.agreement.activity.name
            mi.earned[name] = mi.earned.get(name, 0) + sch.lesson_value_cents(lesson)
            mi.teaching_minutes += sch.teaching_minutes(lesson)
        for p in payments_in_month(s, key):
            if p.voided_at is None:
                name = _payment_activity(p)
                mi.received[name] = mi.received.get(name, 0) + p.amount_cents
        out.append(mi)
    return out


def activity_colors(s: Session) -> dict[str, str]:
    from app.modules.directory.models import Activity

    return {a.name: a.color for a in s.scalars(select(Activity))}


# ---------- Τι θέλει προσοχή ----------

@dataclass
class FinanceAttention:
    students_due: list[StudentBalance] = field(default_factory=list)
    org_due: list[tuple[Organization, OrgMonth]] = field(default_factory=list)
    needs_start_students: list[Agreement] = field(default_factory=list)
    needs_start_orgs: list[Organization] = field(default_factory=list)

    @property
    def needs_start(self) -> int:
        return len(self.needs_start_students) + len(self.needs_start_orgs)

    def due_for_student(self, student_id: int) -> StudentBalance | None:
        return next((b for b in self.students_due if b.agreement.student_id == student_id),
                    None)


@tool(level=1)
def finance_attention(s: Session, now: datetime | None = None) -> FinanceAttention:
    """Ποιοι πρέπει να πληρώσουν, ποιοι οργανισμοί καθυστερούν, τι λείπει από τη ρύθμιση."""
    now = now or sch.utc_now()
    out = FinanceAttention()
    for ag in student_agreements(s):
        bal = student_balance(s, ag, now)
        if bal.needs_start:
            out.needs_start_students.append(ag)
        elif bal.payment_due:
            out.students_due.append(bal)
    for org in organizations(s):
        if not org_agreements(s, org):
            continue
        if get_start(s, organization_id=org.id) is None:
            out.needs_start_orgs.append(org)
            continue
        for m in org_months(s, org, now):
            if m.status in ("due", "late", "partial"):
                out.org_due.append((org, m))
    out.students_due.sort(key=lambda b: (b.next_lesson.start_at if b.next_lesson
                                         else datetime.min))
    return out


def lessons_count_since(s: Session, ag: Agreement, since: date) -> int:
    return s.scalar(select(func.count(Lesson.id)).where(
        Lesson.agreement_id == ag.id, Lesson.status == "done",
        Lesson.start_at >= _from_utc(since))) or 0
