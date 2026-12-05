"""Βήμα 5: κρυπτογραφημένο backup στο Drive (με ψεύτικο Drive)."""

from __future__ import annotations

import pytest

from app import services
from app.core.crypto import CryptoError, decrypt, encrypt
from app.integrations import drive_backup as db_
from app.integrations import google
from app.modules.schedule import service as sch
from tests.test_schedule_web import memkeyring  # noqa: F401

PASS = "μυστικός-κωδικός-backup"


class FakeDrive:
    def __init__(self):
        self.files: dict[str, dict] = {}
        self.data: dict[str, bytes] = {}
        self.n = 0

    def ensure_folder(self, name):
        return "folder1"

    def upload(self, folder_id, name, data, props):
        self.n += 1
        fid = f"f{self.n}"
        self.files[fid] = {"id": fid, "name": name, "appProperties": props, "size": len(data),
                           "createdTime": f"2026-{(self.n - 1) // 28 + 1:02d}-"
                                          f"{(self.n - 1) % 28 + 1:02d}T02:00:00Z"}
        self.data[fid] = data
        return fid

    def list(self, folder_id):
        return sorted(self.files.values(), key=lambda f: f["createdTime"], reverse=True)

    def download(self, file_id):
        return self.data[file_id]

    def delete(self, file_id):
        del self.files[file_id]


def test_encrypt_roundtrip():
    blob = encrypt(b"data" * 100, PASS)
    assert b"data" not in blob and decrypt(blob, PASS) == b"data" * 100
    with pytest.raises(CryptoError):
        decrypt(blob, PASS + "x")
    with pytest.raises(CryptoError):
        encrypt(b"x", "κοντός")
    with pytest.raises(CryptoError):
        decrypt(b"not a backup", PASS)
    tampered = bytearray(blob)
    tampered[-1] ^= 1
    with pytest.raises(CryptoError):
        decrypt(bytes(tampered), PASS)


def test_retention_plan():
    files = [{"id": str(i), "createdTime": f"2026-{1 + i // 10:02d}-{1 + i % 10:02d}T02:00:00Z",
              "appProperties": {"teachos": "1"}} for i in range(60)]
    files.append({"id": "foreign", "createdTime": "2020-01-01T00:00:00Z"})
    delete = {f["id"] for f in db_.plan_remote_retention(files)}
    keep = {f["id"] for f in files} - delete
    assert "foreign" in keep  # δεν αγγίζουμε ό,τι δεν είναι δικό μας
    newest = sorted(files[:60], key=lambda f: f["createdTime"], reverse=True)
    assert {f["id"] for f in newest[:30]} <= keep
    assert len(delete) > 0


def test_upload_download_restore(settings, initialized, factory, memkeyring, tmp_path):  # noqa: F811
    drive = FakeDrive()
    assert db_.upload_latest(settings, factory, drive) is None  # δεν έχει ρυθμιστεί
    with factory() as s:
        assert "drive-setup" in sch.get_setting(s, db_.LAST_ERROR_KEY)
    db_.set_passphrase(PASS)
    db_.setup(factory, drive)
    services.run_backup(settings, factory, kind="manual")
    r = db_.upload_latest(settings, factory, drive)
    assert r and not r.skipped and len(drive.files) == 1
    assert db_.upload_latest(settings, factory, drive).skipped  # ήδη ανεβασμένο
    blob = next(iter(drive.data.values()))
    assert b"SQLite" not in blob and blob.startswith(b"TOSB1")
    # κατέβασμα σε νέο φάκελο backups, σαν σε καινούριο υπολογιστή
    other = settings.__class__(data_dir=tmp_path / "new", host="x", port=1, ai_provider="null")
    other.ensure_dirs()
    path = db_.download(other, factory, r.name, PASS, drive)
    from app.core.backup import list_backups, verify_backup
    info = next(b for b in list_backups(other.backup_dir) if b.path == path)
    assert verify_backup(info)
    with pytest.raises(CryptoError):
        db_.download(other, factory, r.name, "λάθος-κωδικός-123", drive)


def test_health_and_doctor(settings, initialized, factory, memkeyring):  # noqa: F811
    h = db_.health(factory)
    assert not h.configured and not h.stale
    names = [c.name for c in services.doctor(settings)]
    assert "Backup στο Drive" in names


def test_scopes(memkeyring):  # noqa: F811
    class Creds:
        refresh_token, client_id, client_secret = "r", "id", "sec"
        token_uri = "https://oauth2.googleapis.com/token"
        scopes = (google.CALENDAR_READ,)
        granted_scopes = None

    google.save_credentials(Creds())
    assert google.missing_scopes() == [google.CALENDAR_WRITE, google.DRIVE_FILE]
    assert not db_.drive_scope_granted()
    Creds.granted_scopes = google.SCOPES
    google.save_credentials(Creds())
    assert google.missing_scopes() == [] and db_.drive_scope_granted()


def test_stored_client_config(memkeyring):  # noqa: F811
    assert google.stored_client_config() is None

    class Creds:
        refresh_token, client_id, client_secret = "r", "cid", "sec"
        token_uri = "https://oauth2.googleapis.com/token"
        scopes, granted_scopes = (google.CALENDAR_READ,), None

    google.save_credentials(Creds())
    cfg = google.stored_client_config()["installed"]
    assert cfg["client_id"] == "cid" and cfg["client_secret"] == "sec"
