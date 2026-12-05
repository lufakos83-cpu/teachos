"""Βήμα 2: σελίδες προγράμματος, σύνδεση Google (χωρίς internet)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import keyring
import pytest
from keyring.backend import KeyringBackend

from app.integrations import google
from app.modules.schedule import service as sch
from app.modules.schedule.calendar_source import FakeCalendarSource
from app.setup_data import load_setup
from tests.test_schedule import CSV, SETUP


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.data = {}

    def set_password(self, service, username, password):
        self.data[(service, username)] = password

    def get_password(self, service, username):
        return self.data.get((service, username))

    def delete_password(self, service, username):
        if (service, username) not in self.data:
            raise keyring.errors.PasswordDeleteError()
        del self.data[(service, username)]


@pytest.fixture
def memkeyring():
    old = keyring.get_keyring()
    kr = MemoryKeyring()
    keyring.set_keyring(kr)
    yield kr
    keyring.set_keyring(old)


@pytest.fixture
def synced(initialized, logged_in, tmp_path):
    from app.db import make_engine, make_session_factory
    from app.modules.imports import service as imp

    factory = make_session_factory(make_engine(initialized.db_path))
    with factory() as s:
        load_setup(s, SETUP)
        p = tmp_path / "m.csv"
        p.write_text(CSV, encoding="utf-8")
        imp.commit_preview(s, imp.validate_rows(s, imp.read_table(p), "m.csv"))
        s.commit()
    now_local = sch.local(sch.utc_now()).replace(tzinfo=None, second=0, microsecond=0)
    cal = FakeCalendarSource()
    cal.add("a", "Δανάη", now_local.replace(hour=23, minute=0), 30)
    cal.add("b", "Python", now_local.replace(hour=0, minute=10), 100)
    cal.add("c", "Οδοντίατρος", now_local + timedelta(days=1), 60)
    report = google.run_sync(factory, source=cal)
    assert report is not None and report.created == 2
    return logged_in, factory, cal


def test_credentials_roundtrip(memkeyring):
    class Creds:
        refresh_token, client_id, client_secret = "r", "id", "sec"
        token_uri, scopes = "https://oauth2.googleapis.com/token", google.SCOPES

    assert not google.is_connected()
    google.save_credentials(Creds())
    assert google.is_connected()
    stored = google.stored_credentials()
    assert stored["refresh_token"] == "r" and "token" not in stored
    assert len(memkeyring.data[(google.KEYRING_SERVICE, google.KEYRING_USER)]) < 1000
    google.disconnect()
    google.disconnect()  # δεύτερη φορά χωρίς σφάλμα
    assert not google.is_connected()


def test_sync_error_is_recorded(factory, memkeyring):
    assert google.run_sync(factory) is None
    with factory() as s:
        assert "σύνδεση" in sch.get_setting(s, sch.LAST_ERROR_KEY)


def test_dashboard_and_week(synced):
    client, _f, _cal = synced
    page = client.get("/").text
    assert "Δανάη" in page and "Python" in page
    assert "Οδοντίατρος" in page and "δεν αναγνωρίζω" in page
    assert "26,00 €" in page  # ΙΕΚ 2 × 13 €
    week = client.get("/week").text
    assert "ώρες διδασκαλίας" in week
    prev = client.get("/week?start=2020-01-06")
    assert prev.status_code == 200 and "Κενό" in prev.text


def test_cancel_from_page(synced):
    client, _factory, _cal = synced
    page = client.get("/").text
    lid = re.search(r'/lessons/(\d+)"><strong>Δανάη', page).group(1)
    r = client.post(f"/lessons/{lid}/action", data={"action": "cancel", "by": "teacher",
                                                   "reason": "ασθένεια"})
    assert "δεν χρεώνεται" in r.text
    assert "Αναπλήρωση για Δανάη" in client.get("/").text
    r = client.post(f"/lessons/{lid}/action", data={"action": "done"})
    assert "Αναπλήρωση για" not in client.get("/").text


def test_assign_title_page(synced):
    client, _f, _cal = synced
    page = client.get("/calendar/titles").text
    assert "Οδοντίατρος" in page
    client.post("/calendar/titles", data={"title": "Οδοντίατρος", "target": "ignore"})
    assert "Όλοι οι τίτλοι αναγνωρίζονται" in client.get("/calendar/titles").text


def test_manual_lesson_page(synced):
    client, _f, _cal = synced
    page = client.get("/lessons/new").text
    sid = re.search(r'value="s:(\d+)" *>Λέανδρος', page).group(1)
    r = client.post("/lessons/new", data={"target": f"s:{sid}", "day": "2026-10-05",
                                          "time": "18:00", "hours": "2"})
    assert "30,00 €" in r.text and "Έγινε" in r.text
    bad = client.post("/lessons/new", data={"target": "", "day": "x", "time": "", "hours": ""})
    assert bad.status_code == 422


def test_google_page_without_connection(logged_in, memkeyring):
    assert "google-connect" in logged_in.get("/google").text
    r = logged_in.post("/sync", data={"back": "/"})
    assert "σύνδεση" in r.text


def test_lesson_404(logged_in):
    assert logged_in.get("/lessons/999").status_code == 404


def test_scheduler_window_constants():
    assert sch.WINDOW_PAST == timedelta(days=14) and sch.WINDOW_FUTURE >= timedelta(days=28)
    assert isinstance(sch.utc_now(), datetime) and sch.utc_now().tzinfo is None


def test_dashboard_hero_and_note(synced):
    client, _f, _cal = synced
    page = client.get("/").text
    assert 'class="kpis"' in page
    week = client.get("/week").text
    assert 'class="week-grid"' in week and 'class="week-list"' in week
    lid = re.search(r'/lessons/(\d+)"><strong>Δανάη', page).group(1)
    r = client.post(f"/lessons/{lid}/action", data={"action": "note", "topic": "Συναρτήσεις",
                                                   "homework": "Άσκηση 5"})
    assert "Η σημείωση αποθηκεύτηκε" in r.text and "Συναρτήσεις" in r.text
    assert "✎" in client.get("/").text


def test_assign_lanes():
    from app.modules.schedule.routes import _assign_lanes
    t = lambda h, m=0: datetime(2026, 12, 1, h, m)  # noqa: E731
    es = [{"start": t(17), "end": t(18, 30)}, {"start": t(17, 30), "end": t(18, 30)},
          {"start": t(19), "end": t(20)}]
    _assign_lanes(es)
    assert [(e["lane"], e["lanes"]) for e in es] == [(0, 2), (1, 2), (0, 1)]


def test_schedule_page_with_fake_calendar(synced):
    client, _f, cal = synced
    client.app.state.calendar_source_factory = lambda: cal
    try:
        page = client.get("/schedule/new").text
        sid = re.search(r'value="s:(\d+)" *>Λέανδρος', page).group(1)
        r = client.post("/schedule/new", data={"target": f"s:{sid}", "day": "2099-01-05",
                                                   "time": "18:00", "hours": "2"})
        assert "μπήκε στο Google Calendar" in r.text
        assert cal.created[-1][0].title == "Χόρχε"
        r = client.post("/schedule/new", data={"target": f"s:{sid}", "day": "2099-01-05",
                                                   "time": "19:00", "hours": "1"})
        assert r.status_code == 409 and "πέφτει πάνω" in r.text
        r = client.post("/schedule/new", data={"target": f"s:{sid}", "day": "2099-01-05",
                                                   "time": "19:00", "hours": "1",
                                                   "allow_conflicts": "on"})
        assert "μπήκε στο Google Calendar" in r.text
    finally:
        client.app.state.calendar_source_factory = None


def test_schedule_page_without_write_scope(logged_in, memkeyring):
    page = logged_in.get("/schedule/new").text
    assert "δεν έχει ακόμη άδεια" in page
