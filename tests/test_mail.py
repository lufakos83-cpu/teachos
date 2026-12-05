"""Βήμα 17: email από το Gmail, πρόχειρα, σύνοψη μαθήματος, επαφές."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.modules.directory.models import Guardian
from app.modules.mail import service as ml
from app.modules.mail.models import OutgoingEmail
from app.modules.notify.models import LessonSend
from app.modules.schedule import service as sch
from tests.test_schedule import NOW, _lesson, cal, db  # noqa: F401
from tests.test_schedule_web import memkeyring, synced  # noqa: F401

H = timedelta(hours=1)


class FakeSmtp:
    def __init__(self, fail: bool = False):
        self.sent, self.fail = [], fail

    def __call__(self, msg):
        if self.fail:
            raise ml.MailError("Το Gmail δεν δέχτηκε τον κωδικό.")
        self.sent.append(msg)


def _configure(db, mode="review"):  # noqa: F811
    ml.save_settings(db, address="you@example.com", from_name="TeachOS",
                     signature="Κωνσταντίνος", modes={"lesson_summary": mode}, push=True)
    sch.set_setting(db, "mail.since", (NOW - 24 * H).isoformat())


def _ef(db, cal, email="ef@example.com", minor=False):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    ef = _lesson(db, "ef")
    ef.student.email = email
    ef.student.is_minor = minor
    db.flush()
    return ef


def test_lesson_summary_review_then_send(db, cal):  # noqa: F811
    _configure(db)
    ef = _ef(db, cal)
    after = NOW + 8 * H  # το μάθημα 17:00 έχει τελειώσει
    assert ml.run(db, FakeSmtp(), None, after) == ([], 0)  # χωρίς σημείωση, τίποτα
    sch.save_note(db, ef.id, "Λεξικά και items()", "Ασκήσεις 3 έως 5")
    new, sent = ml.run(db, FakeSmtp(), None, after)
    assert len(new) == 1 and sent == 0
    d = new[0]
    assert d.to_addr == "ef@example.com" and d.status == "draft"
    assert "Γεια σου Δανάη" in d.body and "Ασκήσεις 3 έως 5" in d.body and "Λεξικά" in d.body
    assert ml.run(db, FakeSmtp(), None, after)[0] == []  # όχι δεύτερο πρόχειρο
    smtp = FakeSmtp()
    ml.update_draft(db, d.id, to_addr=d.to_addr, subject="Σήμερα", body=d.body + "\nΚαλή συνέχεια")
    ml.send(db, d.id, smtp)
    msg = smtp.sent[0]
    assert msg["Subject"] == "Σήμερα" and "you@example.com" in msg["From"]
    assert "Καλή συνέχεια" in msg.get_content()
    assert db.scalar(select(LessonSend).where(LessonSend.lesson_id == ef.id)).channel == "email"
    assert ml.drafts(db) == []


def test_minor_goes_to_guardian_and_auto(db, cal):  # noqa: F811
    _configure(db, mode="auto")
    ef = _ef(db, cal, email="paidi@example.com", minor=True)
    db.add(Guardian(student_id=ef.student_id, full_name="Μαρία Π.", relation="μητέρα",
                    email="maria@example.com"))
    sch.save_note(db, ef.id, "Βρόχοι", "")
    db.flush()
    db.refresh(ef.student)
    smtp = FakeSmtp()
    new, sent = ml.run(db, smtp, None, NOW + 8 * H)
    assert sent == 1 and new == []
    msg = smtp.sent[0]
    assert "maria@example.com" in msg["To"] and "Καλησπέρα σας" in msg.get_content()
    assert "paidi@example.com" not in msg["To"]


def test_quiet_hours_and_failure(db, cal):  # noqa: F811
    _configure(db, mode="auto")
    ef = _ef(db, cal)
    sch.save_note(db, ef.id, "Συναρτήσεις", "")
    night = NOW + 11 * H  # 23:00
    smtp = FakeSmtp()
    _new, sent = ml.run(db, smtp, None, night)
    assert sent == 0 and not smtp.sent  # περιμένει το πρωί
    row = db.scalar(select(OutgoingEmail))
    with pytest.raises(ml.MailError):
        ml.send(db, row.id, FakeSmtp(fail=True))
    assert row.status == "failed" and "κωδικό" in row.error
    ml.send(db, row.id, smtp)  # ξαναδοκιμή
    assert row.status == "sent"


def test_old_lessons_not_backfilled(db, cal):  # noqa: F811
    ef = _ef(db, cal)
    sch.save_note(db, ef.id, "Λίστες", "")
    ml.save_settings(db, address="you@example.com", from_name="Κ", signature="Κ",
                     modes={"lesson_summary": "review"}, push=False)  # since = τώρα (Δεκέμβριος)
    assert ml.run(db, FakeSmtp(), None, NOW + 8 * H)[0] == []


def test_password_in_keyring(memkeyring):  # noqa: F811
    assert not ml.has_password()
    with pytest.raises(ml.MailError):
        ml.save_password("short")
    ml.save_password("abcd efgh ijkl mnop")
    assert ml.get_password() == "abcdefghijklmnop"
    ml.forget_password()
    assert not ml.has_password()


def test_web_pages(synced, memkeyring):  # noqa: F811
    client, factory, _cal = synced
    smtp = FakeSmtp()
    client.app.state.mail_sender = smtp
    assert client.get("/mail").status_code == 200
    r = client.post("/mail/settings", data={"address": "you@example.com", "from_name": "Κ.",
                                            "signature": "Κ.", "mode_lesson_summary": "review",
                                            "password": "abcd efgh ijkl mnop", "push": "1"})
    assert r.status_code == 200 and "φυλάχτηκε" in r.text
    page = client.get("/mail/settings")
    assert "αποθηκευμένος" in page.text and "abcd" not in page.text
    client.post("/mail/test")
    assert smtp.sent and "δοκιμαστικό" in smtp.sent[-1]["Subject"]
    client.post("/mail/contacts", data={"name": "Ελένη", "email": "eleni@example.com",
                                        "relation": "σύζυγος"})
    with factory() as s:
        cid = ml.contacts(s)[0].id
    assert "Ελένη (σύζυγος)" in client.get("/mail/new").text
    client.post("/mail/new", data={"to": f"c:{cid}", "subject": "Λογαριασμοί",
                                   "body": "Η ΔΕΗ λήγει την Παρασκευή.", "action": "draft"})
    page = client.get("/mail")
    assert "Λογαριασμοί" in page.text and 'class="badge">1<' in page.text
    with factory() as s:
        mid = ml.drafts(s)[0].id
    client.post(f"/mail/{mid}/save", data={"to_addr": "eleni@example.com", "subject": "Λογαριασμοί",
                                           "body": "Η ΔΕΗ λήγει αύριο.", "action": "send"})
    assert "λήγει αύριο" in smtp.sent[-1].get_content()
    assert "Λογαριασμοί" in client.get("/mail/sent").text


def test_claude_draft_and_send(db, cal, settings, monkeypatch):  # noqa: F811
    from app.integrations.connector import data

    _configure(db)
    ef = _ef(db, cal, email="paidi@example.com", minor=True)
    db.add(Guardian(student_id=ef.student_id, full_name="Μαρία Π.", relation="μητέρα",
                    email="maria@example.com"))
    c = ml.save_contact(db, None, name="Ελένη", email="eleni@example.com", relation="σύζυγος")
    db.commit()
    db.refresh(ef.student)
    listed = data.mail_contacts(db)
    assert listed["επαφές"][0]["όνομα"] == "Ελένη" and "eleni" not in str(listed)
    out = data.draft_email(db, settings, subject="Αλλαγή ώρας", body="Την Πέμπτη στις 19:00.",
                           student_id=ef.student_id)
    assert out["προς"] == "κηδεμόνας του/της Δανάη" and "maria" not in str(out)
    assert "έγκριση" in out["κατάσταση"]
    row = db.get(OutgoingEmail, out["email_id"])
    assert row.to_addr == "maria@example.com" and row.created_by == "claude"
    assert row.body.endswith("Κωνσταντίνος")
    # απευθείας αποστολή μόνο με άδεια
    smtp = FakeSmtp()
    monkeypatch.setattr(ml, "default_sender", lambda s: smtp)
    monkeypatch.setattr(ml, "has_password", lambda: True)
    out = data.draft_email(db, settings, subject="Ψώνια", body="Πάρε γάλα.", contact_id=c.id,
                           send_now=True)
    assert "έγκριση" in out["κατάσταση"] and not smtp.sent
    sch.set_setting(db, "mail.claude_send", "1")
    out = data.draft_email(db, settings, subject="Ψώνια", body="Πάρε γάλα.", contact_id=c.id,
                           send_now=True)
    assert out["κατάσταση"] == "στάλθηκε" and "eleni@example.com" in smtp.sent[0]["To"]
    with pytest.raises(ValueError):
        data.draft_email(db, settings, subject="Χ", body="Χ", contact_id=c.id,
                         address="x@example.com")


def test_attachments(db, settings):  # noqa: F811
    from app.modules.materials import service as mat

    _configure(db)
    m = mat.add_material(db, settings, data=b"print(1)\n", file_name="lists.py", kind="notes").material
    row = ml.create_draft(db, to_addr="eleni@example.com", subject="Αρχεία", body="Δες τα.")
    ml.attach_material(db, row.id, m.id)
    ml.attach_material(db, row.id, m.id)  # όχι διπλό
    up = ml.attach_upload(db, settings, row.id, "C:\\Users\\k\\λογαριασμός ΔΕΗ.pdf", b"%PDF-1.4 x")
    assert up.file_name == "C__Users_k_λογαριασμός ΔΕΗ.pdf" or up.file_name.endswith("ΔΕΗ.pdf")
    assert len(ml.attachments(db, row.id)) == 2
    with pytest.raises(ml.MailError):
        ml.attach_upload(db, settings, row.id, "big.bin", b"x" * (ml.MAX_ATTACH + 1))
    smtp = FakeSmtp()
    ml.send(db, row.id, smtp, settings)
    names = [p.get_filename() for p in smtp.sent[0].iter_attachments()]
    assert "lists.py" in names and any(n.endswith("ΔΕΗ.pdf") for n in names)
    pdf = next(p for p in smtp.sent[0].iter_attachments() if p.get_filename().endswith(".pdf"))
    assert pdf.get_content_type() == "application/pdf" and pdf.get_content() == b"%PDF-1.4 x"
    with pytest.raises(ml.MailError):  # σταλμένο: δεν αλλάζει
        ml.attach_material(db, row.id, m.id)


def test_web_attachments(synced, memkeyring):  # noqa: F811
    client, factory, _cal = synced
    smtp = FakeSmtp()
    client.app.state.mail_sender = smtp
    client.post("/mail/settings", data={"address": "you@example.com", "from_name": "Κ.",
                                        "signature": "Κ.", "mode_lesson_summary": "review",
                                        "password": "abcd efgh ijkl mnop"})
    client.post("/mail/new", data={"to": "other", "other": "x@example.com", "subject": "Με αρχείο",
                                   "body": "Συνημμένο.", "action": "draft"},
                files={"files": ("notes.txt", b"hello", "text/plain")})
    page = client.get("/mail")
    assert "notes.txt" in page.text and "+ Επισύναψη" in page.text
    with factory() as s:
        d = ml.drafts(s)[0]
        att = ml.attachments(s, d.id)[0]
    client.post(f"/mail/{d.id}/attach", files={"files": ("b.txt", b"bb", "text/plain")})
    client.post(f"/mail/attachment/{att.id}/remove")
    client.post(f"/mail/{d.id}/save", data={"to_addr": "x@example.com", "subject": "Με αρχείο",
                                            "body": "Συνημμένο.", "action": "send"})
    names = [p.get_filename() for p in smtp.sent[-1].iter_attachments()]
    assert names == ["b.txt"]


def test_household_for_claude(db, settings):  # noqa: F811
    import io

    from openpyxl import load_workbook

    from app.integrations.connector import data
    from app.modules.household import service as hh

    _configure(db)
    hh.save_recurring(db, None, kind="expense", name="ΔΕΗ", amount="170", category_id=None,
                      every_months=1, due_day=20, start_month="2026-12")
    c = ml.save_contact(db, None, name="Ελένη", email="eleni@example.com", relation="σύζυγος")
    db.commit()
    with pytest.raises(PermissionError):
        data.household_month(db, "2026-12")
    with pytest.raises(PermissionError):
        data.draft_email(db, settings, subject="Έξοδα", body="Τα έξοδα.", contact_id=c.id,
                         attach_budget_month="2026-12")
    assert ml.drafts(db) == []  # τίποτα μισό
    sch.set_setting(db, hh.CLAUDE_KEY, "1")
    m = data.household_month(db, "2026-12")
    assert m["έξοδα"][0]["όνομα"] == "ΔΕΗ" and "170" in m["έξοδα"][0]["αναμενόμενο"]
    out = data.draft_email(db, settings, subject="Έξοδα Δεκεμβρίου", body="Σου στέλνω τα έξοδα.",
                           contact_id=c.id, attach_budget_month="2026-12")
    assert out["συνημμένα"] == ["Οικονομικά Δεκέμβριος 2026.xlsx"]
    smtp = FakeSmtp()
    ml.send(db, out["email_id"], smtp, settings)
    part = next(smtp.sent[0].iter_attachments())
    wb = load_workbook(io.BytesIO(part.get_content()))
    values = [c.value for row in wb.active.iter_rows() for c in row]
    assert "ΔΕΗ" in values and 170 in values


def test_sheet_xlsx_and_toggle(synced):  # noqa: F811
    client, factory, _cal = synced
    r = client.get("/budget/sheet.xlsx?m=2026-12")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    client.post("/budget/claude", data={"on": "1"})
    from app.modules.household import service as hh

    with factory() as s:
        assert hh.claude_can_read(s)
    client.post("/budget/claude", data={})
    with factory() as s:
        assert not hh.claude_can_read(s)
    assert "Πρόσβαση του Claude" in client.get("/budget/setup").text
