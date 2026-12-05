"""Υπενθυμίσεις: καταχώριση, λίστες, ολοκλήρωση, αναβολή και αποστολή στην ώρα τους."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.reminders.models import REPEATS, Reminder
from app.modules.schedule import service as sch

AREAS = ["Διδασκαλία", "Έρευνα", "Μισθός", "ΙΕΚ", "Online",
         "Σπίτι", "Προσωπικά"]
DAYS = ["Δευ", "Τρί", "Τετ", "Πέμ", "Παρ", "Σάβ", "Κυρ"]


class ReminderError(Exception):
    pass


def to_utc(local_dt: datetime) -> datetime:
    """Τοπική ώρα Ελλάδας (χωρίς ζώνη) σε UTC χωρίς ζώνη, όπως τα μαθήματα."""
    return sch.to_utc_naive(local_dt.replace(tzinfo=sch._tz))


def parse_when(day: str, at: str | None) -> datetime:
    try:
        d = date.fromisoformat((day or "").strip())
        t = time.fromisoformat((at or "09:00").strip() or "09:00")
    except ValueError as exc:
        raise ReminderError("Η ημερομηνία ή η ώρα δεν είναι σωστή.") from exc
    return to_utc(datetime.combine(d, t))


def add(s: Session, *, text: str, due_at: datetime, repeat: str = "none",
        area: str | None = None, notes: str | None = None, created_by: str = "me") -> Reminder:
    text = (text or "").strip()
    if not text:
        raise ReminderError("Γράψε τι να σου θυμίσω.")
    if repeat not in REPEATS:
        raise ReminderError("Άγνωστη επανάληψη.")
    r = Reminder(text=text[:300], due_at=due_at, repeat=repeat,
                 area=(area or "").strip() or None, notes=(notes or "").strip() or None,
                 created_by=created_by)
    s.add(r)
    s.flush()
    return r


def update(s: Session, rid: int, *, text: str, due_at: datetime, repeat: str,
           area: str | None, notes: str | None) -> Reminder:
    r = get(s, rid)
    if not text.strip():
        raise ReminderError("Γράψε τι να σου θυμίσω.")
    r.text, r.repeat = text.strip()[:300], repeat if repeat in REPEATS else "none"
    r.area, r.notes = (area or "").strip() or None, (notes or "").strip() or None
    if r.due_at != due_at:
        r.due_at, r.notified_at = due_at, None
    r.done_at = None
    return r


def get(s: Session, rid: int) -> Reminder:
    r = s.get(Reminder, rid)
    if r is None or r.archived_at is not None:
        raise ReminderError("Δεν βρέθηκε η υπενθύμιση.")
    return r


def _add_months(d: datetime, n: int) -> datetime:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def next_due(r: Reminder) -> datetime | None:
    """Η επόμενη φορά για επαναλαμβανόμενη (στην τοπική ώρα, για να μένει ίδια η ώρα)."""
    if r.repeat == "none":
        return None
    loc = sch.local(r.due_at).replace(tzinfo=None)
    now = sch.local(sch.utc_now()).replace(tzinfo=None)
    while True:
        if r.repeat == "daily":
            loc += timedelta(days=1)
        elif r.repeat == "weekdays":
            loc += timedelta(days=1)
            while loc.weekday() >= 5:
                loc += timedelta(days=1)
        elif r.repeat == "weekly":
            loc += timedelta(days=7)
        elif r.repeat == "monthly":
            loc = _add_months(loc, 1)
        else:
            loc = _add_months(loc, 12)
        if loc > now:
            return to_utc(loc)


def complete(s: Session, rid: int) -> Reminder:
    r = get(s, rid)
    nxt = next_due(r)
    if nxt is None:
        r.done_at = datetime.now(UTC)
    else:
        r.due_at, r.notified_at = nxt, None
    return r


def snooze(s: Session, rid: int, minutes: int | None = None, tomorrow: bool = False) -> Reminder:
    r = get(s, rid)
    now = sch.utc_now()
    if tomorrow:
        loc_today = sch.local(now).date()
        r.due_at = to_utc(datetime.combine(loc_today + timedelta(days=1), time(9, 0)))
    else:
        r.due_at = now + timedelta(minutes=minutes or 60)
    r.notified_at, r.done_at = None, None
    return r


def archive(s: Session, rid: int) -> None:
    r = s.get(Reminder, rid)
    if r is not None:
        r.archived_at = datetime.now(UTC)


def _open(s: Session):  # noqa: ANN202
    return select(Reminder).where(Reminder.done_at.is_(None), Reminder.archived_at.is_(None))


@dataclass
class Board:
    overdue: list[Reminder]
    today: list[Reminder]
    upcoming: list[Reminder]
    done: list[Reminder]

    @property
    def attention(self) -> int:
        return len(self.overdue) + len(self.today)


def board(s: Session, now: datetime | None = None, days: int = 30) -> Board:
    now = now or sch.utc_now()
    today = sch.local(now).date()
    _start, end = sch.local_day_bounds(today)
    items = list(s.scalars(_open(s).order_by(Reminder.due_at)))
    overdue = [r for r in items if r.due_at <= now]
    todays = [r for r in items if now < r.due_at < end]
    upcoming = [r for r in items if r.due_at >= end and r.due_at < end + timedelta(days=days)]
    done = list(s.scalars(select(Reminder).where(Reminder.done_at.is_not(None),
                                                 Reminder.archived_at.is_(None))
                          .order_by(Reminder.done_at.desc()).limit(10)))
    return Board(overdue, todays, upcoming, done)


def attention_count(s: Session) -> int:
    return board(s).attention


def when_label(r: Reminder, now: datetime | None = None) -> str:
    now = now or sch.utc_now()
    loc = sch.local(r.due_at)
    today = sch.local(now).date()
    hm = loc.strftime("%H:%M")
    if loc.date() == today:
        return f"σήμερα {hm}"
    if loc.date() == today + timedelta(days=1):
        return f"αύριο {hm}"
    if loc.date() == today - timedelta(days=1):
        return f"χθες {hm}"
    return f"{DAYS[loc.weekday()]} {loc.day}/{loc.month} {hm}"


def due_for_push(s: Session, now: datetime | None = None) -> list[Reminder]:
    now = now or sch.utc_now()
    return list(s.scalars(_open(s).where(Reminder.due_at <= now, Reminder.notified_at.is_(None),
                                         Reminder.due_at > now - timedelta(hours=12))
                          .order_by(Reminder.due_at)))


def run(s: Session, sender, now: datetime | None = None) -> int:  # noqa: ANN001
    """Κάθε λεπτό: στέλνει όσες ήρθε η ώρα τους. Αγνοεί τις ήσυχες ώρες: την ώρα την όρισες εσύ."""
    from app.modules.notify import service as ntf

    now = now or sch.utc_now()
    sent = 0
    for r in due_for_push(s, now):
        body = r.notes or (r.area or "Υπενθύμιση")
        notice = ntf.Notice(f"rem:{r.id}:{r.due_at:%Y%m%d%H%M}", "reminder", r.text, body,
                            "/reminders",
                            actions=[{"action": "done", "title": "Έγινε",
                                      "url": f"/reminders/{r.id}/done"},
                                     {"action": "snooze", "title": "Σε 1 ώρα",
                                      "url": f"/reminders/{r.id}/snooze"}])
        ntf.deliver(s, notice, sender)
        r.notified_at = now
        sent += 1
    s.flush()
    return sent
