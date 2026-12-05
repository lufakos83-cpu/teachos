"""Backup και επαναφορά: οι εγγυήσεις που ζήτησες."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app import cli
from app.core.backup import (
    STATUS_OK,
    STATUS_SUSPECT,
    BackupError,
    create_backup,
    list_backups,
    plan_retention,
    restore_backup,
    verify_backup,
)


def make_db(path, rows=20):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS payment (id INTEGER PRIMARY KEY, cents INTEGER)")
    con.execute("DELETE FROM payment")
    con.executemany("INSERT INTO payment (cents) VALUES (?)", [(2500,)] * rows)
    con.commit()
    con.close()


def count(path):
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT COUNT(*) FROM payment").fetchone()[0]
    finally:
        con.close()


def test_backup_is_verified_and_restorable(tmp_path):
    db, bdir = tmp_path / "t.db", tmp_path / "b"
    make_db(db, 20)
    info = create_backup(db, bdir)
    assert info.status == STATUS_OK
    assert info.row_counts["payment"] == 20
    assert verify_backup(info)["payment"] == 20


def test_never_overwrites_existing_backup(tmp_path):
    db, bdir = tmp_path / "t.db", tmp_path / "b"
    make_db(db)
    moment = datetime(2026, 11, 27, 2, 0, tzinfo=UTC)
    first = create_backup(db, bdir, now=moment)
    original = first.path.read_bytes()
    second = create_backup(db, bdir, now=moment)  # ίδια χρονική στιγμή
    assert second.path != first.path
    assert first.path.read_bytes() == original
    assert len(list_backups(bdir)) == 2


def test_sudden_data_loss_is_flagged_suspect(tmp_path):
    db, bdir = tmp_path / "t.db", tmp_path / "b"
    make_db(db, 20)
    create_backup(db, bdir)
    make_db(db, 3)  # χάθηκαν 17 από 20 πληρωμές
    info = create_backup(db, bdir)
    assert info.status == STATUS_SUSPECT
    assert "payment" in info.message


def test_corrupted_backup_is_detected(tmp_path):
    db, bdir = tmp_path / "t.db", tmp_path / "b"
    make_db(db)
    info = create_backup(db, bdir)
    data = bytearray(info.path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    info.path.write_bytes(bytes(data))
    with pytest.raises(BackupError):
        verify_backup(info)


def test_corrupted_database_is_not_backed_up_as_good(tmp_path):
    db, bdir = tmp_path / "t.db", tmp_path / "b"
    db.write_bytes(b"this is not a sqlite database at all" * 100)
    with pytest.raises(BackupError):
        create_backup(db, bdir)
    assert list_backups(bdir) == []


def test_restore_keeps_previous_database(tmp_path):
    db, bdir = tmp_path / "t.db", tmp_path / "b"
    make_db(db, 20)
    info = create_backup(db, bdir)
    make_db(db, 5)
    previous = restore_backup(info, db)
    assert count(db) == 20
    assert previous is not None and count(previous) == 5


def test_restore_refuses_corrupted_backup_and_leaves_db_untouched(tmp_path):
    db, bdir = tmp_path / "t.db", tmp_path / "b"
    make_db(db, 20)
    info = create_backup(db, bdir)
    info.path.write_bytes(b"garbage")
    make_db(db, 7)
    with pytest.raises(BackupError):
        restore_backup(info, db)
    assert count(db) == 7


def test_retention_keeps_recent_and_never_last_three(tmp_path):
    db, bdir = tmp_path / "t.db", tmp_path / "b"
    make_db(db)
    now = datetime(2026, 11, 27, 2, 0, tzinfo=UTC)
    for days in range(0, 400, 1):
        create_backup(db, bdir, now=now - timedelta(days=days))
    backups = list_backups(bdir)
    doomed = {b.path for b in plan_retention(backups, now)}
    kept = [b for b in backups if b.path not in doomed]
    newest_three = {b.path for b in backups[:3]}
    assert newest_three.isdisjoint(doomed)
    # 14 ημερήσια + ~8 εβδομαδιαία + ~12 μηνιαία, με επικαλύψεις
    assert 20 <= len(kept) <= 34
    assert all(now - b.created_at <= timedelta(days=372) for b in kept)


def test_retention_never_deletes_suspect(tmp_path):
    db, bdir = tmp_path / "t.db", tmp_path / "b"
    make_db(db, 20)
    old = datetime(2025, 1, 1, tzinfo=UTC)
    create_backup(db, bdir, now=old)
    make_db(db, 1)
    suspect = create_backup(db, bdir, now=old + timedelta(hours=1))
    assert suspect.status == STATUS_SUSPECT
    doomed = plan_retention(list_backups(bdir), datetime(2026, 11, 27, tzinfo=UTC))
    assert suspect.path not in {b.path for b in doomed}


def test_cli_backup_and_restore_roundtrip(initialized, capsys):
    assert cli.main(["backup"]) == 0
    name = list_backups(initialized.backup_dir)[0].path.name
    assert cli.main(["restore", name, "--yes"]) == 0
    assert "Η επαναφορά ολοκληρώθηκε" in capsys.readouterr().out
