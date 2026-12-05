"""Σελίδες email: προς αποστολή, νέο email, σταλμένα, ρυθμίσεις και επαφές."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.models import User
from app.modules.mail import service as ml
from app.modules.mail.models import OutgoingEmail
from app.modules.schedule import service as sch
from app.modules.schedule.models import Lesson
from app.web import current_user, flash, get_db, render

router = APIRouter()


def _sender(request: Request):  # noqa: ANN202
    return getattr(request.app.state, "mail_sender", None)


def _send(request: Request, db: Session, mail_id: int) -> None:
    ml.send(db, mail_id, _sender(request), request.app.state.settings)


async def _attach(request: Request, db: Session, mail_id: int, files, material_ids) -> int:  # noqa: ANN001
    n = 0
    for f in files or []:
        if getattr(f, "filename", None):
            ml.attach_upload(db, request.app.state.settings, mail_id, f.filename, await f.read(),
                             f.content_type)
            n += 1
    for mid in material_ids or []:
        if str(mid).isdigit():
            ml.attach_material(db, mail_id, int(mid))
            n += 1
    return n


@router.get("/mail", response_class=HTMLResponse)
def outbox(request: Request, db: Session = Depends(get_db), _u: User = Depends(current_user)):
    drafts = ml.drafts(db)
    return render(request, "mail/outbox.html", {
        "drafts": drafts, "cfg": ml.settings(db), "status": ml.STATUS, "rules": ml.RULES,
        "atts": {d.id: ml.attachments(db, d.id) for d in drafts},
        "materials": ml.material_choices(db)})


@router.get("/mail/sent", response_class=HTMLResponse)
def sent_page(request: Request, db: Session = Depends(get_db), _u: User = Depends(current_user)):
    return render(request, "mail/sent.html", {"rows": ml.recent(db, 60), "status": ml.STATUS})


@router.post("/mail/{mail_id}/save")
async def save_draft(request: Request, mail_id: int, db: Session = Depends(get_db),
                     _u: User = Depends(current_user)):
    form = await request.form()
    try:
        ml.update_draft(db, mail_id, to_addr=form.get("to_addr", ""),
                        subject=form.get("subject", ""), body=form.get("body", ""))
        if form.get("action") == "send":
            db.commit()
            _send(request, db, mail_id)
            flash(request, "Το email στάλθηκε.")
        else:
            flash(request, "Οι αλλαγές αποθηκεύτηκαν.")
        db.commit()
    except ml.MailError as exc:
        db.commit()  # κρατά την κατάσταση «απέτυχε» και το μήνυμα λάθους
        flash(request, str(exc))
    return RedirectResponse(f"/mail#m{mail_id}", status_code=303)


@router.post("/mail/{mail_id}/attach")
async def attach(request: Request, mail_id: int, files: list[UploadFile] = File(default=[]),
                 material_id: list[str] = Form(default=[]), db: Session = Depends(get_db),
                 _u: User = Depends(current_user)):
    try:
        n = await _attach(request, db, mail_id, files, material_id)
        db.commit()
        flash(request, f"Προστέθηκαν {n} συνημμένα." if n != 1 else "Προστέθηκε το συνημμένο.")
    except ml.MailError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(f"/mail#m{mail_id}", status_code=303)


@router.post("/mail/attachment/{att_id}/remove")
def attach_remove(request: Request, att_id: int, db: Session = Depends(get_db),
                  _u: User = Depends(current_user)):
    try:
        mail_id = ml.remove_attachment(db, request.app.state.settings, att_id)
        db.commit()
    except ml.MailError as exc:
        db.rollback()
        flash(request, str(exc))
        mail_id = None
    return RedirectResponse(f"/mail#m{mail_id}" if mail_id else "/mail", status_code=303)


@router.post("/mail/{mail_id}/drop")
def drop_draft(request: Request, mail_id: int, db: Session = Depends(get_db),
               _u: User = Depends(current_user)):
    ml.drop(db, mail_id)
    db.commit()
    flash(request, "Το email δεν θα σταλεί.")
    return RedirectResponse("/mail", status_code=303)


@router.get("/mail/new", response_class=HTMLResponse)
def new_page(request: Request, to: str | None = None, db: Session = Depends(get_db),
             _u: User = Depends(current_user)):
    return render(request, "mail/new.html", {"recipients": ml.recipients(db), "to": to,
                                             "cfg": ml.settings(db),
                                             "materials": ml.material_choices(db)})


@router.post("/mail/new")
async def new_send(request: Request, files: list[UploadFile] = File(default=[]),
                   material_id: list[str] = Form(default=[]), db: Session = Depends(get_db),
                   _u: User = Depends(current_user)):
    form = await request.form()
    committed = False
    try:
        ref = form.get("to", "")
        if ref == "other":
            to_addr, to_name, sid, cid = form.get("other", ""), None, None, None
        else:
            r = ml.recipient(db, ref)
            to_addr, to_name, sid, cid = r.email, r.name, r.student_id, r.contact_id
        row = ml.create_draft(db, to_addr=to_addr, to_name=to_name, subject=form.get("subject", ""),
                              body=form.get("body", ""), student_id=sid, contact_id=cid)
        await _attach(request, db, row.id, files, material_id)
        db.commit()
        committed = True
        if form.get("action") == "send":
            _send(request, db, row.id)
            flash(request, "Το email στάλθηκε.")
            db.commit()
            return RedirectResponse("/mail/sent", status_code=303)
        flash(request, "Αποθηκεύτηκε στα «Προς αποστολή».")
        return RedirectResponse("/mail", status_code=303)
    except ml.MailError as exc:
        if not committed:
            db.rollback()
            flash(request, str(exc))
            return RedirectResponse("/mail/new", status_code=303)
        db.commit()  # κρατά την κατάσταση «απέτυχε»
        flash(request, str(exc) + " Το email έμεινε στα «Προς αποστολή».")
        return RedirectResponse("/mail", status_code=303)


@router.post("/lessons/{lesson_id}/email")
def lesson_email(request: Request, lesson_id: int, db: Session = Depends(get_db),
                 _u: User = Depends(current_user)):
    lesson = db.get(Lesson, lesson_id)
    if lesson is None:
        raise HTTPException(404)
    try:
        row = ml.draft_for_lesson(db, lesson, request.app.state.settings.data_dir)
        db.commit()
        flash(request, "Η σύνοψη ετοιμάστηκε. Δες τη και πάτα Αποστολή.")
        return RedirectResponse(f"/mail#m{row.id}", status_code=303)
    except ml.MailError as exc:
        db.rollback()
        flash(request, str(exc))
        return RedirectResponse(f"/lessons/{lesson_id}#send", status_code=303)


@router.get("/mail/settings", response_class=HTMLResponse)
def settings_page(request: Request, edit: int | None = None, db: Session = Depends(get_db),
                  _u: User = Depends(current_user)):
    from app.modules.mail.models import MailContact

    return render(request, "mail/settings.html", {
        "cfg": ml.settings(db), "has_password": ml.has_password(), "rules": ml.RULES,
        "modes": ml.MODES, "contacts": ml.contacts(db),
        "editing": db.get(MailContact, edit) if edit else None,
        "claude_send": (sch.get_setting(db, "mail.claude_send") or "0") == "1"})


@router.post("/mail/settings")
async def settings_save(request: Request, db: Session = Depends(get_db),
                        _u: User = Depends(current_user)):
    form = await request.form()
    try:
        ml.save_settings(db, address=form.get("address", ""), from_name=form.get("from_name", ""),
                         signature=form.get("signature", ""),
                         modes={r: form.get(f"mode_{r}", "review") for r in ml.RULES},
                         push=bool(form.get("push")), claude_send=bool(form.get("claude_send")))
        password = (form.get("password") or "").strip()
        if password:
            ml.save_password(password)
        db.commit()
        flash(request, "Οι ρυθμίσεις αποθηκεύτηκαν." + (" Ο κωδικός φυλάχτηκε με ασφάλεια."
                                                       if password else ""))
    except ml.MailError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse("/mail/settings", status_code=303)


@router.post("/mail/settings/forget")
def settings_forget(request: Request, _u: User = Depends(current_user)):
    ml.forget_password()
    flash(request, "Ο κωδικός σβήστηκε. Η αποστολή email σταμάτησε.")
    return RedirectResponse("/mail/settings", status_code=303)


@router.post("/mail/test")
def mail_test(request: Request, db: Session = Depends(get_db), _u: User = Depends(current_user)):
    try:
        ml.send_test(db, _sender(request))
        flash(request, "Στάλθηκε δοκιμαστικό email στο " + (ml.settings(db).address or "") + ".")
    except ml.MailError as exc:
        flash(request, str(exc))
    db.commit()
    return RedirectResponse("/mail/settings", status_code=303)


@router.post("/mail/contacts")
async def contact_save(request: Request, db: Session = Depends(get_db),
                       _u: User = Depends(current_user)):
    form = await request.form()
    try:
        ml.save_contact(db, int(form.get("id") or 0) or None, name=form.get("name", ""),
                        email=form.get("email", ""), relation=form.get("relation"))
        db.commit()
        flash(request, "Η επαφή αποθηκεύτηκε.")
    except ml.MailError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse("/mail/settings#contacts", status_code=303)


@router.post("/mail/contacts/{contact_id}/archive")
def contact_archive(request: Request, contact_id: int, db: Session = Depends(get_db),
                    _u: User = Depends(current_user)):
    ml.archive_contact(db, contact_id)
    db.commit()
    flash(request, "Η επαφή αφαιρέθηκε.")
    return RedirectResponse("/mail/settings#contacts", status_code=303)


__all__ = ["OutgoingEmail", "router"]
