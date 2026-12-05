"""Βήμα 3: υπόλοιπα, οφειλές, έσοδα."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from app.modules.directory.models import Organization, Student
from app.modules.directory.service import ValidationError
from app.modules.finance import service as fin
from app.modules.schedule import service as sch
from app.modules.schedule.calendar_source import to_utc_naive
from tests.test_schedule import NOW, cal, db  # noqa: F401

LATER = to_utc_naive(datetime(2026, 12, 2, 12, 0))  # μετά από Δανάη (30/11) και Λέανδρο (1/12)


def _student(s, name):
    return s.query(Student).filter(Student.first_name == name).one()


def _ag(s, name):
    from app.modules.agreements.service import agreements_for_student
    return agreements_for_student(s, _student(s, name).id)[0]


def test_month_helpers():
    assert fin.add_months("2026-12", 1) == "2027-01"
    assert fin.add_months("2027-01", -1) == "2026-12"
    assert fin.month_last("2027-02") == date(2027, 2, 28)
    assert fin.months_between("2026-11", "2027-01") == ["2026-11", "2026-12", "2027-01"]
    assert fin.month_label("2026-11") == "Νοέμβριος 2026"


def test_prepaid_needs_start_then_counts_hours(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    ag = _ag(db, "Δανάη")
    bal = fin.student_balance(db, ag, NOW)
    assert bal.needs_start and not bal.payment_due
    assert bal.cycle_price_cents == 30000  # 12 ώρες × 25 € (χωρίς έκπτωση σε αυτό το τεστ)
    fin.set_start(db, agreement_id=ag.id, from_date=date(2026, 11, 30), opening_minutes=60)
    bal = fin.student_balance(db, ag, NOW)
    assert bal.remaining_minutes == 60
    assert bal.payment_due  # το επόμενο μάθημα είναι 90′ και έχουν μείνει 60′
    assert bal.due_amount_cents == 30000
    fin.record_payment(db, amount_cents=27000, paid_on=date(2026, 11, 30),
                       student_id=ag.student_id, agreement_id=ag.id, minutes_purchased=720)
    bal = fin.student_balance(db, ag, NOW)
    assert bal.remaining_minutes == 780 and not bal.payment_due
    sch.complete_past_lessons(db, LATER)
    bal = fin.student_balance(db, ag, LATER)
    assert bal.used_minutes == 90 and bal.remaining_minutes == 690
    assert "11,5 από τις 12" in bal.summary


def test_prepaid_requires_hours(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    ag = _ag(db, "Δανάη")
    with pytest.raises(ValidationError):
        fin.record_payment(db, amount_cents=27000, paid_on=date(2026, 11, 30),
                           student_id=ag.student_id, agreement_id=ag.id)


def test_cancelled_lesson_not_used(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    ag = _ag(db, "Δανάη")
    fin.set_start(db, agreement_id=ag.id, from_date=date(2026, 11, 1), opening_minutes=300)
    lesson = sch.lessons_for_student(db, ag.student_id)[0]
    sch.cancel_lesson(db, lesson.id, "student")
    sch.complete_past_lessons(db, LATER)
    assert fin.student_balance(db, ag, LATER).used_minutes == 0


def test_per_session_owed(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    ag = _ag(db, "Λέανδρος")
    fin.set_start(db, agreement_id=ag.id, from_date=date(2026, 11, 1))
    assert not fin.student_balance(db, ag, NOW).payment_due
    sch.complete_past_lessons(db, LATER)
    bal = fin.student_balance(db, ag, LATER)
    assert bal.owed_cents == 3000 and bal.payment_due and "30,00" in bal.summary
    fin.record_payment(db, amount_cents=3000, paid_on=date(2026, 11, 30),
                       student_id=ag.student_id, agreement_id=ag.id)
    assert fin.student_balance(db, ag, LATER).summary == "Εξοφλημένος"


def test_lessons_before_start_ignored(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    ag = _ag(db, "Λέανδρος")
    fin.set_start(db, agreement_id=ag.id, from_date=date(2026, 12, 2), opening_cents=1500)
    sch.complete_past_lessons(db, LATER)
    assert fin.student_balance(db, ag, LATER).owed_cents == 1500


def test_org_month_lifecycle(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    org = db.query(Organization).one()
    assert fin.org_months(db, org, NOW) == []
    fin.set_start(db, organization_id=org.id, from_date=date(2026, 11, 1))
    nov = fin.org_months(db, org, NOW)[0]
    assert nov.key == "2026-11" and nov.status == "open" and nov.earned_cents == 2600
    assert nov.due_from == date(2026, 12, 8) and nov.due_to == date(2026, 12, 10)
    at = lambda d: to_utc_naive(datetime(2026, 12, d, 12, 0))  # noqa: E731
    assert fin.org_months(db, org, at(5))[0].status == "waiting"
    assert fin.org_months(db, org, at(9))[0].status == "due"
    assert fin.org_months(db, org, at(12))[0].status == "late"
    att = fin.finance_attention(db, at(12))
    assert att.org_due and att.org_due[0][1].key == "2026-11"
    fin.record_payment(db, amount_cents=2600, paid_on=date(2026, 11, 30),
                       organization_id=org.id, period="2026-11")
    assert fin.org_months(db, org, at(12))[0].status == "paid"
    assert not fin.finance_attention(db, at(12)).org_due


def test_org_partial_payment(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    org = db.query(Organization).one()
    fin.set_start(db, organization_id=org.id, from_date=date(2026, 11, 1))
    fin.record_payment(db, amount_cents=1000, paid_on=date(2026, 11, 30),
                       organization_id=org.id, period="2026-11", settles_period=False)
    m = fin.org_months(db, org, to_utc_naive(datetime(2026, 12, 9, 12)))[0]
    assert m.status == "partial" and m.remaining_cents == 1600
    with pytest.raises(ValidationError):
        fin.record_payment(db, amount_cents=500, paid_on=date(2026, 11, 30),
                           organization_id=org.id)  # λείπει ο μήνας


def test_bonus_and_income(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    org = db.query(Organization).one()
    fin.record_payment(db, amount_cents=15000, paid_on=date(2026, 11, 20),
                       organization_id=org.id, kind="bonus", notes="Δώρο Χριστουγέννων")
    assert len(fin.org_bonuses(db, org)) == 1
    inc = fin.income_by_month(db, "2026-11", "2026-11")[0]
    assert inc.received == {"ΙΕΚ": 15000}
    assert inc.earned == {"ΙΕΚ": 2600}  # μόνο όσα έγιναν


def test_void_payment(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    ag = _ag(db, "Λέανδρος")
    fin.set_start(db, agreement_id=ag.id, from_date=date(2026, 11, 1))
    p = fin.record_payment(db, amount_cents=3000, paid_on=date(2026, 11, 30),
                           student_id=ag.student_id, agreement_id=ag.id)
    with pytest.raises(ValidationError):
        fin.void_payment(db, p.id, "")
    fin.void_payment(db, p.id, "λάθος ποσό")
    assert fin.student_balance(db, ag, NOW).paid_cents == 0
    with pytest.raises(ValidationError):
        fin.void_payment(db, p.id, "ξανά")


def test_payment_validation(db):  # noqa: F811
    with pytest.raises(ValidationError):
        fin.record_payment(db, amount_cents=0, paid_on=date(2026, 11, 1), student_id=1)
    with pytest.raises(ValidationError):
        fin.record_payment(db, amount_cents=100, paid_on=date(2099, 1, 1), student_id=1)
    with pytest.raises(ValidationError):
        fin.record_payment(db, amount_cents=100, paid_on=date(2026, 11, 1))


def test_attention_needs_start(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    att = fin.finance_attention(db, NOW)
    assert att.needs_start == 3 and not att.students_due


def test_discount_cycle_price(db):  # noqa: F811
    from app.modules.agreements import service as ags
    ag = _ag(db, "Δανάη")
    ag.discount_pct = 10
    assert fin.cycle_price_cents(ag, date(2026, 11, 30)) == 27000
    ags.change_rate(db, ag.id, 3000, date(2027, 1, 1), None)
    assert fin.cycle_price_cents(ag, date(2027, 1, 5)) == 32400
