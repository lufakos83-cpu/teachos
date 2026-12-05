"""Προσωρινοί σύνδεσμοι λήψης υλικού, για χρήση από ξένο υπολογιστή (π.χ. στο κολέγιο).

Ο κωδικός είναι 8 τυχαίοι χαρακτήρες (32^8, περίπου 10^12 συνδυασμοί), λήγει σε λίγες ώρες
και ανοίγει μόνο τα συγκεκριμένα αρχεία. Αποθηκεύεται στο data_dir/connector/links.json.
"""

from __future__ import annotations

import io
import json
import secrets
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # χωρίς I, L, O, 0, 1 που μπερδεύονται
DEFAULT_HOURS = 2
MAX_HOURS = 24
EMAIL_HOURS = 14 * 24  # σύνδεσμοι μέσα σε email προς μαθητές
_lock = threading.Lock()


def _path(data_dir: Path) -> Path:
    return data_dir / "connector" / "links.json"


def _load(data_dir: Path) -> dict:
    p = _path(data_dir)
    if not p.exists():
        return {}
    now = time.time()
    return {k: v for k, v in json.loads(p.read_text(encoding="utf-8")).items()
            if v["expires_at"] > now}


def _save(data_dir: Path, links: dict) -> None:
    p = _path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(links, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def normalize(code: str) -> str:
    return code.upper().replace("-", "").replace(" ", "").strip()


@dataclass
class Link:
    code: str
    material_ids: list[int]
    expires_at: float

    @property
    def pretty(self) -> str:
        return f"{self.code[:4]}-{self.code[4:]}"

    def url(self, public_url: str) -> str:
        return f"{public_url.rstrip('/')}/d/{self.pretty}"


def create(data_dir: Path, material_ids: list[int], hours: float = DEFAULT_HOURS,
           limit: float = MAX_HOURS) -> Link:
    if not material_ids:
        raise ValueError("Δεν δόθηκε αρχείο")
    hours = max(0.25, min(float(hours), limit))
    with _lock:
        links = _load(data_dir)
        code = "".join(secrets.choice(ALPHABET) for _ in range(8))
        link = Link(code, sorted(set(material_ids)), time.time() + hours * 3600)
        links[code] = {"ids": link.material_ids, "expires_at": link.expires_at,
                       "created_at": time.time()}
        _save(data_dir, links)
    return link


def resolve(data_dir: Path, code: str) -> Link | None:
    code = normalize(code)
    rec = _load(data_dir).get(code)
    return Link(code, rec["ids"], rec["expires_at"]) if rec else None


def revoke_all(data_dir: Path) -> int:
    with _lock:
        n = len(_load(data_dir))
        _save(data_dir, {})
        return n


def zip_files(files: list[tuple[str, Path]]) -> bytes:
    """Ένα zip με τα αρχεία στα κανονικά τους ονόματα (χωρίς διπλά ονόματα)."""
    buf = io.BytesIO()
    used: set[str] = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, path in files:
            stem, dot, ext = name.rpartition(".")
            base, candidate, i = (stem or name), name, 2
            while candidate.lower() in used:
                candidate = f"{base} ({i}){dot}{ext}" if dot else f"{name} ({i})"
                i += 1
            used.add(candidate.lower())
            zf.write(path, candidate)
    return buf.getvalue()
