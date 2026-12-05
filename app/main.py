"""Η web εφαρμογή (FastAPI + Jinja2)."""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from app import __version__, services
from app.config import TIMEZONE, Settings, load_settings
from app.core.backup import BackupError
from app.core.models import User
from app.core.security import LoginThrottle
from app.db import make_engine, make_session_factory
from app.modules.directory.routes import router as directory_router
from app.modules.finance.routes import router as finance_router
from app.modules.household.routes import router as household_router
from app.modules.imports.routes import router as imports_router
from app.modules.mail.routes import router as mail_router
from app.modules.materials.routes import router as materials_router
from app.modules.notify.routes import router as notify_router
from app.modules.reminders.routes import router as reminders_router
from app.modules.schedule.routes import router as schedule_router
from app.modules.teaching.routes import router as teaching_router
from app.pwa import router as pwa_router
from app.web import BASE, NotAuthenticated, current_user, flash, get_db, render

TOTP_KEY = "auth.totp_secret"
TRUST_COOKIE = "teachos_trusted"
TRUST_DAYS = 30

log = logging.getLogger("teachos")


def create_app(settings: Settings | None = None, start_scheduler: bool = True) -> FastAPI:
    settings = settings or load_settings()
    settings.ensure_dirs()
    engine = make_engine(settings.db_path)
    factory = make_session_factory(engine)
    throttle = LoginThrottle()
    scheduler = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal scheduler
        if start_scheduler:
            scheduler = _start_scheduler(settings, factory)
        yield
        if scheduler:
            scheduler.shutdown(wait=False)
        engine.dispose()

    app = FastAPI(title="TeachOS", version=__version__, lifespan=lifespan, docs_url=None,
                  redoc_url=None)
    app.add_middleware(SessionMiddleware, secret_key=settings.secret_key(), same_site="lax",
                       max_age=60 * 60 * 24 * 14, session_cookie="teachos_session",
                       https_only=settings.server_mode)
    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    app.state.settings = settings
    app.state.session_factory = factory
    app.include_router(directory_router)
    app.include_router(imports_router)
    app.include_router(schedule_router)
    app.include_router(finance_router)
    app.include_router(materials_router)
    app.include_router(teaching_router)
    app.include_router(notify_router)
    app.include_router(household_router)
    app.include_router(mail_router)
    app.include_router(reminders_router)
    app.include_router(pwa_router)

    @app.exception_handler(NotAuthenticated)
    async def _to_login(_request: Request, _exc: NotAuthenticated):
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        return render(request, "error.html", {"message": exc.detail}, status_code=exc.status_code)

    @app.get("/health")
    def health():
        return {"status": "ok", "version": __version__}

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, db: Session = Depends(get_db)):
        if not services.admin_exists(db):
            return render(request, "setup_needed.html", status_code=503)
        return render(request, "login.html", {"error": None})

    @app.post("/login", response_class=HTMLResponse)
    def login(request: Request, username: str = Form(...), password: str = Form(...),
              db: Session = Depends(get_db)):
        if throttle.is_locked():
            msg = f"Πολλές αποτυχημένες προσπάθειες. Δοκίμασε σε {throttle.seconds_left()} δευτ."
            return render(request, "login.html", {"error": msg}, status_code=429)
        user = services.authenticate(db, username, password)
        if user is None:
            throttle.fail()
            return render(request, "login.html", {"error": "Λάθος όνομα χρήστη ή κωδικός"},
                          status_code=401)
        request.session.clear()
        secret = _totp_secret(db)
        if secret and not _trusted(request, user.id, secret):
            request.session["pending_uid"] = user.id
            request.session["pending_at"] = int(time.time())
            return RedirectResponse("/login/code", status_code=303)
        throttle.success()
        request.session["uid"] = user.id
        return RedirectResponse("/", status_code=303)

    def _totp_secret(db: Session) -> str | None:
        from app.modules.schedule import service as sch

        return sch.get_setting(db, TOTP_KEY)

    def _trust_serializer():  # noqa: ANN202
        from itsdangerous import URLSafeTimedSerializer

        return URLSafeTimedSerializer(settings.secret_key(), salt="teachos-trusted-device")

    def _trusted(request: Request, uid: int, secret: str) -> bool:
        raw = request.cookies.get(TRUST_COOKIE)
        if not raw:
            return False
        try:
            data = _trust_serializer().loads(raw, max_age=TRUST_DAYS * 86400)
        except Exception:  # noqa: BLE001
            return False
        return data == {"u": uid, "s": secret[:6]}

    @app.get("/login/code", response_class=HTMLResponse)
    def login_code_form(request: Request):
        if not request.session.get("pending_uid"):
            return RedirectResponse("/login", status_code=303)
        return render(request, "login_code.html", {"error": None})

    @app.post("/login/code", response_class=HTMLResponse)
    def login_code(request: Request, code: str = Form(""), remember: str = Form(""),
                   db: Session = Depends(get_db)):
        from app.core import totp

        uid = request.session.get("pending_uid")
        if not uid or time.time() - request.session.get("pending_at", 0) > 300:
            request.session.clear()
            return RedirectResponse("/login", status_code=303)
        if throttle.is_locked():
            msg = f"Πολλές αποτυχημένες προσπάθειες. Δοκίμασε σε {throttle.seconds_left()} δευτ."
            return render(request, "login_code.html", {"error": msg}, status_code=429)
        secret = _totp_secret(db)
        if not secret or not totp.verify(secret, code):
            throttle.fail()
            return render(request, "login_code.html",
                          {"error": "Λάθος ή ληγμένος κωδικός. Δοκίμασε τον τρέχοντα."},
                          status_code=401)
        throttle.success()
        request.session.clear()
        request.session["uid"] = uid
        resp = RedirectResponse("/", status_code=303)
        if remember:
            resp.set_cookie(TRUST_COOKIE, _trust_serializer().dumps({"u": uid, "s": secret[:6]}),
                            max_age=TRUST_DAYS * 86400, httponly=True, samesite="lax",
                            secure=settings.server_mode)
        return resp

    @app.get("/security", response_class=HTMLResponse)
    def security_page(request: Request, db: Session = Depends(get_db),
                      user: User = Depends(current_user)):
        import segno

        from app.core import totp

        secret = _totp_secret(db)
        pending = None if secret else (request.session.get("totp_new") or totp.new_secret())
        if pending:
            request.session["totp_new"] = pending
        qr = None
        if pending:
            qr = segno.make(totp.uri(pending, user.username)).svg_inline(scale=5, border=2)
        return render(request, "security.html", {"enabled": bool(secret), "pending": pending,
                                                 "qr": qr, "server": settings.server_mode})

    @app.post("/security/enable")
    def security_enable(request: Request, code: str = Form(""), db: Session = Depends(get_db),
                        _user: User = Depends(current_user)):
        from app.core import totp
        from app.modules.schedule import service as sch

        pending = request.session.get("totp_new")
        if not pending or not totp.verify(pending, code):
            flash(request, "Ο κωδικός δεν ταιριάζει. Δοκίμασε τον τρέχοντα από την εφαρμογή.")
            return RedirectResponse("/security", status_code=303)
        sch.set_setting(db, TOTP_KEY, pending)
        db.commit()
        request.session.pop("totp_new", None)
        flash(request, "Ο κωδικός από το κινητό ενεργοποιήθηκε.")
        return RedirectResponse("/security", status_code=303)

    @app.post("/security/disable")
    def security_disable(request: Request, code: str = Form(""), db: Session = Depends(get_db),
                         _user: User = Depends(current_user)):
        from app.core import totp
        from app.modules.schedule import service as sch

        secret = _totp_secret(db)
        if secret and not totp.verify(secret, code):
            flash(request, "Για απενεργοποίηση χρειάζεται ο τρέχων κωδικός από την εφαρμογή.")
            return RedirectResponse("/security", status_code=303)
        sch.set_setting(db, TOTP_KEY, "")
        db.commit()
        flash(request, "Ο κωδικός από το κινητό απενεργοποιήθηκε.")
        resp = RedirectResponse("/security", status_code=303)
        resp.delete_cookie(TRUST_COOKIE)
        return resp

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.post("/backup")
    def backup_now(request: Request, _user: User = Depends(current_user)):
        try:
            info = services.run_backup(settings, factory, kind="manual")
        except BackupError as exc:
            flash(request, f"Το backup απέτυχε: {exc}")
        else:
            flash(request, f"Backup ολοκληρώθηκε: {info.path.name}" if info.status == "ok"
                  else f"Backup ύποπτο, έλεγξέ το: {info.message}")
        return RedirectResponse("/", status_code=303)

    @app.get("/api/v1/status")
    def api_status(_user: User = Depends(current_user)):
        """Σταθερό JSON API. Θα το χρησιμοποιεί και ο μελλοντικός agent."""
        h = services.backup_health(settings)
        return {"version": __version__,
                "backup": {"last_ok_at": h.last_ok_at, "stale": h.is_stale}}

    return app


def _start_scheduler(settings: Settings, factory):  # noqa: ANN001, ANN202
    from apscheduler.schedulers.background import BackgroundScheduler

    def drive_upload():
        from app.integrations import drive_backup

        with factory() as s:
            ready = drive_backup.is_configured(s)
        if ready:
            drive_backup.upload_latest(settings, factory)
            drive_backup.upload_files(settings, factory)

    def nightly():
        try:
            services.run_backup(settings, factory, kind="nightly")
        except Exception:
            log.exception("Το νυχτερινό backup απέτυχε")
        drive_upload()

    def calendar_sync():
        from app.integrations import google

        if google.is_connected():
            google.run_sync(factory)

    def ddns():
        from app.integrations import remote

        remote.run_ddns(factory)

    def notifications():
        from app.modules.notify import service as ntf

        with factory() as s:
            try:
                ntf.run(s, ntf.webpush_sender(settings))
                s.commit()
            except Exception:  # noqa: BLE001
                log.exception("Ειδοποιήσεις")

    def reminders():
        from app.modules.notify import service as ntf
        from app.modules.reminders import service as rem

        with factory() as s:
            try:
                rem.run(s, ntf.webpush_sender(settings))
                s.commit()
            except Exception:  # noqa: BLE001
                log.exception("Υπενθυμίσεις")

    def mail():
        from app.modules.mail import service as ml
        from app.modules.notify import service as ntf

        with factory() as s:
            try:
                new, _sent = ml.run(s, None, settings.data_dir, app_settings=settings)
                notice = ml.review_notice(new)
                if notice and ml.settings(s).push:
                    ntf.deliver(s, notice, ntf.webpush_sender(settings))
                s.commit()
            except Exception:  # noqa: BLE001
                log.exception("Email")

    def connector_cert():
        from app.integrations.connector import manage

        manage.renew_if_needed(settings, factory)

    scheduler = BackgroundScheduler(timezone=TIMEZONE)
    scheduler.add_job(notifications, "interval", minutes=10, id="notifications",
                      coalesce=True, max_instances=1,
                      next_run_time=datetime.now() + timedelta(minutes=2))
    scheduler.add_job(reminders, "interval", minutes=1, id="reminders", coalesce=True,
                      max_instances=1)
    scheduler.add_job(mail, "interval", minutes=10, id="mail", coalesce=True, max_instances=1,
                      next_run_time=datetime.now() + timedelta(minutes=3))
    if not settings.server_mode:  # στο cloud το HTTPS το κάνει ο Caddy
        scheduler.add_job(connector_cert, "interval", hours=24, id="connector_cert",
                          coalesce=True, max_instances=1,
                          next_run_time=datetime.now() + timedelta(minutes=5))
    scheduler.add_job(ddns, "interval", minutes=10, id="ddns", coalesce=True,
                      max_instances=1, next_run_time=datetime.now())
    scheduler.add_job(calendar_sync, "interval", minutes=2, id="calendar_sync",
                      coalesce=True, max_instances=1, next_run_time=datetime.now())
    # Αν το ανέβασμα της νύχτας απέτυχε (π.χ. χωρίς internet), ξαναδοκιμάζει ανά 3 ώρες.
    scheduler.add_job(drive_upload, "interval", hours=3, id="drive_retry", coalesce=True,
                      max_instances=1)
    scheduler.add_job(nightly, "cron", hour=2, minute=0, id="nightly_backup",
                      misfire_grace_time=6 * 3600, coalesce=True)
    # Αν ο υπολογιστής ήταν κλειστός τη νύχτα, το backup γίνεται λίγο μετά την εκκίνηση.
    if settings.db_path.exists() and services.backup_due(settings):
        scheduler.add_job(nightly, "date", id="catchup_backup")
    scheduler.start()
    return scheduler
