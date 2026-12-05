"""Μαθήματα: συγχρονισμός με το ημερολόγιο, ακυρώσεις, αναπληρώσεις, αξία.

Κανόνες (από τις απαντήσεις του Κωνσταντίνου):
- Το Google Calendar είναι η κύρια πηγή του προγράμματος.
- Τίτλος γεγονότος = τίτλος ημερολογίου μαθητή ή τμήματος (χωρίς διάκριση τόνων/κεφαλαίων).
- Μάθημα που πέρασε χωρίς ακύρωση θεωρείται ότι έγινε.
- Ακυρωμένο μάθημα δεν χρεώνεται ποτέ.
- Αν φταίει ο καθηγητής, η αναπλήρωση είναι υποχρεωτική και μένει εκκρεμότητα.
- Γεγονός που διαγράφεται από το ημερολόγιο γίνεται ακύρωση που περιμένει απάντηση:
  ποιος ακύρωσε.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.tools import tool
from app.config import TIMEZONE
from app.core import audit
from app.core.models import Setting
from app.core.money import charge_for_minutes
from app.core.text import fold
from app.modules.agreements.models import Agreement
from app.modules.agreements.service import rate_on
from app.modules.directory.models import ClassGroup, Student
from app.modules.directory.service import ValidationError
from app.modules.schedule.calendar_source import CalendarSource, GEvent, to_utc_naive
from app.modules.schedule.models import CalendarAlias, CalendarEvent, Lesson, LessonNote

_tz = ZoneInfo(TIMEZONE)
IGNORED_TITLES_KEY = "calendar.ignored_titles"
LAST_SYNC_KEY = "google.last_sync_at"
LAST_ERROR_KEY = "google.last_error"
CALENDAR_ID_KEY = "google.calendar_id"
WINDOW_PAST = timedelta(days=14)
WINDOW_FUTURE = timedelta(days=35)
DELETED_REASON = "Διαγράφηκε από το ημερολόγιο. Ποιος ακύρωσε;"


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def local(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC).astimezone(_tz)


def local_day_bounds(day: date) -> tuple[datetime, datetime]:
    start = to_utc_naive(datetime.combine(day, time(0, 0), tzinfo=_tz))
    end = to_utc_naive(datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=_tz))
    return start, end


# ---------- Ρυθμίσεις ----------

def get_setting(s: Session, key: str, default: str | None = None) -> str | None:
    row = s.get(Setting, key)
    return row.value if row else default


def set_setting(s: Session, key: str, value: str | None) -> None:
    row = s.get(Setting, key)
    if value is None:
        if row:
            s.delete(row)
        return
    if row is None:
        s.add(Setting(key=key, value=value))
    else:
        row.value = value


# ---------- Αντιστοίχιση τίτλων ----------

@dataclass
class Target:
    student_id: int | None = None
    class_group_id: int | None = None

    @property
    def key(self) -> tuple:
        return (self.student_id, self.class_group_id)


class Matcher:
    """Αντιστοιχίζει τίτλο γεγονότος σε μαθητή, τμήμα ή «αγνόησε»."""

    IGNORE = "ignore"
    AMBIGUOUS = "ambiguous"

    def __init__(self, s: Session):
        self.map: dict[str, set] = {}
        for st in s.scalars(select(Student).where(Student.archived_at.is_(None))):
            self._add(st.calendar_title or st.first_name, Target(student_id=st.id))
        for g in s.scalars(select(ClassGroup).where(ClassGroup.archived_at.is_(None))):
            self._add(g.calendar_title or g.name, Target(class_group_id=g.id))
        self.aliases: dict[str, CalendarAlias] = {
            a.title_key: a for a in s.scalars(select(CalendarAlias))}
        self.ignored = {fold(t) for t in json.loads(get_setting(s, IGNORED_TITLES_KEY, "[]"))}

    def _add(self, title: str, target: Target) -> None:
        self.map.setdefault(fold(title), set()).add(target.key)

    def match(self, title: str):  # noqa: ANN201
        key = fold(title)
        if not key:
            return None
        alias = self.aliases.get(key)
        if alias is not None:
            return self.IGNORE if alias.ignore else Target(alias.student_id, alias.class_group_id)
        if key in self.ignored:
            return self.IGNORE
        found = self.map.get(key)
        if not found:
            return None
        if len(found) > 1:
            return self.AMBIGUOUS
        sid, gid = next(iter(found))
        return Target(sid, gid)


def agreement_for(s: Session, target: Target, day: date) -> Agreement | None:
    q = select(Agreement).where(Agreement.archived_at.is_(None))
    if target.student_id:
        q = q.where(Agreement.student_id == target.student_id)
    else:
        q = q.where(Agreement.class_group_id == target.class_group_id)
    ags = list(s.scalars(q.order_by(Agreement.id)))
    for ag in ags:
        if ag.rates and min(r.valid_from for r in ag.rates) <= day:
            return ag
    return ags[0] if ags else None


# ---------- Συγχρονισμός ----------

@dataclass
class SyncReport:
    seen: int = 0
    created: int = 0
    updated: int = 0
    cancelled: int = 0
    completed: int = 0
    unmatched_titles: set[str] = field(default_factory=set)

    def text(self) -> str:
        parts = [f"{self.seen} γεγονότα", f"{self.created} νέα μαθήματα",
                 f"{self.updated} αλλαγές", f"{self.cancelled} διαγραφές"]
        if self.unmatched_titles:
            parts.append(f"{len(self.unmatched_titles)} άγνωστοι τίτλοι")
        return ", ".join(parts)


def _lesson_snapshot(lesson: Lesson) -> dict:
    return {"start_at": lesson.start_at, "end_at": lesson.end_at, "status": lesson.status,
            "student_id": lesson.student_id, "class_group_id": lesson.class_group_id,
            "cancelled_by": lesson.cancelled_by}


def _flag(lesson: Lesson, reason: str) -> None:
    lesson.needs_review = True
    lesson.review_reason = reason


def _process(s: Session, matcher: Matcher, ce: CalendarEvent, ev: GEvent, now: datetime,
             report: SyncReport) -> None:
    ce.title, ce.start_at, ce.end_at = ev.title, ev.start, ev.end
    ce.all_day, ce.status, ce.google_updated = ev.all_day, ev.status, ev.updated
    ce.last_seen_at = now
    lesson = s.scalar(select(Lesson).where(Lesson.calendar_event_id == ce.id)) if ce.id else None
    if ce.kind == "dismissed" and lesson is None:
        return  # ο χρήστης είπε ότι αυτό το γεγονός δεν είναι μάθημα

    if ev.status == "cancelled":
        if lesson is not None and lesson.status == "scheduled":
            before = _lesson_snapshot(lesson)
            lesson.status, lesson.cancelled_by = "cancelled", None
            _flag(lesson, DELETED_REASON)
            report.cancelled += 1
            audit.record(s, actor="system", action="lesson.calendar_deleted", entity="lesson",
                         entity_id=lesson.id, before=before, after=_lesson_snapshot(lesson))
        elif lesson is not None and lesson.status == "done":
            _flag(lesson, "Το γεγονός διαγράφηκε, αλλά το μάθημα είχε σημειωθεί ότι έγινε.")
        return

    if ev.all_day or ev.start is None or ev.end is None or ev.end <= ev.start:
        ce.kind = "all_day"
        return

    result = matcher.match(ev.title)
    if not isinstance(result, Target):
        ce.kind = "ignored" if result == Matcher.IGNORE else "unmatched"
        if ce.kind == "unmatched":
            report.unmatched_titles.add(ev.title)
        if lesson is not None and not lesson.needs_review:
            _flag(lesson, f"Ο τίτλος στο ημερολόγιο άλλαξε σε «{ev.title}».")
        return

    ce.kind = "lesson"
    day = local(ev.start).date()
    if lesson is None:
        ag = agreement_for(s, result, day)
        lesson = Lesson(student_id=result.student_id, class_group_id=result.class_group_id,
                        agreement_id=ag.id if ag else None, start_at=ev.start, end_at=ev.end,
                        status="scheduled", source="google", calendar_event_id=ce.id)
        s.add(lesson)
        s.flush()
        report.created += 1
        audit.record(s, actor="system", action="lesson.create", entity="lesson",
                     entity_id=lesson.id, after=_lesson_snapshot(lesson))
        return

    before = _lesson_snapshot(lesson)
    changed = False
    if lesson.status == "cancelled" and lesson.cancelled_by is None:
        # το γεγονός επανήλθε στο ημερολόγιο
        lesson.status = "scheduled"
        if lesson.review_reason == DELETED_REASON:
            lesson.needs_review, lesson.review_reason = False, None
        changed = True
    if (lesson.start_at, lesson.end_at) != (ev.start, ev.end):
        lesson.start_at, lesson.end_at = ev.start, ev.end
        if lesson.status == "done":
            _flag(lesson, "Άλλαξε η ώρα σε μάθημα που είχε ήδη σημειωθεί ότι έγινε.")
        changed = True
    if (lesson.student_id, lesson.class_group_id) != result.key:
        if lesson.status == "scheduled":
            ag = agreement_for(s, result, day)
            lesson.student_id, lesson.class_group_id = result.key
            lesson.agreement_id = ag.id if ag else None
        else:
            _flag(lesson, f"Ο τίτλος άλλαξε σε «{ev.title}» μετά την ολοκλήρωση/ακύρωση.")
        changed = True
    if changed:
        report.updated += 1
        audit.record(s, actor="system", action="lesson.calendar_update", entity="lesson",
                     entity_id=lesson.id, before=before, after=_lesson_snapshot(lesson))


def complete_past_lessons(s: Session, now: datetime) -> int:
    """Μάθημα που τελείωσε χωρίς ακύρωση θεωρείται ότι έγινε."""
    n = 0
    for lesson in s.scalars(select(Lesson).where(Lesson.status == "scheduled",
                                                 Lesson.end_at <= now)):
        lesson.status = "done"
        audit.record(s, actor="system", action="lesson.auto_done", entity="lesson",
                     entity_id=lesson.id)
        n += 1
    return n


def sync(s: Session, source: CalendarSource, now: datetime | None = None,
         start: datetime | None = None, end: datetime | None = None) -> SyncReport:
    now = now or utc_now()
    start = start or now - WINDOW_PAST
    end = end or now + WINDOW_FUTURE
    matcher = Matcher(s)
    report = SyncReport()
    cal = source.calendar_id
    existing = {ce.google_id: ce for ce in s.scalars(
        select(CalendarEvent).where(CalendarEvent.calendar_id == cal))}
    seen: set[str] = set()
    for ev in source.list_events(start, end):
        report.seen += 1
        seen.add(ev.id)
        ce = existing.get(ev.id)
        if ce is None:
            ce = CalendarEvent(calendar_id=cal, google_id=ev.id)
            s.add(ce)
            s.flush()
            existing[ev.id] = ce
        _process(s, matcher, ce, ev, now, report)

    # Γεγονότα που ξέραμε μέσα στο παράθυρο αλλά δεν ήρθαν: μετακινήθηκαν ή χάθηκαν.
    for gid, ce in existing.items():
        if gid in seen or ce.status == "cancelled" or ce.start_at is None:
            continue
        if not (start <= ce.start_at < end):
            continue
        ev = source.get_event(gid) or GEvent(gid, ce.title, ce.start_at, ce.end_at,
                                             status="cancelled")
        _process(s, matcher, ce, ev, now, report)

    report.completed = complete_past_lessons(s, now)
    set_setting(s, LAST_SYNC_KEY, now.isoformat())
    set_setting(s, LAST_ERROR_KEY, None)
    s.flush()
    return report


def rematch_unmatched(s: Session) -> int:
    """Μετά από νέα αντιστοίχιση τίτλου, δημιουργεί μαθήματα από τα αποθηκευμένα γεγονότα."""
    matcher = Matcher(s)
    report = SyncReport()
    now = utc_now()
    for ce in list(s.scalars(select(CalendarEvent).where(
            CalendarEvent.kind.in_(("unmatched", "ignored")),
            CalendarEvent.status != "cancelled"))):
        ev = GEvent(ce.google_id, ce.title, ce.start_at, ce.end_at, ce.all_day, ce.status,
                    ce.google_updated)
        _process(s, matcher, ce, ev, now, report)
    complete_past_lessons(s, now)
    s.flush()
    return report.created


# ---------- Αντιστοίχιση από τον χρήστη ----------

def unmatched_titles(s: Session) -> list[dict]:
    rows: dict[str, dict] = {}
    for ce in s.scalars(select(CalendarEvent).where(CalendarEvent.kind == "unmatched",
                                                   CalendarEvent.status != "cancelled")
                        .order_by(CalendarEvent.start_at)):
        r = rows.setdefault(fold(ce.title), {"title": ce.title, "count": 0, "next": None,
                                             "last": None})
        r["count"] += 1
        r["last"] = ce.start_at
        r["next"] = r["next"] or ce.start_at
    return sorted(rows.values(), key=lambda r: -r["count"])


def assign_title(s: Session, title: str, *, student_id: int | None = None,
                 class_group_id: int | None = None, ignore: bool = False) -> CalendarAlias:
    key = fold(title)
    if not key:
        raise ValidationError("Κενός τίτλος")
    if not ignore and (student_id is None) == (class_group_id is None):
        raise ValidationError("Διάλεξε μαθητή ή τμήμα")
    alias = s.scalar(select(CalendarAlias).where(CalendarAlias.title_key == key))
    if alias is None:
        alias = CalendarAlias(title_key=key, title=title)
        s.add(alias)
    alias.ignore = ignore
    alias.student_id = None if ignore else student_id
    alias.class_group_id = None if ignore else class_group_id
    s.flush()
    audit.record(s, actor="user", action="calendar.assign_title", entity="calendar_alias",
                 entity_id=alias.id, after={"title": title, "ignore": ignore,
                                            "student_id": student_id,
                                            "class_group_id": class_group_id})
    rematch_unmatched(s)
    return alias


# ---------- Ενέργειες σε μάθημα ----------

def _get(s: Session, lesson_id: int) -> Lesson:
    lesson = s.get(Lesson, lesson_id)
    if lesson is None:
        raise ValidationError("Το μάθημα δεν βρέθηκε")
    return lesson


def cancel_lesson(s: Session, lesson_id: int, by: str, reason: str | None = None,
                  makeup: bool | None = None) -> Lesson:
    if by not in ("teacher", "student", "organization"):
        raise ValidationError("Διάλεξε ποιος ακύρωσε")
    lesson = _get(s, lesson_id)
    before = _lesson_snapshot(lesson)
    lesson.status, lesson.cancelled_by = "cancelled", by
    lesson.cancel_reason = (reason or "").strip() or None
    lesson.makeup_required = (by == "teacher") if makeup is None else makeup
    lesson.needs_review, lesson.review_reason = False, None
    audit.record(s, actor="user", action="lesson.cancel", entity="lesson", entity_id=lesson.id,
                 before=before, after=_lesson_snapshot(lesson), reason=reason)
    return lesson


def mark_done(s: Session, lesson_id: int) -> Lesson:
    lesson = _get(s, lesson_id)
    before = _lesson_snapshot(lesson)
    lesson.status, lesson.cancelled_by, lesson.cancel_reason = "done", None, None
    lesson.makeup_required = False
    lesson.needs_review, lesson.review_reason = False, None
    audit.record(s, actor="user", action="lesson.done", entity="lesson", entity_id=lesson.id,
                 before=before, after=_lesson_snapshot(lesson))
    return lesson


def resolve_review(s: Session, lesson_id: int) -> Lesson:
    lesson = _get(s, lesson_id)
    lesson.needs_review, lesson.review_reason = False, None
    audit.record(s, actor="user", action="lesson.review_ok", entity="lesson",
                 entity_id=lesson.id)
    return lesson


def delete_lesson(s: Session, lesson_id: int) -> None:
    """Μόνο από τον χρήστη: «δεν ήταν μάθημα». Ο agent δεν διαγράφει ποτέ."""
    lesson = _get(s, lesson_id)
    if s.scalar(select(Lesson.id).where(Lesson.makeup_for_id == lesson.id)):
        raise ValidationError("Το μάθημα έχει συνδεδεμένη αναπλήρωση")
    snap = _lesson_snapshot(lesson)
    if lesson.calendar_event is not None:
        lesson.calendar_event.kind = "dismissed"  # να μην ξαναδημιουργηθεί στον συγχρονισμό
    s.delete(lesson)
    audit.record(s, actor="user", action="lesson.delete", entity="lesson", entity_id=lesson_id,
                 before=snap)


def link_makeup(s: Session, lesson_id: int, makeup_for_id: int | None) -> Lesson:
    lesson = _get(s, lesson_id)
    if makeup_for_id is not None:
        original = _get(s, makeup_for_id)
        if original.status != "cancelled":
            raise ValidationError("Αναπλήρωση γίνεται μόνο για ακυρωμένο μάθημα")
        if (original.student_id, original.class_group_id) != (lesson.student_id,
                                                              lesson.class_group_id):
            raise ValidationError("Η αναπλήρωση πρέπει να αφορά τον ίδιο μαθητή ή τμήμα")
    lesson.makeup_for_id = makeup_for_id
    audit.record(s, actor="user", action="lesson.link_makeup", entity="lesson",
                 entity_id=lesson.id, after={"makeup_for_id": makeup_for_id})
    return lesson


def add_manual_lesson(s: Session, *, student_id: int | None, class_group_id: int | None,
                      day: date, start: time, minutes: int, notes: str | None = None) -> Lesson:
    target = Target(student_id, class_group_id)
    if (student_id is None) == (class_group_id is None):
        raise ValidationError("Διάλεξε μαθητή ή τμήμα")
    if minutes <= 0:
        raise ValidationError("Η διάρκεια πρέπει να είναι θετική")
    start_at = to_utc_naive(datetime.combine(day, start, tzinfo=_tz))
    ag = agreement_for(s, target, day)
    lesson = Lesson(student_id=student_id, class_group_id=class_group_id,
                    agreement_id=ag.id if ag else None, start_at=start_at,
                    end_at=start_at + timedelta(minutes=minutes), source="manual",
                    status="done" if start_at + timedelta(minutes=minutes) <= utc_now()
                    else "scheduled", notes=(notes or "").strip() or None)
    s.add(lesson)
    s.flush()
    audit.record(s, actor="user", action="lesson.create_manual", entity="lesson",
                 entity_id=lesson.id, after=_lesson_snapshot(lesson))
    return lesson


# ---------- Αξία και αναφορές ----------

def lesson_value_cents(lesson: Lesson) -> int:
    """Αξία μαθήματος βάσει συμφωνίας. Ακυρωμένο = 0."""
    if lesson.status == "cancelled" or lesson.agreement is None:
        return 0
    ag = lesson.agreement
    try:
        rate = rate_on(ag, local(lesson.start_at).date())
    except ValidationError:  # χωρίς τιμή σε ισχύ εκείνη την ημέρα
        return 0
    if lesson.class_group is not None:
        return rate * lesson.class_group.units_per_meeting
    return charge_for_minutes(rate, ag.unit_minutes, lesson.minutes)


def teaching_minutes(lesson: Lesson) -> int:
    """Διδακτικός χρόνος: για τμήματα μετρούν οι διδακτικές ώρες, όχι τα διαλείμματα."""
    if lesson.class_group is not None and lesson.agreement is not None:
        return lesson.class_group.units_per_meeting * lesson.agreement.unit_minutes
    return lesson.minutes


@tool(level=1)
def lessons_between(s: Session, start_day: date, end_day: date) -> list[Lesson]:
    """Τα μαθήματα από start_day έως και end_day (ώρα Ελλάδας)."""
    start, _ = local_day_bounds(start_day)
    _, end = local_day_bounds(end_day)
    return list(s.scalars(select(Lesson).where(Lesson.start_at >= start, Lesson.start_at < end)
                          .order_by(Lesson.start_at)))


def lessons_for_student(s: Session, student_id: int) -> list[Lesson]:
    return list(s.scalars(select(Lesson).where(Lesson.student_id == student_id)
                          .order_by(Lesson.start_at)))


def other_events_between(s: Session, start_day: date, end_day: date) -> list[CalendarEvent]:
    start, _ = local_day_bounds(start_day)
    _, end = local_day_bounds(end_day)
    return list(s.scalars(select(CalendarEvent).where(
        CalendarEvent.start_at >= start, CalendarEvent.start_at < end,
        CalendarEvent.status != "cancelled",
        CalendarEvent.kind.in_(("ignored", "unmatched"))).order_by(CalendarEvent.start_at)))


@dataclass
class PeriodSummary:
    lessons: int = 0
    done: int = 0
    cancelled: int = 0
    teaching_minutes: int = 0
    value_cents: int = 0
    by_activity: dict[str, int] = field(default_factory=dict)


def summarize_lessons(lessons: list[Lesson]) -> PeriodSummary:
    out = PeriodSummary()
    for lesson in lessons:
        out.lessons += 1
        if lesson.status == "cancelled":
            out.cancelled += 1
            continue
        if lesson.status == "done":
            out.done += 1
        out.teaching_minutes += teaching_minutes(lesson)
        value = lesson_value_cents(lesson)
        out.value_cents += value
        name = lesson.agreement.activity.name if lesson.agreement else "Χωρίς συμφωνία"
        out.by_activity[name] = out.by_activity.get(name, 0) + value
    return out


@tool(level=1)
def attention_items(s: Session) -> dict:
    """Ό,τι χρειάζεται απόφαση: ακυρώσεις χωρίς αιτία, αναπληρώσεις, άγνωστοι τίτλοι."""
    review = list(s.scalars(select(Lesson).where(Lesson.needs_review.is_(True))
                            .order_by(Lesson.start_at)))
    made_up = select(Lesson.makeup_for_id).where(Lesson.makeup_for_id.is_not(None))
    makeups = list(s.scalars(select(Lesson).where(
        Lesson.status == "cancelled", Lesson.makeup_required.is_(True),
        Lesson.id.not_in(made_up)).order_by(Lesson.start_at)))
    no_agreement = list(s.scalars(select(Lesson).where(Lesson.agreement_id.is_(None),
                                                       Lesson.status != "cancelled")))
    return {"review": review, "makeups": makeups, "unmatched": unmatched_titles(s),
            "no_agreement": no_agreement}


def makeup_candidates(s: Session, lesson: Lesson) -> list[Lesson]:
    """Ακυρωμένα μαθήματα του ίδιου μαθητή/τμήματος που περιμένουν αναπλήρωση."""
    made_up = select(Lesson.makeup_for_id).where(Lesson.makeup_for_id.is_not(None),
                                                 Lesson.id != lesson.id)
    q = select(Lesson).where(Lesson.status == "cancelled", Lesson.makeup_required.is_(True),
                             Lesson.id.not_in(made_up), Lesson.id != lesson.id)
    if lesson.student_id:
        q = q.where(Lesson.student_id == lesson.student_id)
    else:
        q = q.where(Lesson.class_group_id == lesson.class_group_id)
    return list(s.scalars(q.order_by(Lesson.start_at)))


# ---------- Σημειώσεις μαθήματος ----------

def save_note(s: Session, lesson_id: int, topic: str | None, homework: str | None,
              actor: str = "user") -> LessonNote | None:
    lesson = _get(s, lesson_id)
    topic = (topic or "").strip() or None
    homework = (homework or "").strip() or None
    note = lesson.note
    before = {"topic": note.topic, "homework": note.homework} if note else None
    if topic is None and homework is None:
        if note is not None:
            s.delete(note)
            lesson.note = None
    else:
        if note is None:
            note = LessonNote(lesson_id=lesson.id)
            lesson.note = note
        note.topic, note.homework = topic, homework
    s.flush()
    audit.record(s, actor=actor, action="lesson.note", entity="lesson", entity_id=lesson.id,
                 before=before, after={"topic": topic, "homework": homework})
    return lesson.note


def _same_target(q, lesson: Lesson):  # noqa: ANN001, ANN202
    if lesson.student_id:
        return q.where(Lesson.student_id == lesson.student_id)
    return q.where(Lesson.class_group_id == lesson.class_group_id)


@tool(level=1)
def previous_note(s: Session, lesson: Lesson) -> LessonNote | None:
    """Η πιο πρόσφατη σημείωση από προηγούμενο μάθημα του ίδιου μαθητή ή τμήματος."""
    q = select(LessonNote).join(Lesson).where(Lesson.start_at < lesson.start_at,
                                              Lesson.id != lesson.id)
    return s.scalar(_same_target(q, lesson).order_by(Lesson.start_at.desc()))


def previous_lesson(s: Session, lesson: Lesson) -> Lesson | None:
    q = select(Lesson).where(Lesson.start_at < lesson.start_at, Lesson.id != lesson.id,
                             Lesson.status == "done")
    return s.scalar(_same_target(q, lesson).order_by(Lesson.start_at.desc()))


@tool(level=1)
def next_lesson(s: Session, now: datetime | None = None) -> Lesson | None:
    """Το επόμενο (ή το τρέχον) μάθημα που δεν έχει ακυρωθεί."""
    now = now or utc_now()
    return s.scalar(select(Lesson).where(Lesson.status == "scheduled", Lesson.end_at > now)
                    .order_by(Lesson.start_at))


def humanize_until(start: datetime, now: datetime) -> str:
    """«σε 2 ώρες και 10 λεπτά», «τώρα», «αύριο στις 17:00»."""
    delta = start - now
    minutes = int(delta.total_seconds() // 60)
    if minutes <= 0:
        return "τώρα"
    start_local, now_local = local(start), local(now)
    if start_local.date() != now_local.date():
        days = (start_local.date() - now_local.date()).days
        when = "αύριο" if days == 1 else f"σε {days} μέρες"
        return f"{when} στις {start_local:%H:%M}"
    h, m = divmod(minutes, 60)
    if h == 0:
        return f"σε {m} λεπτά"
    hours = "1 ώρα" if h == 1 else f"{h} ώρες"
    return f"σε {hours}" + (f" και {m} λεπτά" if m else "")


# ---------- Εγγραφή στο ημερολόγιο ----------

def find_conflicts(s: Session, start: datetime, end: datetime,
                   ignore_lesson_id: int | None = None) -> list[str]:
    """Ό,τι πέφτει πάνω στο διάστημα: μαθήματα (όχι ακυρωμένα) και άλλα γεγονότα."""
    out = []
    for lesson in s.scalars(select(Lesson).where(Lesson.status != "cancelled",
                                                 Lesson.start_at < end, Lesson.end_at > start)):
        if lesson.id != ignore_lesson_id:
            out.append(f"{lesson.target_name} {local(lesson.start_at):%H:%M} έως "
                       f"{local(lesson.end_at):%H:%M}")
    for ce in s.scalars(select(CalendarEvent).where(
            CalendarEvent.status != "cancelled", CalendarEvent.all_day.is_(False),
            CalendarEvent.kind.in_(("ignored", "unmatched", "dismissed")),
            CalendarEvent.start_at < end, CalendarEvent.end_at > start)):
        out.append(f"{ce.title} {local(ce.start_at):%H:%M} έως {local(ce.end_at):%H:%M}")
    return out


def calendar_title_for(s: Session, target: Target) -> str:
    if target.student_id:
        st = s.get(Student, target.student_id)
        return st.calendar_title or st.first_name
    g = s.get(ClassGroup, target.class_group_id)
    return g.calendar_title or g.name


class ConflictError(ValidationError):
    def __init__(self, conflicts: list[str]):
        super().__init__("Η ώρα πέφτει πάνω σε: " + "; ".join(conflicts))
        self.conflicts = conflicts


@tool(level=3)
def schedule_in_calendar(s: Session, source: CalendarSource, *, student_id: int | None = None,
                         class_group_id: int | None = None, day: date, start: time,
                         minutes: int, makeup_for_id: int | None = None,
                         allow_conflicts: bool = False, actor: str = "user",
                         now: datetime | None = None) -> Lesson:
    """Βάζει μάθημα (ή αναπλήρωση) στο Google Calendar και στην εφαρμογή.

    Επίπεδο 3: ο agent χρειάζεται επιβεβαίωση, γιατί γράφει σε εξωτερικό σύστημα.
    """
    target = Target(student_id, class_group_id)
    if (student_id is None) == (class_group_id is None):
        raise ValidationError("Διάλεξε μαθητή ή τμήμα")
    if minutes <= 0 or minutes > 6 * 60:
        raise ValidationError("Μη έγκυρη διάρκεια")
    start_at = to_utc_naive(datetime.combine(day, start, tzinfo=_tz))
    end_at = start_at + timedelta(minutes=minutes)
    if start_at < (now or utc_now()) - timedelta(hours=1):
        raise ValidationError("Η ώρα είναι στο παρελθόν")
    original = None
    if makeup_for_id is not None:
        original = _get(s, makeup_for_id)
        if original.status != "cancelled":
            raise ValidationError("Αναπλήρωση γίνεται μόνο για ακυρωμένο μάθημα")
        if (original.student_id, original.class_group_id) != target.key:
            raise ValidationError("Η αναπλήρωση πρέπει να αφορά τον ίδιο μαθητή ή τμήμα")
    conflicts = find_conflicts(s, start_at, end_at)
    if conflicts and not allow_conflicts:
        raise ConflictError(conflicts)
    title = calendar_title_for(s, target)
    description = None
    if original is not None:
        description = (f"Αναπλήρωση για το μάθημα της {local(original.start_at):%d/%m %H:%M} "
                       "(TeachOS)")
    ev = source.create_event(title, start_at, end_at, description)
    ce = CalendarEvent(calendar_id=source.calendar_id, google_id=ev.id, title=title,
                       start_at=ev.start or start_at, end_at=ev.end or end_at,
                       status="confirmed", kind="lesson", google_updated=ev.updated,
                       last_seen_at=utc_now())
    s.add(ce)
    s.flush()
    ag = agreement_for(s, target, day)
    lesson = Lesson(student_id=student_id, class_group_id=class_group_id,
                    agreement_id=ag.id if ag else None, start_at=ce.start_at, end_at=ce.end_at,
                    status="scheduled", source="google", calendar_event_id=ce.id,
                    makeup_for_id=makeup_for_id)
    s.add(lesson)
    s.flush()
    audit.record(s, actor=actor, action="lesson.create_in_calendar", entity="lesson",
                 entity_id=lesson.id, after={**_lesson_snapshot(lesson),
                                             "google_id": ev.id, "makeup_for_id": makeup_for_id,
                                             "conflicts": conflicts})
    return lesson
