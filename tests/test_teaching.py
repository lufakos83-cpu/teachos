"""Βήμα 10: πιστοποιήσεις, τράπεζα ασκήσεων, ύλη τμημάτων (service, σελίδες, connector)."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from app.integrations.connector import data
from app.modules.directory.models import Student
from app.modules.directory.service import ValidationError, add_goal
from app.modules.materials.models import Material, MaterialLink
from app.modules.schedule import service as sch
from app.modules.teaching import service as tch
from app.modules.teaching.models import ExerciseUse
from tests.test_schedule import NOW, _lesson, cal, db  # noqa: F401
from tests.test_schedule_web import memkeyring, synced  # noqa: F401


def _student(db):  # noqa: F811
    return db.query(Student).filter(Student.first_name == "Δανάη").one()


def test_readiness_levels(db):  # noqa: F811
    st = _student(db)
    g = add_goal(db, st.id, "PCAP", "preparing")
    assert tch.readiness(db, g).level == "no_data"
    tch.add_score(db, g.id, score_pct=60, source="Udemy 1")
    assert tch.readiness(db, g).level == "not_yet"
    tch.add_score(db, g.id, score_pct=82, source="Udemy 2")
    tch.add_score(db, g.id, score_pct=86, source="Udemy 3")
    r = tch.readiness(db, g)
    assert r.level == "near" and round(r.recent_avg) == 76  # το 60 μετράει ακόμη
    tch.add_score(db, g.id, score_pct=90, source="Δικό μου")
    r = tch.readiness(db, g)
    assert r.level == "ready" and r.trend == 14
    tch.set_exam(db, g.id, exam_date=date.today() + timedelta(days=20), pass_pct=70)
    assert tch.readiness(db, g).days_left in (19, 20, 21)
    with pytest.raises(ValidationError):
        tch.add_score(db, g.id, score_pct=120, source="x")
    tch.void_score(db, tch.scores(db, g.id)[-1].id)
    assert tch.readiness(db, g).level == "near"
    assert tch.find_goal(db, st.id, "pcap").id == g.id
    with pytest.raises(ValidationError):
        tch.find_goal(db, st.id, "PCPP1")
    assert next(r.goal.id for r in tch.cert_board(db)) == g.id


def test_exercise_bank_and_test(db, settings):  # noqa: F811
    st = _student(db)
    a = tch.add_exercise(db, title="Λεξικό συχνοτήτων", body="Γράψε συνάρτηση...",
                         solution="def f(): ...", subject="Python", topic="Λεξικά", difficulty=2)
    b = tch.add_exercise(db, title="Αντιστροφή", body="Αντέστρεψε λίστα", subject="Python",
                         topic="Λίστες", difficulty=1)
    assert tch.add_exercise(db, title="άλλο", body="  Γράψε συνάρτηση...  ").id == a.id
    assert tch.topics(db) == ["Λεξικά", "Λίστες"]
    assert [e.id for e in tch.search_exercises(db, "ΛΕΞΙΚ")] == [a.id]
    assert [e.id for e in tch.search_exercises(db, difficulty=1)] == [b.id]
    one = tch.build_test(db, settings, [a.id], title="Μίνι", student_id=st.id)
    assert one.solutions_material_id is None
    text = data.read_material(db, settings, one.test_material_id).text
    assert text.index("Άσκηση 1.") < text.index("Λύσεις") < text.index("def f()")
    built = tch.build_test(db, settings, [a.id, b.id], title="Διαγώνισμα 1", student_id=st.id,
                           single_file=False)
    test = db.get(Material, built.test_material_id)
    assert test.kind == "test" and test.file_name.endswith(".docx")
    text = data.read_material(db, settings, test.id).text
    assert "Άσκηση 1. Λεξικό συχνοτήτων" in text and "def f()" not in text
    sol = data.read_material(db, settings, built.solutions_material_id).text
    assert "def f()" in sol and "δεν υπάρχει λύση" in sol
    assert db.query(MaterialLink).filter(MaterialLink.student_id == st.id).count() == 3
    assert db.query(ExerciseUse).count() == 3
    assert tch.search_exercises(db, not_given_student_id=st.id) == []
    with pytest.raises(ValidationError):
        tch.build_test(db, settings, [], title="x", student_id=st.id)
    # κατηγορίες, μετακίνηση, διαγραφή
    c = tch.add_exercise(db, title="SELECT", body="SELECT * FROM t", topic="Ερωτήματα")
    cats = {x.name: x.count for x in tch.categories(db)}
    assert cats["Python"] == 2 and cats["Χωρίς κατηγορία"] == 1
    assert [e.id for e in tch.search_exercises(db, subject="-")] == [c.id]
    tch.move_exercises(db, [c.id], "SQL")
    assert {x.name: x.count for x in tch.categories(db)}["SQL"] == 1
    assert [t for t, _ in tch.by_topic(tch.search_exercises(db, subject="Python"))] == [
        "Λεξικά", "Λίστες"]
    tch.delete_exercises(db, [c.id, a.id])
    db.expire_all()
    from app.modules.teaching.models import Exercise

    assert db.get(Exercise, c.id) is None  # δεν δόθηκε ποτέ: σβήστηκε
    assert db.get(Exercise, a.id).archived_at is not None  # δόθηκε: κρατιέται κρυφή
    assert [e.id for e in tch.search_exercises(db)] == [b.id]


def test_syllabus(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    sch.complete_past_lessons(db, NOW)
    iek = _lesson(db, "iek")
    gid = iek.class_group_id
    items = tch.add_syllabus(db, gid, "1. Εισαγωγή | 01/11/2026\n2. Μεταβλητές\n\n"
                                      "Εβδομάδα 3: Συνθήκες | 10/12/2026\n2D πίνακες")
    assert [i.week for i in items] == [1, 2, 3, None]
    assert items[3].topic == "2D πίνακες"
    p = tch.syllabus_progress(db, gid)
    assert p.total == 4 and p.pct == 0
    tch.mark_done(db, [items[0].id], lesson_id=iek.id)
    p = tch.syllabus_progress(db, gid)
    assert p.done == 1 and p.pct == 25 and items[0].done_on == date(2026, 11, 30)
    tch.move_item(db, items[3].id, -1)
    assert [i.topic for i in tch.syllabus(db, gid)][2] == "2D πίνακες"
    tch.undo_done(db, items[0].id)
    tch.archive_item(db, items[1].id)
    assert tch.syllabus_progress(db, gid).total == 3
    ef = _lesson(db, "ef")
    with pytest.raises(ValidationError):
        tch.mark_done(db, [items[2].id], lesson_id=ef.id)  # μάθημα άλλου


def test_parse_dates_without_year():
    out = tch.parse_syllabus("Α | 12/01\nΒ | 20/11", ref=date(2026, 11, 30))
    assert out[0]["planned_on"] == date(2027, 1, 12)
    assert out[1]["planned_on"] == date(2026, 11, 20)


def test_connector_data(db, cal, settings):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    st = _student(db)
    iek = _lesson(db, "iek")
    add_goal(db, st.id, "PCEP", "preparing")
    out = data.add_practice_score(db, st.id, "pcep", 75, "Udemy 1")
    assert out["test"][0]["βαθμός"] == "75%"
    out = data.set_exam(db, st.id, "PCEP", date(2027, 1, 20))
    assert out["εξέταση"] == "20/01/2027"
    assert data.certifications(db)[0]["μαθητής"] == "Δανάη"
    res = data.add_exercises(db, [{"title": "Α", "body": "x = 1", "topic": "Μεταβλητές"},
                                  {"title": "Β", "body": "y = 2", "difficulty": 3}])
    assert len(res["νέες"]) == 2
    assert data.add_exercises(db, [{"title": "Α2", "body": "x = 1"}])["υπήρχαν_ήδη"]
    found = data.find_exercises(db, not_given_student_id=st.id)
    assert len(found["ασκήσεις"]) == 2 and "Μεταβλητές" in found["θέματα_στην_τράπεζα"]
    t = data.build_test(db, settings, res["νέες"], "Τεστ", student_id=st.id)
    assert t["ασκήσεις"] == 2
    assert data.find_exercises(db, not_given_student_id=st.id)["ασκήσεις"] == []
    data.add_syllabus(db, iek.class_group_id, "1. Εισαγωγή\n2. Λίστες")
    ov = data.group_overview(db, iek.class_group_id, now=NOW)
    ids = [i["item_id"] for i in ov["ύλη"]["ενότητες"]]
    assert data.syllabus_done(db, ids[:1], iek.id)["πρόοδος"] == "1/2 (50%)"
    ov = data.student_overview(db, st.id, now=NOW)
    assert ov["στόχοι"][-1]["ετοιμότητα"] in ("Όχι ακόμη", "Σχεδόν έτοιμος")
    json.dumps(ov, ensure_ascii=False, default=str)


def test_pages(synced):  # noqa: F811
    client, factory, _cal = synced
    with factory() as s:
        st = s.query(Student).first()
        g = add_goal(s, st.id, "PCAP", "preparing")
        s.commit()
        sid, gid = st.id, g.id
    assert client.post(f"/goals/{gid}/scores", data={"source": "Udemy 1", "score_pct": "81",
                                                     "taken_on": "2026-11-29"}).status_code == 200
    client.post(f"/goals/{gid}/exam", data={"exam_date": "2027-01-15", "pass_pct": "70"})
    card = client.get(f"/students/{sid}")
    assert "81%" in card.text and "15/01/2027" in card.text
    board = client.get("/certifications")
    assert board.status_code == 200 and "PCAP" in board.text
    client.post("/exercises/new", data={"title": "Λίστες 1", "body": "Φτιάξε λίστα",
                                        "subject": "Python", "topic": "Λίστες",
                                        "difficulty": "1"})
    assert "Python" in client.get("/exercises").text  # σελίδα κατηγοριών
    page = client.get("/exercises?subject=Python")
    assert "Λίστες 1" in page.text
    with factory() as s:
        from app.modules.teaching.models import Exercise

        eid = s.query(Exercise).one().id
        from app.modules.directory.models import ClassGroup

        cg = s.query(ClassGroup).first().id
    r = client.post("/exercises/bulk", data={"ids": [str(eid)], "title": "Τεστ λίστες",
                                             "target": f"s:{sid}", "solutions": "1",
                                             "action": "test", "layout": "single"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/materials/")
    assert client.get(f"/exercises/{eid}").status_code == 200
    client.post("/exercises/categories", data={"name": "Microsoft Office"})
    assert "Microsoft Office" in client.get("/exercises").text
    client.post("/exercises/new", data={"title": "Προς διαγραφή", "body": "zzz",
                                        "subject": "Java"})
    with factory() as s:
        did = s.query(Exercise).filter(Exercise.title == "Προς διαγραφή").one().id
    client.post("/exercises/bulk", data={"ids": [str(did)], "action": "delete"})
    with factory() as s:
        assert s.get(Exercise, did) is None
    client.post(f"/groups/{cg}/syllabus/add", data={"text": "1. Εισαγωγή\n2. Λίστες"})
    page = client.get(f"/groups/{cg}/syllabus")
    assert "Εισαγωγή" in page.text and "0 από 2" in page.text
    assert "0 από 2" in client.get("/syllabus").text or "Εισαγωγή" in client.get("/syllabus").text
    assert "Πιστοποιήσεις" in client.get("/students").text


def test_lesson_page_syllabus(synced):  # noqa: F811
    client, factory, _cal = synced
    from app.modules.schedule.models import Lesson

    with factory() as s:
        lesson = s.query(Lesson).filter(Lesson.class_group_id.is_not(None)).first()
        tch.add_syllabus(s, lesson.class_group_id, "Εισαγωγή\nΜεταβλητές")
        s.commit()
        lid, item = lesson.id, tch.syllabus(s, lesson.class_group_id)[0].id
    page = client.get(f"/lessons/{lid}")
    assert "έγινε εδώ" in page.text
    r = client.post(f"/syllabus/{item}/done", data={"lesson_id": str(lid),
                                                    "back": f"/lessons/{lid}"},
                    follow_redirects=False)
    assert r.headers["location"] == f"/lessons/{lid}"
    assert "σε αυτό το μάθημα" in client.get(f"/lessons/{lid}").text
