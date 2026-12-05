"""Πακέτο μεταφοράς: όλο το TeachOS σε ένα κρυπτογραφημένο αρχείο.

Περιέχει τη βάση (συνεπές αντίγραφο), τα αρχεία, τις ρυθμίσεις του φακέλου δεδομένων και
τους κωδικούς από το keyring (Google, Gmail, DuckDNS, κωδικός backup). Κρυπτογραφείται με
κωδικό που δίνει ο χρήστης (scrypt + AES-GCM), οπότε μπορεί να ταξιδέψει με ασφάλεια.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from app.config import Settings

MAGIC = b"TEACHOS-BUNDLE1\n"
SKIP_DIRS = {"backups", "logs", "tls", "wireguard", "__pycache__"}
SKIP_FILES = {"teachos.db", "teachos.db-wal", "teachos.db-shm", ".secrets.json"}


class BundleError(Exception):
    pass


def _secret_names() -> list[tuple[str, str]]:
    from app.integrations import drive_backup, google, remote
    from app.modules.mail import service as ml

    svc = google.KEYRING_SERVICE
    return [(svc, google.KEYRING_USER), (svc, drive_backup.PASSPHRASE_USER),
            (svc, remote.DUCK_TOKEN_USER), (svc, ml.KEYRING_USER)]


def _key(passphrase: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(passphrase.encode())


def _check_pass(passphrase: str) -> None:
    if len(passphrase) < 8:
        raise BundleError("Ο κωδικός του πακέτου θέλει τουλάχιστον 8 χαρακτήρες.")


def export_bundle(settings: Settings, out: Path, passphrase: str) -> dict:
    """Γράφει το πακέτο στο out. Επιστρέφει σύνοψη (πλήθος αρχείων, κωδικών, μέγεθος)."""
    import keyring

    _check_pass(passphrase)
    if not settings.db_path.exists():
        raise BundleError(f"Δεν βρέθηκε βάση στο {settings.db_path}")
    buf = io.BytesIO()
    n_files = 0
    with tempfile.TemporaryDirectory() as tmp:
        snap = Path(tmp) / "teachos.db"
        src = sqlite3.connect(settings.db_path)
        dst = sqlite3.connect(snap)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(snap, "data/teachos.db")
            for path in sorted(settings.data_dir.rglob("*")):
                rel = path.relative_to(settings.data_dir)
                if not path.is_file() or rel.parts[0] in SKIP_DIRS or path.name in SKIP_FILES:
                    continue
                if path.suffix in (".tmp",) or path.name.endswith(".part"):
                    continue
                z.write(path, f"data/{rel.as_posix()}")
                n_files += 1
            secrets: dict[str, dict[str, str]] = {}
            for svc, user in _secret_names():
                try:
                    value = keyring.get_password(svc, user)
                except Exception:  # noqa: BLE001
                    value = None
                if value:
                    secrets.setdefault(svc, {})[user] = value
            z.writestr("secrets.json", json.dumps(secrets))
    raw = buf.getvalue()
    salt, nonce = os.urandom(16), os.urandom(12)
    sealed = AESGCM(_key(passphrase, salt)).encrypt(nonce, raw, MAGIC)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(MAGIC + salt + nonce + sealed)
    return {"files": n_files, "secrets": sum(len(v) for v in secrets.values()),
            "size_mb": round(out.stat().st_size / 1048576, 1)}


def _open(path: Path, passphrase: str) -> zipfile.ZipFile:
    blob = path.read_bytes()
    if not blob.startswith(MAGIC):
        raise BundleError("Αυτό δεν είναι πακέτο μεταφοράς του TeachOS.")
    head = len(MAGIC)
    salt, nonce, sealed = blob[head:head + 16], blob[head + 16:head + 28], blob[head + 28:]
    try:
        raw = AESGCM(_key(passphrase, salt)).decrypt(nonce, sealed, MAGIC)
    except Exception as exc:  # noqa: BLE001  (InvalidTag)
        raise BundleError("Λάθος κωδικός πακέτου.") from exc
    return zipfile.ZipFile(io.BytesIO(raw))


def import_bundle(settings: Settings, path: Path, passphrase: str, force: bool = False) -> dict:
    """Ανοίγει το πακέτο στον φάκελο δεδομένων και γράφει τους κωδικούς στο keyring."""
    import keyring

    z = _open(path, passphrase)
    if settings.db_path.exists() and not force:
        raise BundleError("Υπάρχει ήδη βάση εδώ. Για αντικατάσταση τρέξε ξανά με --force.")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    root = settings.data_dir.resolve()
    n = 0
    for info in z.infolist():
        if not info.filename.startswith("data/") or info.is_dir():
            continue
        target = (settings.data_dir / info.filename[len("data/"):]).resolve()
        if root not in target.parents:  # προστασία από διαδρομές με ../
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with z.open(info) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)
        n += 1
    for name in ("teachos.db-wal", "teachos.db-shm"):
        (settings.data_dir / name).unlink(missing_ok=True)
    secrets = json.loads(z.read("secrets.json") or b"{}")
    count = 0
    for svc, users in secrets.items():
        for user, value in users.items():
            keyring.set_password(svc, user, value)
            count += 1
    return {"files": n, "secrets": count}
