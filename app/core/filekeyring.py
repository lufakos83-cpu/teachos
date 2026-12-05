"""Αποθήκη κωδικών σε αρχείο, για τον server (Linux χωρίς γραφικό keyring).

Ενεργοποιείται με PYTHON_KEYRING_BACKEND=app.core.filekeyring.FileKeyring. Το αρχείο
βρίσκεται στον φάκελο δεδομένων, με δικαιώματα μόνο για τον χρήστη teachos (0600).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError


def _path() -> Path:
    from app.config import DEFAULT_DATA_DIR

    base = Path(os.environ.get("TEACHOS_DATA_DIR", DEFAULT_DATA_DIR)).expanduser()
    return base / ".secrets.json"


class FileKeyring(KeyringBackend):
    priority = 1  # type: ignore[assignment]

    def _load(self) -> dict[str, dict[str, str]]:
        p = _path()
        if not p.exists():
            return {}
        return json.loads(p.read_text(encoding="utf-8") or "{}")

    def _save(self, data: dict) -> None:
        p = _path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, p)

    def get_password(self, service: str, username: str) -> str | None:
        return self._load().get(service, {}).get(username)

    def set_password(self, service: str, username: str, password: str) -> None:
        data = self._load()
        data.setdefault(service, {})[username] = password
        self._save(data)

    def delete_password(self, service: str, username: str) -> None:
        data = self._load()
        if username not in data.get(service, {}):
            raise PasswordDeleteError(username)
        del data[service][username]
        self._save(data)
