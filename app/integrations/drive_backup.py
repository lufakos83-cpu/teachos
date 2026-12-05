"""Κρυπτογραφημένο αντίγραφο ασφαλείας στο Google Drive.

- Ανεβαίνει το πιο πρόσφατο καλό τοπικό backup (βάση + manifest σε ένα zip),
  κρυπτογραφημένο με τον κωδικό backup. Η Google βλέπει μόνο ακατανόητα bytes.
- Με το scope drive.file η εφαρμογή βλέπει και αγγίζει μόνο τα αρχεία που
  δημιούργησε η ίδια, όχι το υπόλοιπο Drive σου.
- Κανένα αρχείο δεν αντικαθίσταται: κάθε backup έχει δικό του όνομα.
- Διατήρηση: τα 30 πιο πρόσφατα και ένα ανά μήνα για 12 μήνες. Τα 3 τελευταία δεν
  σβήνονται ποτέ.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import keyring

from app.config import Settings
from app.core import audit
from app.core.backup import STATUS_OK, list_backups, manifest_for
from app.core.crypto import CryptoError, decrypt, encrypt
from app.integrations import google
from app.modules.schedule import service as sch

log = logging.getLogger("teachos.drive")

FOLDER_NAME = "TeachOS Backups"
FOLDER_KEY = "drive.folder_id"
LAST_UPLOAD_KEY = "drive.last_upload_at"
LAST_FILE_KEY = "drive.last_file"
LAST_ERROR_KEY = "drive.last_error"
PASSPHRASE_USER = "backup-passphrase"
KEEP_RECENT, KEEP_MONTHLY, KEEP_MIN = 30, 12, 3
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"


class DriveClient(Protocol):
    def ensure_folder(self, name: str) -> str: ...
    def upload(self, folder_id: str, name: str, data: bytes, props: dict) -> str: ...
    def list(self, folder_id: str) -> list[dict]: ...
    def download(self, file_id: str) -> bytes: ...
    def delete(self, file_id: str) -> None: ...


class GoogleDriveClient:
    def __init__(self, credentials):  # noqa: ANN001
        from googleapiclient.discovery import build

        self._svc = build("drive", "v3", credentials=credentials, cache_discovery=False)

    def ensure_folder(self, name: str) -> str:
        q = ("mimeType='application/vnd.google-apps.folder' and trashed=false "
             f"and name='{name}'")
        found = self._svc.files().list(q=q, fields="files(id)").execute().get("files", [])
        if found:
            return found[0]["id"]
        meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
        return self._svc.files().create(body=meta, fields="id").execute()["id"]

    def upload(self, folder_id: str, name: str, data: bytes, props: dict) -> str:
        from googleapiclient.http import MediaIoBaseUpload

        media = MediaIoBaseUpload(io.BytesIO(data), mimetype="application/octet-stream",
                                  resumable=len(data) > 5 * 1024 * 1024)
        body = {"name": name, "parents": [folder_id], "appProperties": props}
        return self._svc.files().create(body=body, media_body=media, fields="id").execute()["id"]

    def list(self, folder_id: str) -> list[dict]:
        out, token = [], None
        while True:
            resp = self._svc.files().list(
                q=f"'{folder_id}' in parents and trashed=false", pageToken=token,
                fields="nextPageToken, files(id, name, createdTime, size, appProperties)",
                orderBy="createdTime desc", pageSize=200).execute()
            out.extend(resp.get("files", []))
            token = resp.get("nextPageToken")
            if not token:
                return out

    def download(self, file_id: str) -> bytes:
        return self._svc.files().get_media(fileId=file_id).execute()

    def delete(self, file_id: str) -> None:
        self._svc.files().delete(fileId=file_id).execute()


# ---------- Κωδικός backup ----------

def set_passphrase(passphrase: str) -> None:
    encrypt(b"check", passphrase)  # ελέγχει το ελάχιστο μήκος
    keyring.set_password(google.KEYRING_SERVICE, PASSPHRASE_USER, passphrase)


def get_passphrase() -> str | None:
    try:
        return keyring.get_password(google.KEYRING_SERVICE, PASSPHRASE_USER)
    except Exception:  # noqa: BLE001
        return None


def drive_scope_granted() -> bool:
    data = google.stored_credentials() if google.is_connected() else None
    return bool(data and DRIVE_SCOPE in data.get("scopes", []))


def is_configured(s) -> bool:  # noqa: ANN001
    return bool(get_passphrase() and sch.get_setting(s, FOLDER_KEY) and drive_scope_granted())


def default_client() -> DriveClient:
    return GoogleDriveClient(google.load_credentials())


# ---------- Πακετάρισμα ----------

def pack(backup_path: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.write(backup_path, backup_path.name)
        z.write(manifest_for(backup_path), manifest_for(backup_path).name)
    return buf.getvalue()


def unpack(data: bytes, target_dir: Path) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        db_name = next(n for n in names if n.endswith(".db.gz"))
        for n in names:
            if "/" in n or "\\" in n or n.startswith("."):
                raise CryptoError("Ύποπτο όνομα αρχείου μέσα στο backup")
            dest = target_dir / n
            with open(dest, "xb") as f:  # ποτέ αντικατάσταση
                f.write(z.read(n))
    return target_dir / db_name


# ---------- Διατήρηση ----------

def plan_remote_retention(files: list[dict]) -> list[dict]:
    """Ποια αρχεία του Drive μπορούν να σβηστούν."""
    ours = sorted((f for f in files if (f.get("appProperties") or {}).get("teachos") == "1"),
                  key=lambda f: f["createdTime"], reverse=True)
    keep = {f["id"] for f in ours[:max(KEEP_RECENT, KEEP_MIN)]}
    months: set[str] = set()
    for f in ours:
        month = f["createdTime"][:7]
        if month not in months and len(months) < KEEP_MONTHLY:
            months.add(month)
            keep.add(f["id"])
    return [f for f in ours if f["id"] not in keep]


# ---------- Ενέργειες ----------

@dataclass
class UploadResult:
    name: str
    skipped: bool = False
    removed: int = 0


def setup(factory, client: DriveClient | None = None) -> str:  # noqa: ANN001
    client = client or default_client()
    folder = client.ensure_folder(FOLDER_NAME)
    with factory() as s:
        sch.set_setting(s, FOLDER_KEY, folder)
        s.commit()
    return folder


def upload_latest(settings: Settings, factory, client: DriveClient | None = None,  # noqa: ANN001
                  force: bool = False) -> UploadResult | None:
    """Ανεβάζει το πιο πρόσφατο καλό backup. Δεν σηκώνει εξαίρεση: γράφει το σφάλμα."""
    with factory() as s:
        try:
            passphrase = get_passphrase()
            folder = sch.get_setting(s, FOLDER_KEY)
            if not passphrase or not folder:
                raise RuntimeError("Το backup στο Drive δεν έχει ρυθμιστεί (teachos drive-setup)")
            latest = next((b for b in list_backups(settings.backup_dir)
                           if b.status == STATUS_OK), None)
            if latest is None:
                raise RuntimeError("Δεν υπάρχει καλό τοπικό backup για ανέβασμα")
            name = latest.path.name + ".enc"
            if not force and sch.get_setting(s, LAST_FILE_KEY) == name:
                return UploadResult(name=name, skipped=True)
            plain = pack(latest.path)
            blob = encrypt(plain, passphrase)
            if decrypt(blob, passphrase) != plain:  # επαλήθευση πριν το ανέβασμα
                raise CryptoError("Η επαλήθευση της κρυπτογράφησης απέτυχε")
            client = client or default_client()
            client.upload(folder, name, blob, {
                "teachos": "1", "sha256": hashlib.sha256(plain).hexdigest(),
                "db_sha256": latest.sha256})
            removed = 0
            for f in plan_remote_retention(client.list(folder)):
                client.delete(f["id"])
                removed += 1
            sch.set_setting(s, LAST_FILE_KEY, name)
            sch.set_setting(s, LAST_UPLOAD_KEY, datetime.now(UTC).isoformat())
            sch.set_setting(s, LAST_ERROR_KEY, None)
            audit.record(s, actor="system", action="drive.upload", entity="backup",
                         entity_id=name, after={"removed_old": removed})
            s.commit()
            return UploadResult(name=name, removed=removed)
        except Exception as exc:  # noqa: BLE001
            s.rollback()
            log.warning("Το ανέβασμα στο Drive απέτυχε: %s", exc)
            sch.set_setting(s, LAST_ERROR_KEY, google.friendly_error(exc)
                            if type(exc).__name__ in ("RefreshError", "HttpError",
                                                      "GoogleNotConnected")
                            else str(exc))
            s.commit()
            return None


@dataclass
class FilesResult:
    uploaded: int = 0
    failed: int = 0


def upload_files(settings: Settings, factory, client: DriveClient | None = None,  # noqa: ANN001
                 limit: int = 200) -> FilesResult | None:
    """Ανεβάζει κρυπτογραφημένα τα αρχεία υλικού που δεν έχουν ανέβει ακόμη."""
    from sqlalchemy import select

    from app.modules.materials.models import Material
    from app.modules.materials.service import material_path

    out = FilesResult()
    with factory() as s:
        passphrase, folder = get_passphrase(), sch.get_setting(s, FOLDER_KEY)
        if not passphrase or not folder:
            return None
        pending = list(s.scalars(select(Material).where(Material.drive_uploaded_at.is_(None))
                                 .limit(limit)))
        if not pending:
            return out
        try:
            client = client or default_client()
        except Exception as exc:  # noqa: BLE001
            sch.set_setting(s, LAST_ERROR_KEY, google.friendly_error(exc))
            s.commit()
            return None
        done_sha = {(f.get("appProperties") or {}).get("sha256")
                    for f in client.list(folder)
                    if (f.get("appProperties") or {}).get("teachos_file") == "1"}
        for m in pending:
            path = material_path(settings, m)
            try:
                if m.sha256 not in done_sha:
                    if not path.exists():
                        raise FileNotFoundError(path.name)
                    client.upload(folder, f"file-{m.stored_name}.enc",
                                  encrypt(path.read_bytes(), passphrase),
                                  {"teachos_file": "1", "sha256": m.sha256})
                    done_sha.add(m.sha256)
                m.drive_uploaded_at = datetime.now(UTC)
                s.commit()
                out.uploaded += 1
            except Exception as exc:  # noqa: BLE001
                s.rollback()
                log.warning("Το αρχείο %s δεν ανέβηκε: %s", m.stored_name, exc)
                out.failed += 1
        return out


def restore_files(settings: Settings, factory, passphrase: str,  # noqa: ANN001
                  client: DriveClient | None = None) -> tuple[int, int]:
    """Κατεβάζει από το Drive όσα αρχεία υλικού λείπουν από τον υπολογιστή."""
    from app.modules.materials.service import storage_dir

    with factory() as s:
        folder = sch.get_setting(s, FOLDER_KEY)
    if not folder:
        raise RuntimeError("Το backup στο Drive δεν έχει ρυθμιστεί")
    client = client or default_client()
    restored = present = 0
    for f in client.list(folder):
        props = f.get("appProperties") or {}
        if props.get("teachos_file") != "1":
            continue
        stored = f["name"].removeprefix("file-").removesuffix(".enc")
        if "/" in stored or "\\" in stored or stored.startswith("."):
            continue
        dest = storage_dir(settings) / stored[:2] / stored
        if dest.exists():
            present += 1
            continue
        data = decrypt(client.download(f["id"]), passphrase)
        if hashlib.sha256(data).hexdigest() != props.get("sha256"):
            raise CryptoError(f"Το αρχείο {stored} δεν ταιριάζει με το αρχικό")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "xb") as out:
            out.write(data)
        restored += 1
    return restored, present


def list_remote(factory, client: DriveClient | None = None) -> list[dict]:  # noqa: ANN001
    with factory() as s:
        folder = sch.get_setting(s, FOLDER_KEY)
    if not folder:
        return []
    client = client or default_client()
    return [f for f in client.list(folder) if (f.get("appProperties") or {}).get("teachos")]


def download(settings: Settings, factory, name: str, passphrase: str,  # noqa: ANN001
             client: DriveClient | None = None) -> Path:
    """Κατεβάζει και αποκρυπτογραφεί ένα backup στον φάκελο backups (για teachos restore)."""
    client = client or default_client()
    match = next((f for f in list_remote(factory, client) if f["name"] == name), None)
    if match is None:
        raise RuntimeError(f"Δεν βρέθηκε στο Drive: {name}")
    plain = decrypt(client.download(match["id"]), passphrase)
    expected = (match.get("appProperties") or {}).get("sha256")
    if expected and hashlib.sha256(plain).hexdigest() != expected:
        raise CryptoError("Το αρχείο που κατέβηκε δεν ταιριάζει με το αρχικό")
    return unpack(plain, settings.backup_dir)


@dataclass
class DriveHealth:
    configured: bool
    last_upload: datetime | None
    error: str | None
    last_file: str | None

    @property
    def stale(self) -> bool:
        if not self.configured:
            return False
        if self.last_upload is None:
            return True
        return (datetime.now(UTC) - self.last_upload).total_seconds() > 48 * 3600


def health(factory) -> DriveHealth:  # noqa: ANN001
    with factory() as s:
        last = sch.get_setting(s, LAST_UPLOAD_KEY)
        return DriveHealth(configured=is_configured(s),
                           last_upload=datetime.fromisoformat(last) if last else None,
                           error=sch.get_setting(s, LAST_ERROR_KEY),
                           last_file=sch.get_setting(s, LAST_FILE_KEY))


def manifest_summary(path: Path) -> dict:
    return json.loads(manifest_for(path).read_text(encoding="utf-8"))
