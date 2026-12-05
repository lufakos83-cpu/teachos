"""Βήμα 19: υπενθυμίσεις με ειδοποίηση στο κινητό."""

from __future__ import annotations

from datetime import datetime, timedelta

from app.integrations.connector import data
from app.modules.reminders import service as rem
from app.modules.schedule import service as sch


class Sender:
    def __init__(self):
        self.sent = []

    def __call__(self, sub, payload):
        self.sent.append(payload)


def _sub(db):
    from app.modules.notify.models import PushSubscription

    db.add(PushSubscription(endpoint="https://push.example/1", p256dh="k", auth="a"))
    db.flush()


def test_add_board_push_and_actions(factory, monkeypatch):
    now = datetime(2026, 12, 7, 8, 0)  # 10:00 ώρα Ελλάδας
    monkeypatch.setattr(sch, "utc_now", lambda: now)
    with factory() as db:
        _sub(db)
        r = rem.add(db, text="Κεφάλαιο 4 στον επιβλέποντα",
                    due_at=rem.to_utc(datetime(2026, 12, 7, 11, 0)))
        later = rem.add(db, text="ΚΤΕΟ", due_at=rem.to_utc(datetime(2026, 12, 20, 9, 0)))
        old = rem.add(db, text="Παλιά", due_at=now - timedelta(minutes=5))
        b = rem.board(db, now)
        assert [x.text for x in b.today] == ["Κεφάλαιο 4 στον επιβλέποντα"]
        assert [x.text for x in b.overdue] == ["Παλιά"] and b.upcoming[0].id == later.id
        assert rem.when_label(r, now) == "σήμερα 11:00"
        snd = Sender()
        assert rem.run(db, snd, now) == 1  # μόνο η παλιά, ήρθε η ώρα της
        assert snd.sent[0]["title"] == "Παλιά" and snd.sent[0]["actions"][0]["title"] == "Έγινε"
        assert rem.run(db, snd, now) == 0  # όχι δεύτερη φορά
        assert rem.run(db, snd, now + timedelta(hours=1, minutes=1)) == 1  # 11:01
        rem.complete(db, old.id)
        assert old.done_at is not None
        rem.snooze(db, r.id, minutes=60)
        assert r.notified_at is None and r.due_at == now + timedelta(minutes=60)
        rem.snooze(db, r.id, tomorrow=True)
        assert sch.local(r.due_at).strftime("%d %H:%M") == "08 09:00"


def test_repeating(factory, monkeypatch):
    now = datetime(2026, 12, 31, 10, 0)
    monkeypatch.setattr(sch, "utc_now", lambda: now)
    with factory() as db:
        m = rem.add(db, text="Ενοίκιο", repeat="monthly",
                    due_at=rem.to_utc(datetime(2026, 12, 31, 9, 0)))
        rem.complete(db, m.id)
        assert m.done_at is None and sch.local(m.due_at).strftime("%Y-%m-%d %H:%M") == \
            "2027-01-31 09:00"
        w = rem.add(db, text="Αναφορά", repeat="weekdays",
                    due_at=rem.to_utc(datetime(2027, 1, 1, 9, 0)))  # Παρασκευή
        now2 = datetime(2027, 1, 1, 8, 0)
        monkeypatch.setattr(sch, "utc_now", lambda: now2)
        rem.complete(db, w.id)
        assert sch.local(w.due_at).strftime("%a %H:%M") == "Mon 09:00"


def test_claude_tools(factory):
    with factory() as db:
        out = data.add_reminder(db, text="Να πάρω τηλέφωνο τον λογιστή", when="2030-03-02T10:30",
                                area="Σπίτι")
        assert "2/3 10:30" in out["πότε"]
        r = rem.get(db, out["reminder_id"])
        assert r.created_by == "claude" and sch.local(r.due_at).strftime("%H:%M") == "10:30"
        listed = data.list_reminders(db, 90)
        assert listed["επόμενες"] == [] or isinstance(listed["επόμενες"], list)
        import pytest

        with pytest.raises(ValueError):
            data.add_reminder(db, text="x", when="αύριο")


def test_pages(logged_in, factory):
    client = logged_in
    assert client.get("/reminders").status_code == 200
    soon = sch.local(sch.utc_now() - timedelta(minutes=1))
    client.post("/reminders", data={"text": "Δοκιμή", "day": soon.date().isoformat(),
                                    "time": soon.strftime("%H:%M"), "repeat": "none"})
    home = client.get("/")
    assert "Δοκιμή" in home.text and "Υπενθυμίσεις" in home.text and 'class="badge">1<' in home.text
    with factory() as db:
        rid = rem.board(db).overdue[0].id
    r = client.post(f"/reminders/{rid}/snooze", data={"how": "60"},
                    headers={"X-TeachOS-Action": "1"})
    assert r.json() == {"ok": True}
    client.post(f"/reminders/{rid}/done")
    with factory() as db:
        assert rem.board(db).attention == 0
    page = client.get(f"/reminders?edit={rid}")
    assert page.status_code == 200
