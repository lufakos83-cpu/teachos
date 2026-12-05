"""Ρυθμίσεις εφαρμογής.

Όλες οι διαδρομές προκύπτουν από έναν φάκελο δεδομένων (TEACHOS_DATA_DIR),
ώστε ο κώδικας και τα δεδομένα να μένουν πάντα χωριστά.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DATA_DIR = Path.home() / "TeachOS-Data"
TIMEZONE = "Europe/Athens"


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    host: str = "0.0.0.0"
    port: int = 8000
    ai_provider: str = "null"  # μελλοντικά: "ollama", "gemini"
    https_port: int = 8443
    connector_port: int = 8444
    server_mode: bool = False  # στο cloud, πίσω από τον Caddy (HTTPS εκεί)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "teachos.db"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def tls_dir(self) -> Path:
        return self.data_dir / "tls"

    @property
    def secret_file(self) -> Path:
        return self.data_dir / ".secret_key"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.backup_dir, self.files_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)

    def secret_key(self) -> str:
        """Κλειδί για τα cookies σύνδεσης. Δημιουργείται μία φορά και μένει στον φάκελο δεδομένων."""
        if self.secret_file.exists():
            return self.secret_file.read_text(encoding="utf-8").strip()
        self.ensure_dirs()
        key = secrets.token_urlsafe(48)
        self.secret_file.write_text(key, encoding="utf-8")
        return key


def load_settings() -> Settings:
    data_dir = Path(os.environ.get("TEACHOS_DATA_DIR", DEFAULT_DATA_DIR)).expanduser()
    return Settings(
        data_dir=data_dir,
        host=os.environ.get("TEACHOS_HOST", "0.0.0.0"),
        port=int(os.environ.get("TEACHOS_PORT", "8000")),
        ai_provider=os.environ.get("TEACHOS_AI_PROVIDER", "null"),
        https_port=int(os.environ.get("TEACHOS_HTTPS_PORT", "8443")),
        connector_port=int(os.environ.get("TEACHOS_CONNECTOR_PORT", "8444")),
        server_mode=os.environ.get("TEACHOS_SERVER", "") == "1",
    )
