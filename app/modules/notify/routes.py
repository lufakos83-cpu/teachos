"""Σελίδα ειδοποιήσεων, εγγραφή συσκευής, αποστολή εργασίας."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.models import User
from app.modules.notify import service as ntf
from app.modules.notify.models import NotificationLog, PushSubscription
from app.modules.schedule.models import Lesson
from app.web import current_user, flash, get_db, render

router = APIRouter()


@router.get("/notifications", response_class=HTMLResponse)
def page(request: Request, db: Session = Depends(get_db), _u: User = Depends(current_user)):
    settings = request.app.state.settings
    return render(request, "notify/page.html", {
        "prefs": ntf.prefs(db), "kinds": ntf.KINDS, "public_key": ntf.public_key(settings),
        "devices": list(db.scalars(select(PushSubscription).order_by(PushSubscription.id))),
        "pending": ntf.pending(db),
        "recent": list(db.scalars(select(NotificationLog).where(NotificationLog.kind != "test")
                                  .order_by(NotificationLog.id.desc()).limit(15)))})


@router.post("/push/subscribe")
async def push_subscribe(request: Request, db: Session = Depends(get_db),
                         _u: User = Depends(current_user)):
    body = await request.json()
    try:
        ntf.subscribe(db, body.get("subscription") or {}, body.get("label"))
        db.commit()
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True}


@router.post("/push/unsubscribe")
async def push_unsubscribe(request: Request, db: Session = Depends(get_db),
                           _u: User = Depends(current_user)):
    form = await request.form()
    row = db.get(PushSubscription, int(form.get("id") or 0))
    if row is not None:
        db.delete(row)
        db.commit()
        flash(request, "Η συσκευή αφαιρέθηκε.")
    return RedirectResponse("/notifications", status_code=303)


@router.post("/notifications/test")
def push_test(request: Request, db: Session = Depends(get_db), _u: User = Depends(current_user)):
    sender = getattr(request.app.state, "push_sender", None) or \
        ntf.webpush_sender(request.app.state.settings)
    n = ntf.deliver(db, ntf.test_notice(), sender)
    db.commit()
    flash(request, f"Στάλθηκε δοκιμαστική ειδοποίηση σε {n} συσκευές." if n
          else "Καμία συσκευή δεν την πήρε. Ενεργοποίησε πρώτα τις ειδοποιήσεις στο κινητό.")
    return RedirectResponse("/notifications", status_code=303)


@router.post("/notifications/prefs")
async def save_prefs(request: Request, db: Session = Depends(get_db),
                     _u: User = Depends(current_user)):
    form = await request.form()
    try:
        ntf.save_prefs(db, kinds=form.getlist("kinds"), morning=form.get("morning", "08:30"),
                       quiet_from=form.get("quiet_from", "22:00"),
                       quiet_to=form.get("quiet_to", "08:00"),
                       note_after_hours=form.get("note_after_hours", "2"),
                       homework_after_hours=form.get("homework_after_hours", "4"))
        db.commit()
        flash(request, "Οι ρυθμίσεις αποθηκεύτηκαν.")
    except ValueError:
        db.rollback()
        flash(request, "Έλεγξε τις ώρες (μορφή ΩΩ:ΛΛ).")
    return RedirectResponse("/notifications", status_code=303)


@router.get("/lessons/{lesson_id}/send/{channel}")
def send_homework(request: Request, lesson_id: int, channel: str, db: Session = Depends(get_db),
                  _u: User = Depends(current_user)):
    lesson = db.get(Lesson, lesson_id)
    if lesson is None or channel not in ntf.CHANNELS:
        raise HTTPException(404)
    link = ntf.send_link(db, lesson, channel)
    ntf.mark_sent(db, lesson_id, channel)
    db.commit()
    if link is None:
        flash(request, "Σημειώθηκε ότι στάλθηκε.")
        return RedirectResponse(f"/lessons/{lesson_id}#send", status_code=303)
    return RedirectResponse(link, status_code=303)
