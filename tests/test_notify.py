"""Βήμα 13: ειδοποιήσεις και αποστολή εργασίας."""

from __future__ import annotations

from datetime import date, timedelta

from app.modules.directory.models import Student
from app.modules.finance import service as fin
from app.modules.notify import service as ntf
from app.modules.notify.models import NotificationLog, PushSubscription
from app.modules.schedule import service as sch
from tests.test_schedule import NOW, _lesson, cal, db  # noqa: F401
from tests.test_schedule_web import memkeyring, synced  # noqa: F401

H = timedelta(hours=1)


class FakeSender:
    def __init__(self, gone: bool = False):
        self.sent, self.gone = [], gone

    def __call__(self, sub, payload):
        if self.gone:
            raise ntf.Gone("410")
        self.sent.append(payload)


def _sub(db):  # noqa: F811
    return ntf.subscribe(db, {"endpoint": "https://fcm.googleapis.com/x",
                              "keys": {"p256dh": "p", "auth": "a"}}, "Κινητό")


def _setup(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    sch.complete_past_lessons(db, NOW)
    ef = _lesson(db, "ef")
    fin.set_start(db, agreement_id=ef.agreement_id, from_date=date(2026, 11, 1),
                  opening_minutes=0)
    db.flush()
    return ef


def test_rules(db, cal):  # noqa: F811
    ef = _setup(db, cal)
    keys = {n.key: n for n in ntf.compute(db, NOW)}
    pay = keys[f"pay_today:{ef.agreement_id}:2026-11-30"]
    assert "Δανάη" in pay.title and "17:00" in pay.body
    iek = _lesson(db, "iek")  # τελείωσε 10:50, το όριο είναι 2 ώρες
    assert f"note:{iek.id}" not in keys
    later = {n.key for n in ntf.compute(db, NOW + H)}
    assert f"note:{iek.id}" in later
    sch.save_note(db, iek.id, "Λίστες", "Ασκήσεις 1 έως 4")
    later = {n.key for n in ntf.compute(db, NOW + 3 * H)}
    assert f"note:{iek.id}" not in later and f"hw:{iek.id}" in later  # 10:50 + 4 ώρες
    ntf.mark_sent(db, iek.id, "other")
    assert f"hw:{iek.id}" not in {n.key for n in ntf.compute(db, NOW + 3 * H)}
    # πριν από την πρωινή ώρα δεν λέει τίποτα για πληρωμές
    early = sch.to_utc_naive(__import__("datetime").datetime(2026, 11, 30, 7, 0))
    assert not [n for n in ntf.compute(db, early) if n.kind == "pay_today"]


def test_run_dedupe_quiet_and_grouping(db, cal):  # noqa: F811
    _setup(db, cal)
    s = FakeSender()
    assert ntf.run(db, s, NOW) == 0  # καμία συσκευή ακόμη
    _sub(db)
    assert ntf.run(db, s, NOW) >= 1
    first = len(s.sent)
    assert ntf.run(db, s, NOW) == 0 and len(s.sent) == first  # δεν ξαναστέλνει
    night = NOW + 11 * H  # 23:00 τοπική
    assert ntf.prefs(db).quiet(sch.local(night).time())
    assert ntf.run(db, s, night) == 0
    many = [ntf.Notice(f"note:{i}", "missing_note", f"Σημείωση: Μαθητής {i}", "x") for i in range(4)]
    grouped = ntf.group(many)
    assert len(grouped) == 1 and "(4)" in grouped[0][0].title and len(grouped[0][1]) == 4


def test_gone_subscription_removed(db):  # noqa: F811
    _sub(db)
    ntf.deliver(db, ntf.test_notice(), FakeSender(gone=True))
    assert db.query(PushSubscription).count() == 0


def test_prefs_roundtrip(db):  # noqa: F811
    ntf.save_prefs(db, kinds=["overdue"], morning="09:00", quiet_from="23:00", quiet_to="07:30",
                   note_after_hours="1.5", homework_after_hours="6")
    p = ntf.prefs(db)
    assert p.kinds == {"overdue"} and p.note_after == timedelta(hours=1.5)
    assert p.quiet(__import__("datetime").time(23, 30)) and not p.quiet(__import__("datetime").time(8))


def test_send_links(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    ef = _lesson(db, "ef")
    st = db.get(Student, ef.student_id)
    st.phone = "694 123 4567"
    sch.save_note(db, ef.id, "Λεξικά", "Ασκήσεις 5 και 6")
    msg = ntf.homework_message(db, ef)
    assert msg.startswith("Γεια Δανάη!") and "Ασκήσεις 5 και 6" in msg
    assert ntf.send_link(db, ef, "whatsapp").startswith("https://wa.me/306941234567?text=")
    assert ntf.send_link(db, ef, "viber").startswith("viber://forward?text=")
    assert ntf.send_link(db, ef, "other") is None


def test_pages(synced, monkeypatch):  # noqa: F811
    client, factory, _cal = synced
    page = client.get("/notifications")
    assert page.status_code == 200 and "Ενεργοποίηση ειδοποιήσεων" in page.text
    r = client.post("/push/subscribe", json={"subscription": {
        "endpoint": "https://fcm.googleapis.com/abc", "keys": {"p256dh": "p", "auth": "a"}},
        "label": "Κινητό Android"})
    assert r.json() == {"ok": True}
    sender = FakeSender()
    client.app.state.push_sender = sender
    client.post("/notifications/test")
    assert sender.sent and sender.sent[0]["title"] == "TeachOS"
    assert "Κινητό Android" in client.get("/notifications").text
    client.post("/notifications/prefs", data={"kinds": ["overdue"], "morning": "09:00",
                                              "quiet_from": "22:00", "quiet_to": "08:00",
                                              "note_after_hours": "3",
                                              "homework_after_hours": "5"})
    with factory() as s:
        assert ntf.prefs(s).kinds == {"overdue"}
        from app.modules.schedule.models import Lesson

        lesson = s.query(Lesson).filter(Lesson.student_id.is_not(None)).first()
        sch.save_note(s, lesson.id, "Θέμα", "Εργασία Χ")
        s.commit()
        lid = lesson.id
    page = client.get(f"/lessons/{lid}")
    assert "Αποστολή εργασίας" in page.text and "Δεν έχει σταλεί" in page.text
    r = client.get(f"/lessons/{lid}/send/whatsapp", follow_redirects=False)
    assert r.headers["location"].startswith("https://wa.me/")
    assert "Στάλθηκε: WhatsApp" in client.get(f"/lessons/{lid}").text
    sw = client.get("/sw.js").text
    assert "showNotification" in sw and "notificationclick" in sw
    with factory() as s:
        assert s.query(NotificationLog).count() == 1
