"""Καταγραφή ενεργειών στο audit_log."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from app.core.models import AuditLog

ACTORS = {"user", "system", "agent"}


def record(
    session: Session,
    *,
    actor: str,
    action: str,
    entity: str | None = None,
    entity_id: str | int | None = None,
    before: Any = None,
    after: Any = None,
    reason: str | None = None,
) -> AuditLog:
    if actor not in ACTORS:
        raise ValueError(f"Άγνωστος actor: {actor}")
    entry = AuditLog(
        actor=actor,
        action=action,
        entity=entity,
        entity_id=None if entity_id is None else str(entity_id),
        before_json=None if before is None else json.dumps(before, ensure_ascii=False, default=str),
        after_json=None if after is None else json.dumps(after, ensure_ascii=False, default=str),
        reason=reason,
    )
    session.add(entry)
    return entry
