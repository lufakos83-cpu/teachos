"""Βήμα 1: μαθητές, συμφωνίες, τιμές, setup."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.core.models import AuditLog, Setting
from app.modules.agreements import service as ag
from app.modules.agreements.models import Agreement
from app.modules.directory import service as d
from app.modules.directory.models import ClassGroup
from app.setup_data import IGNORED_TITLES_KEY, load_setup

SETUP = {
    "activities": [
        {"name": "Online ιδιαίτερα", "kind": "individual"},
        {"name": "ΙΕΚ", "kind": "institutional"},
    ],
    "organizations": [{
        "name": "Δοκιμαστικό ΙΕΚ", "activity": "ΙΕΚ",
        "agreement": {"pay_model": "monthly_arrears", "rate": "13", "unit_minutes": 45,
                      "valid_from": "2026-09-01", "pay_day_from": 8, "pay_day_to": 10},
        "class_groups": [
            {"name": "Python Α", "calendar_title": "Python", "subject": "Python",
             "units_per_meeting": 2},
            {"name": "Java Α", "calendar_title": "Java", "subject": "Java"},
        ],
    }],
    "ignored_calendar_titles": ["Μισθός"],
}


def _activity(s):
    return d.get_or_create_activity(s, "Online ιδιαίτερα", "individual")


def _student(s, first="Μαρία", last="Τεστ", **kw):
    return d.save_student(s, d.StudentInput(first_name=first, last_name=last, **kw))


def _agreement(s, student, **kw):
    data = {"activity_id": _activity(s).id, "student_id": student.id,
            "pay_model": "prepaid_cycle", "rate_cents": 2500, "unit_minutes": 60,
            "valid_from": date(2026, 9, 1), "cycle_minutes": 360}
    data.update(kw)
    return ag.create_agreement(s, ag.AgreementInput(**data))


def test_twelve_hours_with_discount_is_270(factory):
    with factory() as s:
        a = _agreement(s, _student(s), cycle_minutes=720, discount_pct=10)
        sm = ag.summarize(a, date(2026, 11, 1))
        assert sm.cycle_price_cents == 27000
        assert sm.cycle_text == "12 ώρες = 270,00 € (αντί 300,00 €, έκπτωση 10%)"


def test_eight_hours_is_200(factory):
    with factory() as s:
        a = _agreement(s, _student(s), cycle_minutes=480)
        assert ag.summarize(a, date(2026, 11, 1)).cycle_price_cents == 20000


def test_per_session_two_hours_at_15_is_30(factory):
    from app.core.money import charge_for_minutes
    with factory() as s:
        a = _agreement(s, _student(s, "Λέανδρος"), pay_model="per_session", rate_cents=1500,
                       cycle_minutes=None)
        sm = ag.summarize(a, date(2026, 11, 1))
        assert sm.cycle_text is None
        assert sm.rate_text == "15,00 € / ώρα"
        assert charge_for_minutes(sm.rate_cents, a.unit_minutes, 120) == 3000


def test_prepaid_requires_cycle(factory):
    with factory() as s, pytest.raises(d.ValidationError):
        _agreement(s, _student(s), cycle_minutes=None)


def test_rate_history_keeps_old_rates(factory):
    with factory() as s:
        a = _agreement(s, _student(s))
        ag.change_rate(s, a.id, 2800, date(2027, 1, 1), "νέα χρονιά")
        assert ag.rate_on(a, date(2026, 12, 31)) == 2500
        assert ag.rate_on(a, date(2027, 1, 1)) == 2800
        assert len(a.rates) == 2
        with pytest.raises(d.ValidationError):
            ag.change_rate(s, a.id, 3000, date(2027, 1, 1), None)


def test_agreement_needs_exactly_one_target(factory):
    with factory() as s:
        st = _student(s)
        s.commit()
        with pytest.raises(d.ValidationError):
            ag.create_agreement(s, ag.AgreementInput(
                activity_id=_activity(s).id, pay_model="per_session", rate_cents=1000,
                unit_minutes=60, valid_from=date(2026, 1, 1)))
        s.rollback()
        act_id = _activity(s).id
        s.commit()
        with pytest.raises(IntegrityError):
            s.execute(text(
                "INSERT INTO agreement (activity_id, pay_model, unit_minutes, delivery_mode,"
                " amount_basis, discount_pct) VALUES (:a, 'per_session', 60, 'online', 'net', 0)"
            ), {"a": act_id})
        s.rollback()
        assert st.id


def test_student_defaults_and_duplicates(factory):
    with factory() as s:
        st = _student(s, "Ηρώ", "", is_minor=True, guardian_name="Μητέρα Τεστ")
        assert st.calendar_title == "Ηρώ"
        assert st.guardians[0].full_name == "Μητέρα Τεστ"
        assert d.find_duplicates(s, "ηρώ", "")
        assert [x.id for x in d.find_students(s, "ηρ")] == [st.id]
        d.archive_student(s, st.id)
        assert d.find_students(s, "ηρ") == []
        assert d.find_students(s, "ηρ", include_archived=True)
        actions = s.scalars(select(AuditLog.action)).all()
        assert "student.create" in actions or any(a.startswith("student") for a in actions)


def test_goals(factory):
    with factory() as s:
        st = _student(s)
        g = d.add_goal(s, st.id, "PCEP", "preparing")
        d.update_goal_status(s, g.id, "passed", date(2026, 10, 1))
        assert g.status_label and g.achieved_on == date(2026, 10, 1)
        with pytest.raises(d.ValidationError):
            d.update_goal_status(s, g.id, "κάτι", None)


def test_setup_is_idempotent(factory):
    with factory() as s:
        r1 = load_setup(s, SETUP)
        s.commit()
        r2 = load_setup(s, SETUP)
        s.commit()
        assert len(r1.created) == 2 and r2.created == []
        groups = s.scalars(select(ClassGroup)).all()
        assert len(groups) == 2
        assert len(s.scalars(select(Agreement)).all()) == 2
        py = next(g for g in groups if g.name == "Python Α")
        sm = ag.summarize(ag.agreements_for_group(s, py.id)[0], date(2026, 11, 1))
        assert sm.meeting_price_cents == 2600
        assert "Μισθός" in s.get(Setting, IGNORED_TITLES_KEY).value


def test_future_rate_and_hourly_equivalent(factory):
    with factory() as s:
        a = _agreement(s, _student(s), pay_model="per_session", rate_cents=1300,
                       unit_minutes=45, valid_from=date(2027, 1, 8), cycle_minutes=None)
        sm = ag.summarize(a, date(2026, 11, 28))
        assert sm.rate_text == "από 08/01/2027: 13,00 € / 45′ (17,33 €/ώρα)"
