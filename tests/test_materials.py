"""Βήμα 6: υλικό, αναθέσεις, πακέτο για Claude, backup αρχείων."""

from __future__ import annotations

import re
from datetime import date

import pytest

from app.integrations import drive_backup
from app.modules.directory.models import Student
from app.modules.directory.service import ValidationError, add_goal
from app.modules.materials import service as mat
from app.modules.materials.models import Material
from app.modules.schedule import service as sch
from tests.test_drive import PASS, FakeDrive
from tests.test_schedule import NOW, _lesson, cal, db  # noqa: F401
from tests.test_schedule_web import memkeyring, synced  # noqa: F401


def test_store_dedupe_and_block(db, settings):  # noqa: F811
    a = mat.add_material(db, settings, data=b"print('hi')", file_name="ask1.py",
                         kind="exercises", subject="Python", tags="λεξικά")
    b = mat.add_material(db, settings, data=b"print('hi')", file_name="other.py")
    assert not a.duplicate and b.duplicate and b.material.id == a.material.id
    path = mat.material_path(settings, a.material)
    assert path.read_bytes() == b"print('hi')" and path.name.endswith(".py")
    assert a.material.title == "ask1" and a.material.subject.name == "Python"
    with pytest.raises(ValidationError):
        mat.add_material(db, settings, data=b"MZ", file_name="virus.exe")
    with pytest.raises(ValidationError):
        mat.add_material(db, settings, data=b"", file_name="empty.pdf")
    assert mat.safe_display_name("../../etc/passwd") == "passwd"
    assert [m.id for m in mat.search_materials(db, "ΛΕΞΙΚΑ")] == [a.material.id]
    mat.archive_material(db, a.material.id)
    assert mat.search_materials(db) == []
    assert path.exists()  # η αρχειοθέτηση δεν σβήνει αρχείο


def test_links(db, cal, settings):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    ef = _lesson(db, "ef")
    m = mat.add_material(db, settings, data=b"%PDF-1.4 x", file_name="Λεξικά.pdf",
                         kind="notes").material
    link = mat.link_material(db, m.id, lesson_id=ef.id)
    assert link.student_id == ef.student_id and link.given_on == date(2026, 11, 30)
    assert mat.link_material(db, m.id, lesson_id=ef.id).id == link.id  # όχι διπλό
    assert [x.id for x in mat.links_for(db, student_id=ef.student_id)] == [link.id]
    assert mat.links_for_lesson(db, ef.id)[0].material.title == "Λεξικά"
    with pytest.raises(ValidationError):
        mat.link_material(db, m.id)
    mat.unlink(db, link.id)
    assert mat.links_for(db, student_id=ef.student_id) == []
    # διαγραφή μαθήματος δεν σβήνει το υλικό
    mat.link_material(db, m.id, lesson_id=ef.id)
    sch.delete_lesson(db, ef.id)
    db.flush()
    db.expire_all()
    assert db.get(Material, m.id) is not None


def test_claude_pack_privacy(db, cal, settings):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    sch.complete_past_lessons(db, NOW)
    iek = _lesson(db, "iek")
    sch.save_note(db, iek.id, "Λίστες και slicing", "Ασκήσεις 1 έως 4")
    st = db.query(Student).filter(Student.first_name == "Δανάη").one()
    st.last_name, st.phone, st.is_minor = "Παπαδοπούλου", "6912345678", True
    add_goal(db, st.id, "Πανελλαδικές", "preparing")
    text = mat.claude_pack(db, student_id=st.id, request="test", topic="συναρτήσεις")
    assert "Παπαδοπούλου" not in text and "6912345678" not in text
    assert "Δανάη" not in text and "ο μαθητής" in text
    assert "Πανελλαδικές" in text and "συναρτήσεις" in text and "σχολικής ηλικίας" in text
    assert "Δανάη" in mat.claude_pack(db, student_id=st.id, use_name=True)
    group_text = mat.claude_pack(db, class_group_id=iek.class_group_id, request="exercises")
    assert "Λίστες και slicing" in group_text and "Ασκήσεις 1 έως 4" in group_text


def test_files_backup_roundtrip(settings, initialized, factory, memkeyring):  # noqa: F811
    drive = FakeDrive()
    drive_backup.set_passphrase(PASS)
    drive_backup.setup(factory, drive)
    with factory() as s:
        m = mat.add_material(s, settings, data=b"secret notes", file_name="n.txt").material
        s.commit()
        path = mat.material_path(settings, m)
    r = drive_backup.upload_files(settings, factory, drive)
    assert r.uploaded == 1 and r.failed == 0
    blob = next(iter(drive.data.values()))
    assert b"secret notes" not in blob
    assert drive_backup.upload_files(settings, factory, drive).uploaded == 0  # ήδη ανέβηκε
    assert drive_backup.plan_remote_retention(drive.list("folder1")) == []  # ποτέ δεν σβήνονται
    path.unlink()
    restored, present = drive_backup.restore_files(settings, factory, PASS, drive)
    assert (restored, present) == (1, 0) and path.read_bytes() == b"secret notes"


def test_material_pages(synced):  # noqa: F811
    client, _f, _cal = synced
    page = client.get("/").text
    sid = re.search(r'/students/(\d+)', client.get("/students").text).group(1)
    r = client.post("/materials/upload", data={"kind": "notes", "target": f"s:{sid}",
                                               "back": f"/students/{sid}"},
                    files=[("files", ("Σημειώσεις.pdf", b"%PDF-1.4 test", "application/pdf")),
                           ("files", ("ask.py", b"x = 1", "text/x-python"))])
    assert "Ανέβηκαν 2 αρχεία" in r.text and "Σημειώσεις" in r.text
    lib = client.get("/materials?q=σημειωσεις").text
    mid = re.search(r'/materials/(\d+)"', lib).group(1)
    f = client.get(f"/materials/{mid}/file")
    assert f.status_code == 200 and f.headers["content-type"].startswith("application/pdf")
    assert "inline" in f.headers["content-disposition"]
    assert "attachment" in client.get(f"/materials/{mid}/file?download=1").headers[
        "content-disposition"]
    r = client.post("/materials/upload", data={"kind": "other"},
                    files=[("files", ("bad.exe", b"MZ", "application/octet-stream"))])
    assert "δεν επιτρέπονται" in r.text
    pack = client.get(f"/claude-pack?student={sid}&request_kind=notes&topic=λεξικά").text
    assert "λεξικά" in pack and "Αντιγραφή" in pack
    lid = re.search(r'/lessons/(\d+)"><strong>', page).group(1)
    r = client.post("/materials/attach", data={"mid": mid, "lesson_id": lid,
                                               "back": f"/lessons/{lid}"})
    assert "συνδέθηκε με το μάθημα" in r.text
    client.post(f"/materials/{mid}/archive")
    assert "αρχείο" in client.get(f"/materials/{mid}").text
