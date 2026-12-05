"""Κοινά εργαλεία για τις σελίδες: templates, σύνδεση βάσης, έλεγχος σύνδεσης χρήστη."""

from __future__ import annotations

import hashlib
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.config import TIMEZONE
from app.core.models import User
from app.core.money import format_eur

BASE = Path(__file__).parent
_tz = ZoneInfo(TIMEZONE)

templates = Jinja2Templates(directory=BASE / "templates")
# Αλλάζει όταν αλλάζει το CSS, ώστε ο browser να μην κρατά παλιό αρχείο στυλ.
templates.env.globals["asset_version"] = hashlib.sha256(
    (BASE / "static" / "app.css").read_bytes()).hexdigest()[:10]
templates.env.filters["local"] = lambda dt: dt.astimezone(_tz).strftime("%d/%m/%Y %H:%M")
templates.env.filters["utclocal"] = (
    lambda dt: "" if dt is None
    else dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(_tz).strftime("%d/%m %H:%M")
)
def _month_name(key: str) -> str:
    from app.modules.finance.service import month_label

    try:
        return month_label(key)
    except Exception:  # noqa: BLE001
        return key


templates.env.filters["month_name"] = _month_name
templates.env.filters["eur"] = lambda cents: "" if cents is None else format_eur(cents)
templates.env.filters["ddmmyyyy"] = lambda d: "" if d is None else d.strftime("%d/%m/%Y")
templates.env.filters["hours"] = (
    lambda minutes: "" if minutes is None else f"{minutes / 60:g}".replace(".", ",")
)


class NotAuthenticated(Exception):
    pass


def get_db(request: Request):
    with request.app.state.session_factory() as session:
        yield session


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    if user is None:
        raise NotAuthenticated()
    return user


def flash(request: Request, message: str) -> None:
    request.session["flash"] = message


def pop_flash(request: Request) -> str | None:
    return request.session.pop("flash", None)


THEMES = {"calm": "Ήρεμο", "night": "Νυχτερινό", "vivid": "Ζωντανό"}
DEFAULT_THEME = "vivid"


def current_theme(request: Request) -> str:
    t = request.cookies.get("theme", DEFAULT_THEME)
    return t if t in THEMES else DEFAULT_THEME


def render(request: Request, name: str, context: dict | None = None, status_code: int = 200):
    def mail_drafts() -> int:
        if not request.session.get("uid"):
            return 0
        try:
            from app.modules.mail import service as ml

            with request.app.state.session_factory() as s:
                return ml.draft_count(s)
        except Exception:  # noqa: BLE001  (π.χ. πριν από το migration)
            return 0

    def reminders_due() -> int:
        if not request.session.get("uid"):
            return 0
        try:
            from app.modules.reminders import service as rem

            with request.app.state.session_factory() as s:
                return rem.attention_count(s)
        except Exception:  # noqa: BLE001
            return 0

    ctx = {"flash": pop_flash(request), "nav": request.url.path, "mail_drafts": mail_drafts,
           "reminders_due": reminders_due,
           "theme": current_theme(request), "themes": THEMES}
    ctx.update(context or {})
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
