"""Υπηρεσίες συστήματος (Βήμα 0).

Εδώ ζει η λογική. Οι σελίδες και η γραμμή εντολών μόνο την καλούν, και
το ίδιο θα κάνει αργότερα ο AI agent.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.core import audit
from app.core.backup import (
    STATUS_OK,
    BackupError,
    BackupInfo,
    apply_retention,
    create_backup,
    last_good_backup,
)
from app.core.models import BackupLog, User
from app.core.security import hash_password, verify_password
from app.migrate import current_revision, head_revision

BACKUP_STALE_AFTER = timedelta(hours=36)


# ---------- Λογαριασμός ----------

def admin_exists(session: Session) -> bool:
    return session.scalar(select(User.id).limit(1)) is not None


def create_admin(session: Session, username: str, password: str) -> User:
    if admin_exists(session):
        raise ValueError("Υπάρχει ήδη λογαριασμός διαχειριστή")
    user = User(username=username.strip(), password_hash=hash_password(password))
    session.add(user)
    session.flush()
    audit.record(session, actor="user", action="admin.create", entity="user", entity_id=user.id,
                 after={"username": user.username})
    return user


def authenticate(session: Session, username: str, password: str) -> User | None:
    user = session.scalar(select(User).where(User.username == username.strip()))
    if user and verify_password(user.password_hash, password):
        return user
    return None


def reset_password(session: Session, new: str) -> User:
    """Νέος κωδικός για τον διαχειριστή, από τη γραμμή εντολών του υπολογιστή."""
    user = session.scalar(select(User).limit(1))
    if user is None:
        raise ValueError("Δεν υπάρχει λογαριασμός. Τρέξε πρώτα: teachos init")
    user.password_hash = hash_password(new)
    audit.record(session, actor="user", action="admin.reset_password", entity="user",
                 entity_id=user.id)
    return user


def change_password(session: Session, user: User, old: str, new: str) -> None:
    if not verify_password(user.password_hash, old):
        raise ValueError("Λάθος τρέχων κωδικός")
    user.password_hash = hash_password(new)
    audit.record(session, actor="user", action="admin.change_password", entity="user",
                 entity_id=user.id)


# ---------- Backup ----------

def run_backup(settings: Settings, factory: sessionmaker, kind: str) -> BackupInfo:
    """Backup + καταγραφή + καθάρισμα παλιών. Αποτυχία καταγράφεται και ξανασηκώνεται."""
    with factory() as session:
        try:
            info = create_backup(settings.db_path, settings.backup_dir)
        except BackupError as exc:
            session.add(BackupLog(kind=kind, status="failed", message=str(exc)))
            audit.record(session, actor="system", action="backup.failed", reason=str(exc))
            session.commit()
            raise
        session.add(
            BackupLog(kind=kind, status=info.status, file_name=info.path.name,
                      sha256=info.sha256, size_bytes=info.size_bytes, message=info.message)
        )
        audit.record(session, actor="system", action=f"backup.{info.status}",
                     entity="backup", entity_id=info.path.name, reason=info.message or None)
        session.commit()
    if info.status == STATUS_OK:
        removed = apply_retention(settings.backup_dir)
        if removed:
            with factory() as session:
                audit.record(session, actor="system", action="backup.retention",
                             after=[p.name for p in removed])
                session.commit()
    return info


@dataclass
class BackupHealth:
    last_ok_at: datetime | None
    is_stale: bool
    last_file: str | None


def backup_due(settings: Settings, now: datetime | None = None) -> bool:
    """Χρειάζεται backup τώρα; (κανένα καλό backup τις τελευταίες 24 ώρες)"""
    now = now or datetime.now(UTC)
    last = last_good_backup(settings.backup_dir)
    return last is None or now - last.created_at > timedelta(hours=24)


def backup_health(settings: Settings, now: datetime | None = None) -> BackupHealth:
    now = now or datetime.now(UTC)
    last = last_good_backup(settings.backup_dir)
    if last is None:
        return BackupHealth(None, True, None)
    return BackupHealth(last.created_at, now - last.created_at > BACKUP_STALE_AFTER, last.path.name)


# ---------- Έλεγχος υγείας εγκατάστασης ----------

@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def doctor(settings: Settings) -> list[Check]:
    checks: list[Check] = []
    checks.append(Check("Φάκελος δεδομένων", settings.data_dir.exists(), str(settings.data_dir)))
    db_ok = settings.db_path.exists()
    checks.append(Check("Βάση δεδομένων", db_ok, str(settings.db_path)))
    if db_ok:
        cur, head = current_revision(settings.db_path), head_revision(settings.db_path)
        checks.append(Check("Migrations", cur == head, f"τρέχουσα {cur}, τελευταία {head}"))
        import sqlite3

        con = sqlite3.connect(settings.db_path)
        try:
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            con.close()
        checks.append(Check("Λειτουργία WAL", mode.lower() == "wal", mode))
        checks.append(Check("Ακεραιότητα βάσης", integrity == "ok", integrity))
    health = backup_health(settings)
    detail = (
        f"τελευταίο καλό: {health.last_ok_at:%Y-%m-%d %H:%M} UTC ({health.last_file})"
        if health.last_ok_at else "δεν υπάρχει ακόμη backup"
    )
    checks.append(Check("Backup (< 36 ώρες)", not health.is_stale, detail))
    checks.append(_google_check(settings, db_ok))
    if db_ok:
        checks.append(_drive_check(settings))
    checks.append(_https_check(settings))
    if db_ok:
        checks.append(_remote_check(settings))
        checks.append(_connector_check(settings))
    return checks


def _connector_check(settings: Settings) -> Check:
    from datetime import UTC, datetime, timedelta

    from app.db import make_engine, make_session_factory
    from app.integrations.connector import manage

    st = manage.status(settings, make_session_factory(make_engine(settings.db_path)))
    name = "Connector για το Claude"
    if not st["url"]:
        return Check(name, True, "δεν έχει ρυθμιστεί (teachos connector-setup)")
    if st["expires"] is None or st["expires"] < datetime.now(UTC) + timedelta(days=7):
        return Check(name, False, "το πιστοποιητικό λήγει σύντομα ή λείπει: "
                                  f"{st['error'] or 'τρέξε teachos connector-setup'}")
    return Check(name, True, f"{st['url']}/mcp · λήγει {st['expires']:%d/%m/%Y} · "
                             f"{st['sessions']} συνδέσεις")


def _remote_check(settings: Settings) -> Check:
    from app.db import make_engine, make_session_factory
    from app.integrations import remote
    from app.modules.schedule import service as sch

    state = remote.load_state(settings)
    if state is None:
        return Check("Πρόσβαση από παντού", True, "δεν έχει ρυθμιστεί (teachos remote-setup)")
    with make_session_factory(make_engine(settings.db_path))() as s:
        err = sch.get_setting(s, remote.DDNS_ERROR_KEY)
        ip = sch.get_setting(s, remote.DDNS_IP_KEY)
    if err:
        return Check("Πρόσβαση από παντού", False, f"DuckDNS: {err}")
    return Check("Πρόσβαση από παντού", True,
                 f"{state.endpoint} -> {ip or '?'} · {len(state.peers)} συσκευές")


def _https_check(settings: Settings) -> Check:
    from app.core import tls

    paths = tls.TlsPaths(settings.tls_dir)
    info = tls.cert_info(paths)
    if info is None:
        return Check("HTTPS για το κινητό", True, "δεν έχει ρυθμιστεί ακόμη (teachos https-setup)")
    missing = [ip for ip in tls.local_ips() if not info.covers(ip)]
    if missing:
        return Check("HTTPS για το κινητό", False,
                     f"άλλαξε η διεύθυνση του υπολογιστή ({', '.join(missing)}). "
                     "Τρέξε ξανά: uv run teachos https-setup")
    if info.days_left < 30:
        return Check("HTTPS για το κινητό", False,
                     f"το πιστοποιητικό λήγει σε {info.days_left} μέρες "
                     "(uv run teachos https-setup)")
    return Check("HTTPS για το κινητό", True,
                 f"https://{info.ips[0]}:{settings.https_port}" if info.ips else "εντάξει")


def _drive_check(settings: Settings) -> Check:
    from app.db import make_engine, make_session_factory
    from app.integrations import drive_backup

    h = drive_backup.health(make_session_factory(make_engine(settings.db_path)))
    if not h.configured:
        return Check("Backup στο Drive", True, "δεν έχει ρυθμιστεί ακόμη (teachos drive-setup)")
    if h.error:
        return Check("Backup στο Drive (< 48 ώρες)", False, h.error)
    detail = (f"τελευταίο: {h.last_upload:%Y-%m-%d %H:%M} UTC ({h.last_file})"
              if h.last_upload else "δεν έχει ανέβει ακόμη")
    return Check("Backup στο Drive (< 48 ώρες)", not h.stale, detail)


def _google_check(settings: Settings, db_ok: bool) -> Check:
    from app.db import make_engine, make_session_factory
    from app.integrations import google
    from app.modules.schedule import service as sch

    if not google.is_connected():
        return Check("Google Calendar", True, "δεν έχει συνδεθεί ακόμη")
    if not db_ok:
        return Check("Google Calendar", True, "συνδεδεμένο")
    factory = make_session_factory(make_engine(settings.db_path))
    with factory() as s:
        error = sch.get_setting(s, sch.LAST_ERROR_KEY)
        last = sch.get_setting(s, sch.LAST_SYNC_KEY)
    if error:
        return Check("Google Calendar", False, error)
    if google.missing_scopes():
        return Check("Google Calendar", False,
                     "η σύνδεση χρειάζεται ανανέωση για τις νέες άδειες "
                     "(uv run teachos google-connect)")
    return Check("Google Calendar", True,
                 f"τελευταίος συγχρονισμός {last[:16].replace('T', ' ')} UTC" if last
                 else "συνδεδεμένο, αναμονή συγχρονισμού")
