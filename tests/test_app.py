"""Εγκατάσταση, σύνδεση, σελίδες, audit log."""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import select

from app import cli, services
from app.core.models import AuditLog
from app.core.security import LoginThrottle
from tests.conftest import PASSWORD


def test_init_creates_db_wal_and_first_backup(initialized):
    assert initialized.db_path.exists()
    con = sqlite3.connect(initialized.db_path)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        con.close()
    assert services.backup_health(initialized).last_ok_at is not None


def test_init_is_idempotent(initialized, capsys):
    assert cli.main(["init", "--password", PASSWORD]) == 0
    assert "υπάρχει ήδη" in capsys.readouterr().out


def test_doctor_reports_ok(initialized):
    assert cli.main(["doctor"]) == 0


def test_doctor_detects_missing_db(settings):
    assert cli.main(["doctor"]) == 1


def test_short_password_rejected(settings):
    assert cli.main(["init", "--password", "short"]) == 1


def test_health_is_public(client):
    assert client.get("/health").json()["status"] == "ok"


def test_dashboard_requires_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_wrong_password(client):
    r = client.post("/login", data={"username": "kostas", "password": "lathos-kodikos"})
    assert r.status_code == 401
    assert "Λάθος" in r.text


def test_login_and_dashboard(logged_in):
    r = logged_in.get("/")
    assert r.status_code == 200
    assert "Τελευταίο επιτυχημένο backup" in r.text


def test_manual_backup_from_web(logged_in, initialized):
    before = len(list(initialized.backup_dir.glob("*.db.gz")))
    r = logged_in.post("/backup")
    assert r.status_code == 200
    assert "Backup ολοκληρώθηκε" in r.text
    assert len(list(initialized.backup_dir.glob("*.db.gz"))) == before + 1


def test_api_status(logged_in):
    data = logged_in.get("/api/v1/status").json()
    assert data["backup"]["stale"] is False


def test_logout(logged_in):
    logged_in.post("/logout")
    assert logged_in.get("/", follow_redirects=False).status_code == 303


def test_audit_log_records_and_is_append_only(factory):
    with factory() as s:
        actions = [a.action for a in s.scalars(select(AuditLog))]
    assert "admin.create" in actions
    assert "backup.ok" in actions
    with factory() as s, pytest.raises(Exception, match="append-only"):
        s.execute(AuditLog.__table__.delete())
        s.commit()


def test_login_throttle_locks_after_five_failures():
    t = [0.0]
    throttle = LoginThrottle(clock=lambda: t[0])
    for _ in range(5):
        throttle.fail()
    assert throttle.is_locked()
    t[0] = 301
    assert not throttle.is_locked()
