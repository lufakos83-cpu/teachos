"""Βήμα 2: συγχρονισμός ημερολογίου και κανόνες μαθημάτων."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app.modules.directory.service import ValidationError
from app.modules.imports import service as imp
from app.modules.schedule import service as sch
from app.modules.schedule.calendar_source import (
    FakeCalendarSource,
    parse_google_event,
    to_utc_naive,
)
from app.modules.schedule.models import CalendarEvent, Lesson
from app.setup_data import load_setup

SETUP = {
    "activities": [{"name": "Online ιδιαίτερα", "kind": "individual"},
                   {"name": "ΙΕΚ", "kind": "institutional"}],
    "organizations": [{
        "name": "ΙΕΚ Τεστ", "activity": "ΙΕΚ",
        "agreement": {"pay_model": "monthly_arrears", "rate": "13", "unit_minutes": 45,
                      "valid_from": "2026-09-01", "pay_day_from": 8, "pay_day_to": 10},
        "class_groups": [{"name": "Python", "calendar_title": "Python", "units_per_meeting": 2}],
    }],
    "ignored_calendar_titles": ["Μισθός"],
}
CSV = ("όνομα;τιμή;τρόπος_πληρωμής;κύκλος_ωρών;τίτλος_ημερολογίου;ισχύς_από\n"
       "Δανάη;25;προπληρωμή;12;;01/09/2026\n"
       "Λέανδρος;15;ανά μάθημα;;Χόρχε;01/09/2026\n")
NOW = to_utc_naive(datetime(2026, 11, 30, 12, 0))  # Δευτέρα μεσημέρι, ώρα Ελλάδας


@pytest.fixture
def db(factory, tmp_path):
    with factory() as s:
        load_setup(s, SETUP)
        p = tmp_path / "m.csv"
        p.write_text(CSV, encoding="utf-8")
        imp.commit_preview(s, imp.validate_rows(s, imp.read_table(p), "m.csv"))
        s.commit()
        yield s


@pytest.fixture
def cal():
    c = FakeCalendarSource()
    c.add("iek", "Python", datetime(2026, 11, 30, 9, 10), 100)
    c.add("ef", "δαναη", datetime(2026, 11, 30, 17, 0), 90)
    c.add("gi", "ΧΟΡΧΕ", datetime(2026, 12, 1, 18, 0), 120)
    c.add("bd", "Μισθός", datetime(2026, 12, 1, 8, 0), 240)
    c.add("xx", "Οδοντίατρος", datetime(2026, 12, 2, 10, 0), 60)
    c.add("hol", "Αργία", datetime(2026, 12, 8, 0, 0), 1440, all_day=True)
    return c


def _lesson(s, eid):
    return s.query(Lesson).join(CalendarEvent).filter(CalendarEvent.google_id == eid).one()


def test_parse_google_event():
    ev = parse_google_event({"id": "a", "summary": " Python ", "status": "confirmed",
                             "start": {"dateTime": "2026-11-30T09:10:00+02:00"},
                             "end": {"dateTime": "2026-11-30T10:50:00+02:00"}})
    assert ev.title == "Python" and ev.start == datetime(2026, 11, 30, 7, 10)
    day = parse_google_event({"id": "b", "start": {"date": "2026-12-08"},
                              "end": {"date": "2026-12-09"}})
    assert day.all_day and day.title == ""


def test_initial_sync_matches_and_completes(db, cal):
    r = sch.sync(db, cal, now=NOW)
    assert r.created == 3 and r.unmatched_titles == {"Οδοντίατρος"}
    iek = _lesson(db, "iek")
    assert iek.status == "done"  # πέρασε χωρίς ακύρωση
    assert sch.lesson_value_cents(iek) == 2600  # 2 × 13 €
    assert sch.teaching_minutes(iek) == 90  # όχι 100: το διάλειμμα δεν μετράει
    ef = _lesson(db, "ef")
    assert ef.status == "scheduled" and sch.lesson_value_cents(ef) == 3750  # 1,5 ώρα × 25 €
    assert sch.lesson_value_cents(_lesson(db, "gi")) == 3000  # Λέανδρος 2 ώρες × 15 €
    kinds = {c.google_id: c.kind for c in db.query(CalendarEvent)}
    assert kinds["bd"] == "ignored" and kinds["hol"] == "all_day" and kinds["xx"] == "unmatched"


def test_sync_is_idempotent(db, cal):
    sch.sync(db, cal, now=NOW)
    r = sch.sync(db, cal, now=NOW)
    assert r.created == 0 and r.updated == 0
    assert db.query(Lesson).count() == 3


def test_deleted_event_needs_reason_then_restore(db, cal):
    sch.sync(db, cal, now=NOW)
    cal.events["ef"].status = "cancelled"
    r = sch.sync(db, cal, now=NOW)
    ef = _lesson(db, "ef")
    assert r.cancelled == 1 and ef.status == "cancelled" and ef.cancelled_by is None
    assert ef.needs_review and ef in sch.attention_items(db)["review"]
    assert sch.lesson_value_cents(ef) == 0
    cal.events["ef"].status = "confirmed"  # το ξαναέβαλε στο ημερολόγιο
    sch.sync(db, cal, now=NOW)
    assert ef.status == "scheduled" and not ef.needs_review


def test_event_missing_from_listing_is_checked(db, cal):
    sch.sync(db, cal, now=NOW)
    del cal.events["gi"]  # εξαφανίστηκε τελείως (404)
    sch.sync(db, cal, now=NOW)
    assert _lesson(db, "gi").status == "cancelled"


def test_moved_event_updates_time(db, cal):
    sch.sync(db, cal, now=NOW)
    ev = cal.events["gi"]
    ev.start += timedelta(days=60)
    ev.end += timedelta(days=60)  # μετακινήθηκε έξω από το παράθυρο
    sch.sync(db, cal, now=NOW)
    gi = _lesson(db, "gi")
    assert gi.status == "scheduled" and gi.start_at == ev.start


def test_teacher_cancellation_requires_makeup(db, cal):
    sch.sync(db, cal, now=NOW)
    ef = _lesson(db, "ef")
    sch.cancel_lesson(db, ef.id, "teacher", "ασθένεια")
    assert ef.makeup_required and ef in sch.attention_items(db)["makeups"]
    cal.add("ef2", "Δανάη", datetime(2026, 12, 3, 17, 0), 90)
    sch.sync(db, cal, now=NOW)
    ef2 = _lesson(db, "ef2")
    assert sch.makeup_candidates(db, ef2) == [ef]
    sch.link_makeup(db, ef2.id, ef.id)
    assert sch.attention_items(db)["makeups"] == []
    # η χειροκίνητη ακύρωση δεν αναιρείται από τον επόμενο συγχρονισμό
    sch.sync(db, cal, now=NOW)
    assert ef.status == "cancelled" and ef.cancelled_by == "teacher"


def test_student_cancellation_no_makeup(db, cal):
    sch.sync(db, cal, now=NOW)
    gi = _lesson(db, "gi")
    sch.cancel_lesson(db, gi.id, "student")
    assert not gi.makeup_required and sch.lesson_value_cents(gi) == 0
    with pytest.raises(ValidationError):
        sch.cancel_lesson(db, gi.id, "κάποιος")


def test_assign_unknown_title(db, cal):
    sch.sync(db, cal, now=NOW)
    assert [u["title"] for u in sch.unmatched_titles(db)] == ["Οδοντίατρος"]
    sch.assign_title(db, "Οδοντίατρος", ignore=True)
    assert sch.unmatched_titles(db) == []
    cal.add("ka", "Κάτια", datetime(2026, 12, 4, 17, 0), 60)
    sch.sync(db, cal, now=NOW)
    gi = _lesson(db, "gi")
    created = sch.assign_title(db, "κατια", student_id=gi.student_id)
    assert created is not None and _lesson(db, "ka").student_id == gi.student_id


def test_dismissed_event_is_not_recreated(db, cal):
    sch.sync(db, cal, now=NOW)
    sch.delete_lesson(db, _lesson(db, "ef").id)
    sch.sync(db, cal, now=NOW)
    assert db.query(Lesson).count() == 2


def test_week_summary(db, cal):
    sch.sync(db, cal, now=NOW)
    lessons = sch.lessons_between(db, date(2026, 11, 30), date(2026, 12, 6))
    sm = sch.summarize_lessons(lessons)
    assert sm.lessons == 3 and sm.value_cents == 2600 + 3750 + 3000
    assert sm.teaching_minutes == 90 + 90 + 120
    others = sch.other_events_between(db, date(2026, 11, 30), date(2026, 12, 6))
    assert {e.title for e in others} == {"Μισθός", "Οδοντίατρος"}


def test_manual_lesson(db):
    gi = db.query(Lesson).first()
    assert gi is None
    from app.modules.directory.service import find_students
    st = find_students(db, "Λέανδρος")[0]
    lesson = sch.add_manual_lesson(db, student_id=st.id, class_group_id=None,
                                   day=date(2026, 10, 5), start=datetime(2026, 1, 1, 18).time(),
                                   minutes=120)
    assert lesson.status == "done" and sch.lesson_value_cents(lesson) == 3000


def test_notes_and_next_lesson(db, cal):
    sch.sync(db, cal, now=NOW)
    ef = _lesson(db, "ef")
    assert sch.next_lesson(db, NOW) == ef  # το ΙΕΚ (9:10) έχει ήδη τελειώσει
    assert sch.previous_note(db, ef) is None
    cal.add("ef0", "Δανάη", datetime(2026, 11, 26, 17, 0), 90)
    sch.sync(db, cal, now=NOW)
    old = _lesson(db, "ef0")
    sch.save_note(db, old.id, "Λεξικά", "Ασκήσεις 3 και 4")
    note = sch.previous_note(db, ef)
    assert note.topic == "Λεξικά" and note.homework == "Ασκήσεις 3 και 4"
    assert sch.previous_lesson(db, ef) == old
    sch.save_note(db, old.id, "", "")
    assert old.note is None and sch.previous_note(db, ef) is None
    sch.save_note(db, old.id, "Λίστες", None)
    sch.delete_lesson(db, old.id)  # η σημείωση φεύγει μαζί
    from app.modules.schedule.models import LessonNote
    assert db.query(LessonNote).count() == 0


def test_humanize_until():
    base = to_utc_naive(datetime(2026, 11, 30, 12, 0))
    assert sch.humanize_until(base, base) == "τώρα"
    assert sch.humanize_until(base + timedelta(minutes=25), base) == "σε 25 λεπτά"
    assert sch.humanize_until(base + timedelta(minutes=130), base) == "σε 2 ώρες και 10 λεπτά"
    assert sch.humanize_until(base + timedelta(minutes=60), base) == "σε 1 ώρα"
    assert sch.humanize_until(base + timedelta(hours=20), base) == "αύριο στις 08:00"


def test_schedule_makeup_in_calendar(db, cal):
    sch.sync(db, cal, now=NOW)
    gi = _lesson(db, "gi")
    sch.cancel_lesson(db, gi.id, "teacher")
    future = datetime(2027, 3, 3)
    with pytest.raises(ValidationError):  # λάθος μαθητής
        sch.schedule_in_calendar(db, cal, student_id=_lesson(db, "ef").student_id,
                                 day=future.date(), start=datetime(2027, 1, 1, 18).time(),
                                 minutes=120, makeup_for_id=gi.id)
    lesson = sch.schedule_in_calendar(db, cal, student_id=gi.student_id, day=future.date(),
                                      start=datetime(2027, 1, 1, 18).time(), minutes=120,
                                      makeup_for_id=gi.id)
    ev, desc = cal.created[0]
    assert ev.title == "Χόρχε" and "Αναπλήρωση" in desc
    assert lesson.makeup_for_id == gi.id and sch.attention_items(db)["makeups"] == []
    # ο επόμενος συγχρονισμός δεν το διπλασιάζει
    n = db.query(Lesson).count()
    sch.sync(db, cal, now=NOW, end=to_utc_naive(datetime(2027, 4, 1)))
    assert db.query(Lesson).count() == n


def test_schedule_conflicts(db, cal):
    sch.sync(db, cal, now=NOW)
    # ο Λέανδρος έχει μάθημα Τρίτη 1/12 18:00 έως 20:00
    group = _lesson(db, "iek").class_group_id
    with pytest.raises(sch.ConflictError) as err:
        sch.schedule_in_calendar(db, cal, class_group_id=group, now=NOW,
                                 day=datetime(2026, 12, 1).date(),
                                 start=datetime(2026, 1, 1, 19).time(), minutes=60)
    with pytest.raises(ValidationError):  # στο παρελθόν
        sch.schedule_in_calendar(db, cal, class_group_id=group, now=NOW,
                                 day=datetime(2026, 11, 20).date(),
                                 start=datetime(2026, 1, 1, 19).time(), minutes=60)
    assert "Λέανδρος" in err.value.conflicts[0]
    lesson = sch.schedule_in_calendar(db, cal, class_group_id=group, now=NOW,
                                      day=datetime(2026, 12, 1).date(),
                                      start=datetime(2026, 1, 1, 19).time(), minutes=60,
                                      allow_conflicts=True)
    assert lesson.calendar_event.title == "Python"
