"""Σελίδες: Σήμερα, Εβδομάδα, μάθημα, άγνωστοι τίτλοι, Google."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import __version__, services
from app.core.models import User
from app.integrations import google
from app.modules.directory import service as directory
from app.modules.directory.models import ClassGroup
from app.modules.directory.service import ValidationError
from app.modules.schedule import service as sch
from app.modules.schedule.models import CANCELLED_BY_LABELS, Lesson
from app.web import current_user, flash, get_db, render

router = APIRouter()
DAY_NAMES = ["Δευτέρα", "Τρίτη", "Τετάρτη", "Πέμπτη", "Παρασκευή", "Σάββατο", "Κυριακή"]
MONTHS = ["Ιανουαρίου", "Φεβρουαρίου", "Μαρτίου", "Απριλίου", "Μαΐου", "Ιουνίου", "Ιουλίου",
          "Αυγούστου", "Σεπτεμβρίου", "Οκτωβρίου", "Νοεμβρίου", "Δεκεμβρίου"]


def today_local() -> date:
    return sch.local(sch.utc_now()).date()


def day_title(d: date) -> str:
    return f"{DAY_NAMES[d.weekday()]} {d.day} {MONTHS[d.month - 1]}"


def _google_status(s: Session) -> dict:
    last = sch.get_setting(s, sch.LAST_SYNC_KEY)
    return {"connected": google.is_connected(), "missing": google.missing_scopes(),
            "last_sync": datetime.fromisoformat(last) if last else None,
            "error": sch.get_setting(s, sch.LAST_ERROR_KEY),
            "calendar_id": sch.get_setting(s, sch.CALENDAR_ID_KEY, "primary")}


def _entries(s: Session, start: date, end: date) -> dict[date, list[dict]]:
    """Μαθήματα και λοιπά γεγονότα ανά ημέρα, ταξινομημένα κατά ώρα."""
    days: dict[date, list[dict]] = {}
    for lesson in sch.lessons_between(s, start, end):
        days.setdefault(sch.local(lesson.start_at).date(), []).append(
            {"kind": "lesson", "lesson": lesson, "start": sch.local(lesson.start_at),
             "end": sch.local(lesson.end_at), "value": sch.lesson_value_cents(lesson)})
    for ev in sch.other_events_between(s, start, end):
        days.setdefault(sch.local(ev.start_at).date(), []).append(
            {"kind": ev.kind, "event": ev, "start": sch.local(ev.start_at),
             "end": sch.local(ev.end_at) if ev.end_at else None})
    for items in days.values():
        items.sort(key=lambda e: e["start"])
    return days


def _next_info(db: Session, now: datetime, pay_due: dict) -> dict | None:
    lesson = sch.next_lesson(db, now)
    if lesson is None:
        return None
    goals = []
    if lesson.student is not None:
        goals = [g for g in lesson.student.goals if g.status in ("planned", "preparing")]
    prev = sch.previous_lesson(db, lesson)
    return {"lesson": lesson, "start": sch.local(lesson.start_at),
            "end": sch.local(lesson.end_at), "until": sch.humanize_until(lesson.start_at, now),
            "running": lesson.start_at <= now, "note": sch.previous_note(db, lesson),
            "prev": prev, "prev_start": sch.local(prev.start_at) if prev else None,
            "goals": goals, "pay": pay_due.get(lesson.id),
            "value": sch.lesson_value_cents(lesson)}


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db),
              user: User = Depends(current_user)):
    from app.modules.finance import service as fin

    now = sch.utc_now()
    today = sch.local(now).date()
    monday = today - timedelta(days=today.weekday())
    entries = _entries(db, today, today + timedelta(days=1))
    money = fin.finance_attention(db, now)
    pay_due = {b.next_lesson.id: b.due_amount_cents for b in money.students_due
               if b.next_lesson is not None and b.mode == "prepaid"}
    month = fin.month_key(today)
    income = fin.income_by_month(db, month, month)[0]
    month_lessons = sch.lessons_between(db, fin.month_first(month), fin.month_last(month))
    expected_month = sum(sch.lesson_value_cents(x) for x in month_lessons
                         if x.status != "cancelled")
    today_lessons = sch.lessons_between(db, today, today)
    owed = sum(b.due_amount_cents for b in money.students_due) + \
        sum(m.remaining_cents for _o, m in money.org_due)
    hour = sch.local(now).hour
    greeting = "Καλημέρα" if 5 <= hour < 13 else ("Καλησπέρα" if hour < 21 else "Καληνύχτα")
    from app.modules.reminders import service as rem

    return render(request, "dashboard.html", {
        "user": user, "version": __version__, "greeting": greeting,
        "rb": rem.board(db, now, days=0), "rem_label": rem.when_label,
        "health": services.backup_health(request.app.state.settings),
        "today": today, "today_title": day_title(today),
        "today_items": entries.get(today, []),
        "tomorrow_items": entries.get(today + timedelta(days=1), []),
        "tomorrow_title": day_title(today + timedelta(days=1)),
        "next": _next_info(db, now, pay_due),
        "kpi": {
            "today": sch.summarize_lessons(today_lessons),
            "week": sch.summarize_lessons(sch.lessons_between(db, monday,
                                                              monday + timedelta(days=6))),
            "month_earned": income.earned_total, "month_expected": expected_month,
            "month_received": income.received_total, "month_label": fin.month_label(month),
            "owed": owed,
        },
        "money": money, "pay_due": pay_due,
        "attention": sch.attention_items(db), "google": _google_status(db),
    })


def _assign_lanes(entries: list[dict]) -> None:
    """Γεγονότα που επικαλύπτονται μπαίνουν δίπλα δίπλα στην ίδια στήλη."""
    cluster: list[dict] = []
    cluster_end = None
    lanes_end: list = []

    def close() -> None:
        for e in cluster:
            e["lanes"] = len(lanes_end)

    for e in sorted(entries, key=lambda x: x["start"]):
        end = e["end"] or e["start"]
        if cluster_end is not None and e["start"] >= cluster_end:
            close()
            cluster, lanes_end = [], []
        lane = next((i for i, le in enumerate(lanes_end) if le <= e["start"]), None)
        if lane is None:
            lanes_end.append(end)
            lane = len(lanes_end) - 1
        else:
            lanes_end[lane] = end
        e["lane"] = lane
        cluster.append(e)
        cluster_end = max(cluster_end, end) if cluster_end else end
    close()


GRID_START, GRID_END = 7, 23  # ώρες που δείχνει το εβδομαδιαίο πλέγμα


def _grid_pos(start: datetime, end: datetime | None) -> dict:
    span = (GRID_END - GRID_START) * 60
    a = (start.hour - GRID_START) * 60 + start.minute
    b = ((end.hour - GRID_START) * 60 + end.minute) if end else a + 30
    if end and end.date() != start.date():
        b = span
    a, b = max(0, min(a, span)), max(0, min(b, span))
    return {"top": round(a / span * 100, 2), "height": round(max(b - a, 20) / span * 100, 2)}


@router.get("/week", response_class=HTMLResponse)
def week(request: Request, start: str | None = None, db: Session = Depends(get_db),
         _u: User = Depends(current_user)):
    try:
        base = date.fromisoformat(start) if start else today_local()
    except ValueError:
        base = today_local()
    monday = base - timedelta(days=base.weekday())
    sunday = monday + timedelta(days=6)
    entries = _entries(db, monday, sunday)
    days = [{"date": monday + timedelta(days=i), "title": day_title(monday + timedelta(days=i)),
             "short": f"{DAY_NAMES[i][:3]} {(monday + timedelta(days=i)).day}",
             "entries": entries.get(monday + timedelta(days=i), [])} for i in range(7)]
    for d in days:
        for e in d["entries"]:
            e["pos"] = _grid_pos(e["start"], e["end"])
        _assign_lanes(d["entries"])
    return render(request, "schedule/week.html", {
        "days": days, "monday": monday, "sunday": sunday, "today": today_local(),
        "prev": (monday - timedelta(days=7)).isoformat(),
        "next": (monday + timedelta(days=7)).isoformat(),
        "summary": sch.summarize_lessons(sch.lessons_between(db, monday, sunday)),
        "google": _google_status(db), "hours": list(range(GRID_START, GRID_END)),
    })


def _lesson_or_404(db: Session, lesson_id: int) -> Lesson:
    lesson = db.get(Lesson, lesson_id)
    if lesson is None:
        raise HTTPException(404, "Το μάθημα δεν βρέθηκε")
    return lesson


@router.get("/lessons/new", response_class=HTMLResponse)
def lesson_new(request: Request, db: Session = Depends(get_db),
               _u: User = Depends(current_user)):
    return render(request, "schedule/lesson_new.html", {
        "targets": _targets(db), "today": today_local().isoformat(), "error": None, "form": {}})


@router.post("/lessons/new", response_class=HTMLResponse)
async def lesson_create(request: Request, db: Session = Depends(get_db),
                        _u: User = Depends(current_user)):
    form = dict(await request.form())
    try:
        sid, gid = _parse_target(form.get("target", ""))
        lesson = sch.add_manual_lesson(
            db, student_id=sid, class_group_id=gid,
            day=date.fromisoformat(form.get("day", "")),
            start=datetime.strptime(form.get("time", ""), "%H:%M").time(),
            minutes=round(float(form.get("hours", "0").replace(",", ".")) * 60),
            notes=form.get("notes"))
        db.commit()
    except (ValidationError, ValueError) as exc:
        db.rollback()
        msg = str(exc) if isinstance(exc, ValidationError) else "Έλεγξε ημερομηνία, ώρα, διάρκεια"
        return render(request, "schedule/lesson_new.html", {
            "targets": _targets(db), "today": today_local().isoformat(), "error": msg,
            "form": form}, status_code=422)
    flash(request, "Το μάθημα καταχωρίστηκε.")
    return RedirectResponse(f"/lessons/{lesson.id}", status_code=303)


@router.get("/lessons/{lesson_id}", response_class=HTMLResponse)
def lesson_page(request: Request, lesson_id: int, db: Session = Depends(get_db),
                _u: User = Depends(current_user)):
    lesson = _lesson_or_404(db, lesson_id)
    made_up_by = db.scalar(select(Lesson).where(Lesson.makeup_for_id == lesson.id))
    return render(request, "schedule/lesson.html", {
        "lesson": lesson, "start": sch.local(lesson.start_at), "end": sch.local(lesson.end_at),
        "day_title": day_title(sch.local(lesson.start_at).date()),
        "value": sch.lesson_value_cents(lesson), "teaching": sch.teaching_minutes(lesson),
        "cancelled_by": CANCELLED_BY_LABELS, "made_up_by": made_up_by,
        "candidates": sch.makeup_candidates(db, lesson) if lesson.status != "cancelled" else [],
        "local": sch.local, "prev_note": sch.previous_note(db, lesson),
        **_lesson_materials(db, lesson),
    })


def _lesson_materials(db: Session, lesson: Lesson) -> dict:
    from app.modules.materials import service as mat
    from app.modules.materials.models import MATERIAL_KINDS
    from app.modules.notify import service as ntf
    from app.modules.teaching import service as tch

    syllabus = tch.syllabus(db, lesson.class_group_id) if lesson.class_group_id else []
    phone, email = ntf.contact(lesson)
    return {"sends": ntf.sends_for(db, lesson.id), "channels": ntf.CHANNELS,
            "has_phone": bool(phone), "has_email": bool(email),
            "hw_message": ntf.homework_message(db, lesson) if lesson.note and lesson.note.homework
            else None,
            "lesson_links": mat.links_for_lesson(db, lesson.id),
            "material_kinds": MATERIAL_KINDS,
            "recent_materials": mat.search_materials(db)[:40],
            "syllabus_here": [i for i in syllabus if i.done_lesson_id == lesson.id],
            "syllabus_next": [i for i in syllabus if not i.done][:4]}


@router.post("/lessons/{lesson_id}/action")
async def lesson_action(request: Request, lesson_id: int, db: Session = Depends(get_db),
                        _u: User = Depends(current_user)):
    lesson = _lesson_or_404(db, lesson_id)
    form = await request.form()
    action = form.get("action")
    back = form.get("back") or f"/lessons/{lesson.id}"
    if not back.startswith("/"):
        back = "/"
    try:
        if action == "cancel":
            makeup = form.get("makeup")
            sch.cancel_lesson(db, lesson.id, form.get("by", ""), form.get("reason"),
                              None if makeup is None else makeup == "1")
            msg = "Το μάθημα σημειώθηκε ως ακυρωμένο και δεν χρεώνεται."
        elif action == "done":
            sch.mark_done(db, lesson.id)
            msg = "Το μάθημα σημειώθηκε ότι έγινε."
        elif action == "review_ok":
            sch.resolve_review(db, lesson.id)
            msg = "Εντάξει, σημειώθηκε."
        elif action == "makeup":
            target = form.get("makeup_for")
            sch.link_makeup(db, lesson.id, int(target) if target else None)
            msg = "Η αναπλήρωση συνδέθηκε." if target else "Η σύνδεση αναπλήρωσης αφαιρέθηκε."
        elif action == "note":
            sch.save_note(db, lesson.id, form.get("topic"), form.get("homework"))
            msg = "Η σημείωση αποθηκεύτηκε."
        elif action == "delete":
            sch.delete_lesson(db, lesson.id)
            db.commit()
            flash(request, "Το γεγονός δεν μετράει πλέον ως μάθημα.")
            return RedirectResponse("/week", status_code=303)
        else:
            raise ValidationError("Άγνωστη ενέργεια")
        db.commit()
        flash(request, msg)
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(back, status_code=303)


# ---------- Νέο μάθημα / αναπλήρωση στο ημερολόγιο ----------

def _calendar_source(request: Request, db: Session):  # noqa: ANN202
    override = getattr(request.app.state, "calendar_source_factory", None)
    if override is not None:
        return override()
    if not google.has_scope(google.CALENDAR_WRITE):
        raise ValidationError("Η σύνδεση με τη Google δεν έχει άδεια εγγραφής στο ημερολόγιο. "
                              "Τρέξε ξανά: uv run teachos google-connect")
    return google.make_source(sch.get_setting(db, sch.CALENDAR_ID_KEY, "primary"))


def _schedule_ctx(db: Session, form: dict, makeup: Lesson | None) -> dict:
    return {"targets": _targets(db), "form": form, "makeup": makeup, "error": None,
            "conflicts": [], "today": today_local().isoformat(), "local": sch.local,
            "can_write": google.has_scope(google.CALENDAR_WRITE)}


@router.get("/schedule/new", response_class=HTMLResponse)
def schedule_form(request: Request, makeup_for: int | None = None, target: str = "",
                  db: Session = Depends(get_db), _u: User = Depends(current_user)):
    makeup = _lesson_or_404(db, makeup_for) if makeup_for else None
    form = {"target": target, "hours": "1", "day": (today_local() + timedelta(days=1)).isoformat()}
    if makeup is not None:
        form["target"] = (f"s:{makeup.student_id}" if makeup.student_id
                          else f"g:{makeup.class_group_id}")
        form["hours"] = f"{makeup.minutes / 60:g}".replace(".", ",")
        form["time"] = sch.local(makeup.start_at).strftime("%H:%M")
    ctx = _schedule_ctx(db, form, makeup)
    if override := getattr(request.app.state, "calendar_source_factory", None):
        ctx["can_write"] = override is not None
    return render(request, "schedule/schedule.html", ctx)


@router.post("/schedule/new", response_class=HTMLResponse)
async def schedule_create(request: Request, db: Session = Depends(get_db),
                          _u: User = Depends(current_user)):
    form = dict(await request.form())
    makeup = _lesson_or_404(db, int(form["makeup_for"])) if form.get("makeup_for") else None
    try:
        sid, gid = _parse_target(form.get("target", ""))
        lesson = sch.schedule_in_calendar(
            db, _calendar_source(request, db), student_id=sid, class_group_id=gid,
            day=date.fromisoformat(form.get("day", "")),
            start=datetime.strptime(form.get("time", ""), "%H:%M").time(),
            minutes=round(float(form.get("hours", "0").replace(",", ".")) * 60),
            makeup_for_id=makeup.id if makeup else None,
            allow_conflicts=form.get("allow_conflicts") == "on")
        db.commit()
    except sch.ConflictError as exc:
        db.rollback()
        ctx = _schedule_ctx(db, form, makeup)
        ctx.update(conflicts=exc.conflicts, can_write=True)
        return render(request, "schedule/schedule.html", ctx, status_code=409)
    except (ValidationError, ValueError) as exc:
        db.rollback()
        ctx = _schedule_ctx(db, form, makeup)
        ctx.update(error=str(exc) if isinstance(exc, ValidationError)
                   else "Έλεγξε ημερομηνία, ώρα και διάρκεια", can_write=True)
        return render(request, "schedule/schedule.html", ctx, status_code=422)
    except Exception as exc:  # noqa: BLE001  (σφάλμα της Google)
        db.rollback()
        ctx = _schedule_ctx(db, form, makeup)
        ctx.update(error=google.friendly_error(exc), can_write=True)
        return render(request, "schedule/schedule.html", ctx, status_code=502)
    flash(request, "Το μάθημα μπήκε στο Google Calendar." if not makeup
          else "Η αναπλήρωση μπήκε στο Google Calendar και συνδέθηκε με το ακυρωμένο μάθημα.")
    return RedirectResponse(f"/lessons/{lesson.id}", status_code=303)


# ---------- Άγνωστοι τίτλοι ----------

def _targets(db: Session) -> dict:
    students = directory.find_students(db)
    groups = list(db.scalars(select(ClassGroup).where(ClassGroup.archived_at.is_(None))))
    groups.sort(key=lambda g: (g.organization.name, g.name))
    return {"students": students, "groups": groups}


def _parse_target(value: str) -> tuple[int | None, int | None]:
    kind, _, ident = value.partition(":")
    if kind == "s" and ident.isdigit():
        return int(ident), None
    if kind == "g" and ident.isdigit():
        return None, int(ident)
    raise ValidationError("Διάλεξε μαθητή ή τμήμα")


@router.get("/calendar/titles", response_class=HTMLResponse)
def titles(request: Request, db: Session = Depends(get_db), _u: User = Depends(current_user)):
    return render(request, "schedule/titles.html", {
        "titles": sch.unmatched_titles(db), "targets": _targets(db), "local": sch.local})


@router.post("/calendar/titles")
async def titles_assign(request: Request, db: Session = Depends(get_db),
                        _u: User = Depends(current_user)):
    form = await request.form()
    title, target = form.get("title", ""), form.get("target", "")
    try:
        if target == "ignore":
            sch.assign_title(db, title, ignore=True)
            msg = f"Ο τίτλος «{title}» θα αγνοείται."
        else:
            sid, gid = _parse_target(target)
            sch.assign_title(db, title, student_id=sid, class_group_id=gid)
            msg = f"Ο τίτλος «{title}» αντιστοιχίστηκε. Τα μαθήματα δημιουργήθηκαν."
        db.commit()
        flash(request, msg)
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse("/calendar/titles", status_code=303)


# ---------- Google ----------

@router.get("/google", response_class=HTMLResponse)
def google_page(request: Request, db: Session = Depends(get_db),
                _u: User = Depends(current_user)):
    from app.integrations import drive_backup

    return render(request, "schedule/google.html", {
        "google": _google_status(db),
        "drive": drive_backup.health(request.app.state.session_factory)})


@router.post("/sync")
async def sync_now(request: Request, _u: User = Depends(current_user)):
    form = await request.form()
    back = form.get("back") or "/"
    if not back.startswith("/"):
        back = "/"
    if not google.is_connected():
        flash(request, "Δεν έχει γίνει ακόμη σύνδεση με τη Google.")
        return RedirectResponse("/google", status_code=303)
    report = google.run_sync(request.app.state.session_factory)
    if report is None:
        with request.app.state.session_factory() as s:
            flash(request, sch.get_setting(s, sch.LAST_ERROR_KEY) or
                  "Ο συγχρονισμός τρέχει ήδη. Δοκίμασε σε λίγο.")
    else:
        flash(request, f"Συγχρονισμός: {report.text()}.")
    return RedirectResponse(back, status_code=303)
