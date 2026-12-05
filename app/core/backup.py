"""Backup και επαναφορά της βάσης SQLite.

Αρχές:
1. Το αντίγραφο φτιάχνεται με το backup API της SQLite, ποτέ με απλή αντιγραφή αρχείου.
2. Κάθε αντίγραφο ελέγχεται (integrity_check, foreign_key_check, απότομη πτώση εγγραφών)
   πριν θεωρηθεί «καλό».
3. Κάθε backup είναι ΝΕΟ αρχείο. Τίποτα δεν γράφεται πάνω σε προηγούμενο (open mode "xb").
4. Η επαναφορά κρατά την τρέχουσα βάση ως .before-restore, άρα αναιρείται κι αυτή.
5. Η διαγραφή παλιών backups αγγίζει μόνο «καλά» αρχεία και αφήνει πάντα τα τελευταία 3.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

PREFIX = "teachos-"
SUFFIX = ".db.gz"
STATUS_OK = "ok"
STATUS_SUSPECT = "suspect"

# Αν ένας πίνακας με >= 10 εγγραφές χάσει πάνω από τις μισές, το backup είναι ύποπτο.
SUSPECT_MIN_ROWS = 10
SUSPECT_DROP_RATIO = 0.5


class BackupError(RuntimeError):
    pass


@dataclass
class BackupInfo:
    path: Path
    created_at: datetime
    status: str
    sha256: str
    size_bytes: int
    row_counts: dict[str, int] = field(default_factory=dict)
    message: str = ""

    @property
    def manifest_path(self) -> Path:
        return manifest_for(self.path)


def manifest_for(backup_path: Path) -> Path:
    return backup_path.with_name(backup_path.name + ".json")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_database(db_file: Path) -> dict[str, int]:
    """Ελέγχει ακεραιότητα και επιστρέφει πλήθος εγγραφών ανά πίνακα. Σηκώνει BackupError."""
    con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        result = con.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise BackupError(f"integrity_check απέτυχε: {result}")
        fk = con.execute("PRAGMA foreign_key_check").fetchall()
        if fk:
            raise BackupError(f"foreign_key_check βρήκε {len(fk)} προβλήματα")
        tables = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        return {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"Το αρχείο δεν είναι έγκυρη βάση: {exc}") from exc
    finally:
        con.close()


def _suspicious_drop(previous: dict[str, int], current: dict[str, int]) -> list[str]:
    problems = []
    for table, before in previous.items():
        after = current.get(table, 0)
        if before >= SUSPECT_MIN_ROWS and after < before * (1 - SUSPECT_DROP_RATIO):
            problems.append(f"{table}: {before} -> {after}")
    return problems


def _exclusive_name(backup_dir: Path, stamp: str) -> Path:
    candidate = backup_dir / f"{PREFIX}{stamp}{SUFFIX}"
    n = 2
    while candidate.exists() or manifest_for(candidate).exists():
        candidate = backup_dir / f"{PREFIX}{stamp}-{n}{SUFFIX}"
        n += 1
    return candidate


def list_backups(backup_dir: Path) -> list[BackupInfo]:
    """Όλα τα backups με manifest, νεότερο πρώτο."""
    items: list[BackupInfo] = []
    if not backup_dir.exists():
        return items
    for manifest in backup_dir.glob(f"{PREFIX}*{SUFFIX}.json"):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        path = manifest.with_name(manifest.name[: -len(".json")])
        if not path.exists():
            continue
        items.append(
            BackupInfo(
                path=path,
                created_at=datetime.fromisoformat(data["created_at"]),
                status=data["status"],
                sha256=data["sha256"],
                size_bytes=data["size_bytes"],
                row_counts=data.get("row_counts", {}),
                message=data.get("message", ""),
            )
        )
    items.sort(key=lambda b: b.created_at, reverse=True)
    return items


def last_good_backup(backup_dir: Path) -> BackupInfo | None:
    return next((b for b in list_backups(backup_dir) if b.status == STATUS_OK), None)


def create_backup(db_path: Path, backup_dir: Path, now: datetime | None = None) -> BackupInfo:
    """Δημιουργεί νέο, ελεγμένο, συμπιεσμένο backup. Δεν αντικαθιστά ποτέ υπάρχον αρχείο."""
    if not db_path.exists():
        raise BackupError(f"Δεν υπάρχει βάση στο {db_path}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")

    with tempfile.TemporaryDirectory(dir=backup_dir) as tmp:
        snapshot = Path(tmp) / "snapshot.db"
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)
        except sqlite3.DatabaseError as exc:
            raise BackupError(f"Η βάση δεν διαβάζεται: {exc}") from exc
        finally:
            dst.close()
            src.close()

        counts = check_database(snapshot)
        previous = last_good_backup(backup_dir)
        problems = _suspicious_drop(previous.row_counts, counts) if previous else []
        status = STATUS_SUSPECT if problems else STATUS_OK
        message = "Απότομη πτώση εγγραφών: " + "; ".join(problems) if problems else ""

        target = _exclusive_name(backup_dir, stamp)
        with snapshot.open("rb") as raw, open(target, "xb") as out_file:
            with gzip.GzipFile(fileobj=out_file, mode="wb", mtime=0) as gz:
                shutil.copyfileobj(raw, gz)

    info = BackupInfo(
        path=target,
        created_at=now,
        status=status,
        sha256=_sha256(target),
        size_bytes=target.stat().st_size,
        row_counts=counts,
        message=message,
    )
    manifest = {
        "created_at": now.isoformat(),
        "status": info.status,
        "sha256": info.sha256,
        "size_bytes": info.size_bytes,
        "row_counts": counts,
        "message": message,
    }
    with open(info.manifest_path, "x", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return info


def _decompress(backup_path: Path, out_path: Path) -> None:
    with gzip.open(backup_path, "rb") as gz, open(out_path, "wb") as out:
        shutil.copyfileobj(gz, out)


def verify_backup(info: BackupInfo) -> dict[str, int]:
    """Ελέγχει checksum και ότι το αρχείο ανοίγει ως υγιής βάση."""
    if _sha256(info.path) != info.sha256:
        raise BackupError(f"Το checksum δεν ταιριάζει: {info.path.name}")
    with tempfile.TemporaryDirectory() as tmp:
        restored = Path(tmp) / "verify.db"
        try:
            _decompress(info.path, restored)
        except (OSError, EOFError) as exc:
            raise BackupError(f"Το αρχείο δεν αποσυμπιέζεται: {exc}") from exc
        return check_database(restored)


def restore_backup(info: BackupInfo, db_path: Path, now: datetime | None = None) -> Path | None:
    """Επαναφέρει backup. Η τρέχουσα βάση φυλάγεται ως .before-restore-<χρόνος>.

    Επιστρέφει τη διαδρομή της παλιάς βάσης (ή None αν δεν υπήρχε).
    Πρέπει να καλείται με τον server σταματημένο.
    """
    verify_backup(info)
    now = now or datetime.now(UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    staging = db_path.with_name(db_path.name + ".restoring")
    if staging.exists():
        staging.unlink()
    _decompress(info.path, staging)
    check_database(staging)

    previous: Path | None = None
    if db_path.exists():
        # Ενσωμάτωση τυχόν WAL στην τρέχουσα βάση πριν τη φυλάξουμε.
        con = sqlite3.connect(db_path)
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()
        previous = db_path.with_name(f"{db_path.name}.before-restore-{stamp}")
        os.replace(db_path, previous)
    for side in ("-wal", "-shm"):
        side_file = db_path.with_name(db_path.name + side)
        if side_file.exists():
            side_file.unlink()
    os.replace(staging, db_path)
    return previous


def plan_retention(
    backups: list[BackupInfo],
    now: datetime,
    daily: int = 14,
    weekly: int = 8,
    monthly: int = 12,
    keep_min: int = 3,
) -> list[BackupInfo]:
    """Ποια «καλά» backups μπορούν να σβηστούν (παππούς-πατέρας-γιος). Τα ύποπτα δεν σβήνονται."""
    good = sorted((b for b in backups if b.status == STATUS_OK), key=lambda b: b.created_at,
                  reverse=True)
    keep: set[Path] = {b.path for b in good[:keep_min]}
    seen_days: set = set()
    seen_weeks: set = set()
    seen_months: set = set()
    for b in good:
        age = now - b.created_at
        day = b.created_at.date()
        week = b.created_at.isocalendar()[:2]
        month = (b.created_at.year, b.created_at.month)
        if age <= timedelta(days=daily) and day not in seen_days:
            seen_days.add(day)
            keep.add(b.path)
        if age <= timedelta(weeks=weekly) and week not in seen_weeks:
            seen_weeks.add(week)
            keep.add(b.path)
        if age <= timedelta(days=31 * monthly) and month not in seen_months:
            seen_months.add(month)
            keep.add(b.path)
    return [b for b in good if b.path not in keep]


def apply_retention(backup_dir: Path, now: datetime | None = None) -> list[Path]:
    now = now or datetime.now(UTC)
    removed = []
    for b in plan_retention(list_backups(backup_dir), now):
        b.path.unlink(missing_ok=True)
        b.manifest_path.unlink(missing_ok=True)
        removed.append(b.path)
    return removed
