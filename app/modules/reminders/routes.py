"""Σελίδα υπενθυμίσεων και ενέργειες (και από τα κουμπιά της ειδοποίησης)."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.models import User
from app.modules.reminders import service as rem
from app.modules.reminders.models import REPEATS
from app.modules.schedule import service as sch
from app.web import current_user, flash, get_db, render

router = APIRouter()


def _done(request: Request, msg: str, back: str = "/reminders"):  # noqa: ANN202
    if request.headers.get("X-TeachOS-Action"):  # από το κουμπί της ειδοποίησης
        return JSONResponse({"ok": True})
    flash(request, msg)
    return RedirectResponse(back if back.startswith("/") else "/reminders", status_code=303)


@router.get("/reminders", response_class=HTMLResponse)
def page(request: Request, edit: int | None = None, db: Session = Depends(get_db),
         _u: User = Depends(current_user)):
    now = sch.utc_now()
    today = sch.local(now)
    editing = None
    if edit:
        try:
            editing = rem.get(db, edit)
        except rem.ReminderError:
            editing = None
    default = today + timedelta(hours=1)
    return render(request, "reminders/page.html", {
        "b": rem.board(db, now), "label": rem.when_label, "repeats": REPEATS, "areas": rem.AREAS,
        "editing": editing, "local": sch.local,
        "default_day": default.date().isoformat(), "default_time": default.strftime("%H:00")})


@router.post("/reminders")
async def save(request: Request, db: Session = Depends(get_db), _u: User = Depends(current_user)):
    form = await request.form()
    try:
        due = rem.parse_when(form.get("day", ""), form.get("time"))
        if form.get("id"):
            rem.update(db, int(form["id"]), text=form.get("text", ""), due_at=due,
                       repeat=form.get("repeat", "none"), area=form.get("area"),
                       notes=form.get("notes"))
            msg = "Η υπενθύμιση άλλαξε."
        else:
            rem.add(db, text=form.get("text", ""), due_at=due, repeat=form.get("repeat", "none"),
                    area=form.get("area"), notes=form.get("notes"))
            msg = "Η υπενθύμιση μπήκε."
        db.commit()
        flash(request, msg)
    except rem.ReminderError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(form.get("back") or "/reminders", status_code=303)


@router.post("/reminders/{rid}/done")
async def done(request: Request, rid: int, db: Session = Depends(get_db),
               _u: User = Depends(current_user)):
    form = await request.form()
    try:
        r = rem.complete(db, rid)
        db.commit()
        msg = "Έγινε." if r.done_at else f"Έγινε. Επόμενη: {rem.when_label(r)}."
    except rem.ReminderError as exc:
        msg = str(exc)
    return _done(request, msg, form.get("back") or "/reminders")


@router.post("/reminders/{rid}/snooze")
async def snooze(request: Request, rid: int, db: Session = Depends(get_db),
                 _u: User = Depends(current_user)):
    form = await request.form()
    try:
        how = form.get("how", "60")
        r = rem.snooze(db, rid, tomorrow=how == "tomorrow",
                       minutes=int(how) if how.isdigit() else 60)
        db.commit()
        msg = f"Αναβλήθηκε για {rem.when_label(r)}."
    except rem.ReminderError as exc:
        msg = str(exc)
    return _done(request, msg, form.get("back") or "/reminders")


@router.post("/reminders/{rid}/delete")
def delete(request: Request, rid: int, db: Session = Depends(get_db),
           _u: User = Depends(current_user)):
    rem.archive(db, rid)
    db.commit()
    return _done(request, "Η υπενθύμιση σβήστηκε.")
