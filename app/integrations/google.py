"""Σύνδεση με τη Google (OAuth2) και εκτέλεση συγχρονισμού.

Το refresh token φυλάσσεται στο Windows Credential Manager μέσω `keyring`,
ποτέ σε αρχείο ή στο git. Αποθηκεύουμε μόνο τα απολύτως απαραίτητα πεδία,
γιατί ο Credential Manager έχει όριο μεγέθους.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

import keyring
from sqlalchemy.orm import sessionmaker

from app.modules.schedule import service as sch

log = logging.getLogger("teachos.google")

CALENDAR_READ = "https://www.googleapis.com/auth/calendar.readonly"
CALENDAR_WRITE = "https://www.googleapis.com/auth/calendar.events"
DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
SCOPES = [CALENDAR_READ, CALENDAR_WRITE, DRIVE_FILE]
KEYRING_SERVICE = "TeachOS"
KEYRING_USER = "google-oauth"
_sync_lock = threading.Lock()


class GoogleNotConnected(Exception):
    pass


def save_credentials(creds) -> None:  # noqa: ANN001
    data = {"refresh_token": creds.refresh_token, "client_id": creds.client_id,
            "client_secret": creds.client_secret, "token_uri": creds.token_uri,
            "scopes": list(getattr(creds, "granted_scopes", None) or creds.scopes or SCOPES)}
    if not data["refresh_token"]:
        raise ValueError("Η Google δεν έδωσε refresh token. Ξανατρέξε τη σύνδεση.")
    keyring.set_password(KEYRING_SERVICE, KEYRING_USER, json.dumps(data))


def stored_credentials() -> dict | None:
    raw = keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
    return json.loads(raw) if raw else None


def is_connected() -> bool:
    try:
        return stored_credentials() is not None
    except Exception:  # noqa: BLE001  (χωρίς διαθέσιμο keyring)
        return False


def has_scope(scope: str) -> bool:
    try:
        data = stored_credentials()
    except Exception:  # noqa: BLE001
        return False
    return bool(data and scope in data.get("scopes", []))


def missing_scopes() -> list[str]:
    return [sc for sc in SCOPES if not has_scope(sc)] if is_connected() else list(SCOPES)


def load_credentials():  # noqa: ANN201
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    data = stored_credentials()
    if data is None:
        raise GoogleNotConnected("Δεν υπάρχει σύνδεση με τη Google")
    creds = Credentials(None, refresh_token=data["refresh_token"], client_id=data["client_id"],
                        client_secret=data["client_secret"], token_uri=data["token_uri"],
                        scopes=data["scopes"])
    creds.refresh(Request())
    return creds


def disconnect() -> None:
    try:
        keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
    except keyring.errors.PasswordDeleteError:
        pass


def stored_client_config() -> dict | None:
    """Τα στοιχεία του client από την προηγούμενη σύνδεση, για νέα σύνδεση χωρίς αρχείο."""
    data = stored_credentials()
    if not data:
        return None
    return {"installed": {"client_id": data["client_id"], "client_secret": data["client_secret"],
                          "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                          "token_uri": data["token_uri"],
                          "redirect_uris": ["http://localhost"]}}


def connect(client_secret_file: Path | None = None):  # noqa: ANN201
    """Ανοίγει τον browser για συναίνεση και αποθηκεύει το refresh token.

    Χωρίς αρχείο client χρησιμοποιεί τα στοιχεία της προηγούμενης σύνδεσης.
    """
    from google_auth_oauthlib.flow import InstalledAppFlow

    if client_secret_file is None:
        config = stored_client_config()
        if config is None:
            raise GoogleNotConnected("Χρειάζεται το αρχείο client_secret από το Google Cloud")
        flow = InstalledAppFlow.from_client_config(config, SCOPES)
    else:
        flow = InstalledAppFlow.from_client_secrets_file(str(client_secret_file), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, prompt="consent",
                                  access_type="offline",
                                  success_message="Η σύνδεση ολοκληρώθηκε. "
                                                  "Μπορείς να κλείσεις αυτή τη σελίδα.")
    save_credentials(creds)
    return creds


def make_source(calendar_id: str):  # noqa: ANN201
    from app.modules.schedule.calendar_source import GoogleCalendarSource

    return GoogleCalendarSource(load_credentials(), calendar_id)


def list_calendars() -> list[dict]:
    return make_source("primary").list_calendars()


def friendly_error(exc: Exception) -> str:
    name = type(exc).__name__
    if isinstance(exc, GoogleNotConnected):
        return "Δεν έχει γίνει σύνδεση με τη Google."
    if name == "RefreshError":
        return ("Η σύνδεση με τη Google έληξε ή ανακλήθηκε. "
                "Τρέξε ξανά: uv run teachos google-connect")
    if name in ("TransportError", "ServerNotFoundError", "ConnectionError", "TimeoutError"):
        return "Δεν υπάρχει σύνδεση στο internet. Θα ξαναδοκιμάσει σε λίγο."
    if name == "HttpError":
        if "insufficient" in str(exc).lower() or "403" in str(exc):
            return ("Η σύνδεση με τη Google δεν έχει την άδεια που χρειάζεται. "
                    "Τρέξε ξανά: uv run teachos google-connect")
        return f"Η Google απάντησε με σφάλμα: {exc}"
    return f"{name}: {exc}"


def run_sync(factory: sessionmaker, source=None, **kw) -> sch.SyncReport | None:  # noqa: ANN001
    """Ένας συγχρονισμός. Δεν σηκώνει εξαίρεση: το σφάλμα γράφεται στις ρυθμίσεις."""
    if not _sync_lock.acquire(blocking=False):
        return None  # τρέχει ήδη άλλος συγχρονισμός
    try:
        with factory() as s:
            try:
                if source is None:
                    source = make_source(sch.get_setting(s, sch.CALENDAR_ID_KEY, "primary"))
                report = sch.sync(s, source, **kw)
                s.commit()
                return report
            except Exception as exc:  # noqa: BLE001
                s.rollback()
                log.warning("Ο συγχρονισμός απέτυχε: %s", exc)
                sch.set_setting(s, sch.LAST_ERROR_KEY, friendly_error(exc))
                s.commit()
                return None
    finally:
        _sync_lock.release()
