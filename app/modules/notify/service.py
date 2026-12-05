"""Ειδοποιήσεις στο κινητό: τι πρέπει να ειπωθεί, πότε, και η αποστολή μέσω Web Push.

Οι κανόνες είναι καθαρές συναρτήσεις του «τώρα» (compute), ώστε να ελέγχονται εύκολα.
Κάθε ειδοποίηση έχει μοναδικό κλειδί: δεν ξαναστέλνεται, και ό,τι «πέφτει» σε ήσυχες ώρες
στέλνεται όταν τελειώσουν, αν ισχύει ακόμη.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.money import format_eur
from app.modules.finance import service as fin
from app.modules.notify.models import LessonSend, NotificationLog, PushSubscription
from app.modules.schedule import service as sch
from app.modules.schedule.models import Lesson

log = logging.getLogger(__name__)

KINDS = {
    "pay_today": "Πληρωμή στο σημερινό μάθημα",
    "overdue": "Καθυστερήσεις πληρωμών",
    "org_window": "Ξεκινά η περίοδος πληρωμής οργανισμού",
    "missing_note": "Μάθημα χωρίς σημείωση",
    "homework_unsent": "Εργασία που δεν στάλθηκε",
    "bill_due": "Λογαριασμός που λήγει ή έληξε",
    "income_late": "Σταθερό έσοδο που καθυστερεί (π.χ. Μισθός)",
}
DEFAULTS = {
    "notify.kinds": ",".join(KINDS),
    "notify.morning": "08:30",
    "notify.quiet_from": "22:00",
    "notify.quiet_to": "08:00",
    "notify.note_after_hours": "2",
    "notify.homework_after_hours": "4",
}
LOOKBACK = timedelta(days=3)
GROUP_OVER = 2  # πάνω από τόσες του ίδιου είδους, μαζεύονται σε μία


# ---------------- Ρυθμίσεις ----------------

@dataclass
class Prefs:
    kinds: set[str]
    morning: time
    quiet_from: time
    quiet_to: time
    note_after: timedelta
    homework_after: timedelta

    def quiet(self, t: time) -> bool:
        if self.quiet_from <= self.quiet_to:
            return self.quiet_from <= t < self.quiet_to
        return t >= self.quiet_from or t < self.quiet_to


def _t(value: str) -> time:
    h, m = value.split(":")
    return time(int(h), int(m))


def prefs(s: Session) -> Prefs:
    g = {k: sch.get_setting(s, k, v) or v for k, v in DEFAULTS.items()}
    return Prefs(kinds={k for k in g["notify.kinds"].split(",") if k in KINDS},
                 morning=_t(g["notify.morning"]), quiet_from=_t(g["notify.quiet_from"]),
                 quiet_to=_t(g["notify.quiet_to"]),
                 note_after=timedelta(hours=float(g["notify.note_after_hours"])),
                 homework_after=timedelta(hours=float(g["notify.homework_after_hours"])))


def save_prefs(s: Session, *, kinds: list[str], morning: str, quiet_from: str, quiet_to: str,
               note_after_hours: str, homework_after_hours: str) -> None:
    for value in (morning, quiet_from, quiet_to):
        _t(value)  # έλεγχος μορφής ΩΩ:ΛΛ
    for value in (note_after_hours, homework_after_hours):
        if not 0 <= float(value) <= 72:
            raise ValueError("Οι ώρες είναι από 0 έως 72")
    sch.set_setting(s, "notify.kinds", ",".join(k for k in kinds if k in KINDS) or "-")
    sch.set_setting(s, "notify.morning", morning)
    sch.set_setting(s, "notify.quiet_from", quiet_from)
    sch.set_setting(s, "notify.quiet_to", quiet_to)
    sch.set_setting(s, "notify.note_after_hours", note_after_hours)
    sch.set_setting(s, "notify.homework_after_hours", homework_after_hours)


# ---------------- Κανόνες ----------------

@dataclass(frozen=True)
class Notice:
    key: str
    kind: str
    title: str
    body: str
    url: str = "/"
    actions: list | None = None


def _hm(dt: datetime) -> str:
    return sch.local(dt).strftime("%H:%M")


def _dm(d: date) -> str:
    return f"{d.day}/{d.month}"


def compute(s: Session, now: datetime | None = None, p: Prefs | None = None) -> list[Notice]:
    """Όλες οι ειδοποιήσεις που ισχύουν τώρα (πριν από ήσυχες ώρες και διπλότυπα)."""
    now = now or sch.utc_now()
    p = p or prefs(s)
    local_now = sch.local(now)
    today = local_now.date()
    after_morning = local_now.time() >= p.morning
    every3 = today.toordinal() // 3  # τα υπενθυμιστικά καθυστέρησης ξαναστέλνονται ανά 3 μέρες
    out: list[Notice] = []

    if after_morning and ({"pay_today", "overdue"} & p.kinds):
        money = fin.finance_attention(s, now)
        for b in money.students_due:
            ag, nl = b.agreement, b.next_lesson
            name = ag.student.first_name
            overdue = (b.mode == "per_lesson" and b.owed_cents > 0) or \
                (b.mode == "prepaid" and b.remaining_minutes < 0)
            if nl is not None and sch.local(nl.start_at).date() == today and nl.end_at > now:
                if "pay_today" in p.kinds:
                    out.append(Notice(
                        f"pay_today:{ag.id}:{today}", "pay_today", f"Πληρωμή σήμερα: {name}",
                        f"Στο μάθημα των {_hm(nl.start_at)} πληρώνει {format_eur(b.due_amount_cents)}"
                        f" ({b.summary.lower()}).", f"/lessons/{nl.id}"))
            elif overdue and "overdue" in p.kinds:
                out.append(Notice(f"overdue_s:{ag.id}:{every3}", "overdue",
                                  f"Εκκρεμεί πληρωμή: {name}", b.summary + ".",
                                  f"/students/{ag.student_id}"))
        for org, m in money.org_due:
            if m.status in ("late", "partial") and "overdue" in p.kinds:
                when = f", η προθεσμία ήταν έως {_dm(m.due_to)}" if m.due_to else ""
                out.append(Notice(f"overdue_o:{org.id}:{m.key}:{every3}", "overdue",
                                  f"Καθυστέρηση: {org.name}",
                                  f"{m.label}: υπόλοιπο {format_eur(m.remaining_cents)}{when}.",
                                  "/finance"))
            elif m.status == "due" and "org_window" in p.kinds:
                window = f" ({_dm(m.due_from)} έως {_dm(m.due_to)})" if m.due_to else ""
                out.append(Notice(f"org_window:{org.id}:{m.key}", "org_window",
                                  f"Αναμένεται πληρωμή: {org.name}",
                                  f"{m.label}: {format_eur(m.remaining_cents)}{window}.",
                                  "/finance"))

    if after_morning and ({"bill_due", "income_late"} & p.kinds):
        from app.modules.household import service as hh

        plan = hh.month_plan(s, today=today)
        if "bill_due" in p.kinds:
            for ln in plan.bills:
                if ln.status in ("soon", "late"):
                    state = "late" if ln.status == "late" else "soon"
                    key = f"bill:{ln.item.id}:{ln.key}:{state}" + (f":{every3}" if state == "late"
                                                                   else "")
                    body = (f"Έληξε στις {_dm(ln.due)}" if state == "late"
                            else f"Λήγει στις {_dm(ln.due)}") + \
                        f": {format_eur(ln.remaining_cents)}."
                    out.append(Notice(key, "bill_due", f"Λογαριασμός: {ln.item.name}", body,
                                      f"/budget?m={ln.key}"))
        if "income_late" in p.kinds:
            for a in plan.arrears:
                out.append(Notice(f"income_late:{a.item.id}:{every3}", "income_late",
                                  f"Καθυστέρηση: {a.item.name}",
                                  f"Χρωστάει {format_eur(a.total_cents)} για "
                                  f"{len(a.lines)} {'μήνα' if len(a.lines) == 1 else 'μήνες'}.",
                                  "/budget"))

    if {"missing_note", "homework_unsent"} & p.kinds:
        recent = s.scalars(select(Lesson).where(
            Lesson.status != "cancelled", Lesson.end_at <= now,
            Lesson.end_at >= now - LOOKBACK).order_by(Lesson.end_at)).all()
        sent = set(s.scalars(select(LessonSend.lesson_id).where(
            LessonSend.lesson_id.in_([ln.id for ln in recent])))) if recent else set()
        for ln in recent:
            name = ln.target_name
            when = f"{_dm(sch.local(ln.start_at).date())} {_hm(ln.start_at)}"
            has_topic = ln.note is not None and bool(ln.note.topic)
            if "missing_note" in p.kinds and not has_topic and ln.end_at <= now - p.note_after:
                out.append(Notice(f"note:{ln.id}", "missing_note", f"Σημείωση: {name}",
                                  f"Το μάθημα της {when} δεν έχει «τι κάναμε».",
                                  f"/lessons/{ln.id}"))
            hw = ln.note.homework if ln.note else None
            if "homework_unsent" in p.kinds and hw and ln.id not in sent and \
                    ln.end_at <= now - p.homework_after:
                out.append(Notice(f"hw:{ln.id}", "homework_unsent", f"Εργασία: {name}",
                                  f"Δεν έχει σταλεί η εργασία του μαθήματος της {when}.",
                                  f"/lessons/{ln.id}#send"))
    return out


def pending(s: Session, now: datetime | None = None) -> list[Notice]:
    """Όσες δεν έχουν σταλεί ήδη."""
    notices = compute(s, now)
    if not notices:
        return []
    done = set(s.scalars(select(NotificationLog.key).where(
        NotificationLog.key.in_([n.key for n in notices]))))
    return [n for n in notices if n.key not in done]


def group(notices: list[Notice]) -> list[tuple[Notice, list[Notice]]]:
    """Πολλές του ίδιου είδους γίνονται μία, για να μη γεμίζει το κινητό."""
    by_kind: dict[str, list[Notice]] = {}
    for n in notices:
        by_kind.setdefault(n.kind, []).append(n)
    out = []
    for kind, items in by_kind.items():
        if len(items) <= GROUP_OVER:
            out.extend((n, [n]) for n in items)
            continue
        names = ", ".join(n.title.split(": ", 1)[-1] for n in items[:6])
        more = f" και άλλα {len(items) - 6}" if len(items) > 6 else ""
        url = {"missing_note": "/week", "homework_unsent": "/week", "bill_due": "/budget",
               "income_late": "/budget"}.get(kind, "/finance")
        head = Notice(f"group:{kind}", kind, f"{KINDS[kind]} ({len(items)})", names + more, url)
        out.append((head, items))
    return out


# ---------------- Web Push ----------------

def _vapid_path(settings: Settings) -> Path:
    return settings.data_dir / "push" / "vapid_private.pem"


def vapid(settings: Settings):  # noqa: ANN201
    """Τα κλειδιά VAPID (δημιουργούνται την πρώτη φορά, μένουν στον φάκελο δεδομένων)."""
    from py_vapid import Vapid02

    path = _vapid_path(settings)
    if path.exists():
        return Vapid02.from_file(str(path))
    v = Vapid02()
    v.generate_keys()
    path.parent.mkdir(parents=True, exist_ok=True)
    v.save_key(str(path))
    return v


def public_key(settings: Settings) -> str:
    from cryptography.hazmat.primitives import serialization

    raw = vapid(settings).public_key.public_bytes(serialization.Encoding.X962,
                                                  serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def subscribe(s: Session, sub: dict, label: str | None = None) -> PushSubscription:
    endpoint = sub.get("endpoint", "")
    keys = sub.get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("Μη έγκυρη συνδρομή ειδοποιήσεων")
    row = s.scalar(select(PushSubscription).where(PushSubscription.endpoint == endpoint))
    if row is None:
        row = PushSubscription(endpoint=endpoint, p256dh=keys["p256dh"], auth=keys["auth"])
        s.add(row)
    row.p256dh, row.auth = keys["p256dh"], keys["auth"]
    row.label = (label or "")[:120] or row.label
    s.flush()
    return row


Sender = Callable[[PushSubscription, dict], None]


class Gone(Exception):
    """Η συσκευή δεν δέχεται πια ειδοποιήσεις (απεγκατάσταση, άρση άδειας)."""


def webpush_sender(settings: Settings) -> Sender:
    def send(sub: PushSubscription, payload: dict) -> None:
        from pywebpush import WebPushException, webpush

        try:
            webpush({"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}},
                    data=json.dumps(payload, ensure_ascii=False),
                    vapid_private_key=str(_vapid_path(settings)),
                    vapid_claims={"sub": "mailto:teachos@localhost"}, ttl=6 * 3600, timeout=15)
        except WebPushException as exc:
            status = getattr(exc.response, "status_code", None)
            if status in (404, 410):
                raise Gone(str(status)) from exc
            raise

    return send


def deliver(s: Session, notice: Notice, sender: Sender, covers: list[Notice] | None = None) -> int:
    """Στέλνει σε όλες τις συσκευές και καταγράφει τα κλειδιά. Επιστρέφει πόσες πήραν."""
    payload = {"title": notice.title, "body": notice.body, "url": notice.url,
               "tag": notice.key}
    if notice.actions:
        payload["actions"] = notice.actions
    ok = 0
    for sub in s.scalars(select(PushSubscription)).all():
        try:
            sender(sub, payload)
            sub.last_ok_at, sub.last_error = datetime.now(UTC), None
            ok += 1
        except Gone:
            s.delete(sub)
        except Exception as exc:  # noqa: BLE001
            sub.last_error = str(exc)[:500]
            log.warning("Ειδοποίηση δεν στάλθηκε: %s", exc)
    for n in covers or [notice]:
        s.add(NotificationLog(key=n.key, kind=n.kind, title=n.title, body=n.body, url=n.url,
                              delivered=ok))
    s.flush()
    return ok


def run(s: Session, sender: Sender, now: datetime | None = None) -> int:
    """Το τρέχει ο χρονοπρογραμματιστής κάθε 10 λεπτά. Σέβεται τις ήσυχες ώρες."""
    now = now or sch.utc_now()
    p = prefs(s)
    if p.quiet(sch.local(now).time()):
        return 0
    if s.scalar(select(PushSubscription.id).limit(1)) is None:
        return 0
    sent = 0
    for head, covers in group(pending(s, now)):
        deliver(s, head, sender, covers)
        sent += 1
    return sent


def test_notice() -> Notice:
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
    return Notice(f"test:{stamp}", "test", "TeachOS", "Οι ειδοποιήσεις δουλεύουν σε αυτή τη συσκευή.")


# ---------------- Αποστολή εργασίας ----------------

CHANNELS = {"whatsapp": "WhatsApp", "viber": "Viber", "sms": "SMS", "email": "Email",
            "other": "Αλλιώς"}


def _phone(raw: str | None) -> str | None:
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if len(digits) == 10 and digits.startswith(("69", "2")):
        digits = "30" + digits
    return digits or None


def homework_message(s: Session, lesson: Lesson) -> str:
    nxt = s.scalar(select(Lesson).where(
        Lesson.status == "scheduled", Lesson.start_at > lesson.start_at,
        (Lesson.student_id == lesson.student_id) if lesson.student_id
        else (Lesson.class_group_id == lesson.class_group_id)).order_by(Lesson.start_at))
    who = lesson.student.first_name if lesson.student else "σε όλους"
    when = ""
    if nxt is not None:
        d = sch.local(nxt.start_at)
        days = ["Δευτέρα", "Τρίτη", "Τετάρτη", "Πέμπτη", "Παρασκευή", "Σάββατο", "Κυριακή"]
        when = f" ({days[d.weekday()]} {d.day}/{d.month} στις {d:%H:%M})"
    hw = lesson.note.homework if lesson.note else ""
    return f"Γεια {who}! Για το επόμενο μάθημα{when}:\n{hw}"


def contact(lesson: Lesson) -> tuple[str | None, str | None]:
    """Τηλέφωνο και email: του μαθητή, αλλιώς του πρώτου κηδεμόνα."""
    st = lesson.student
    if st is None:
        return None, None
    phone, email = st.phone, st.email
    for g in getattr(st, "guardians", []) or []:
        phone = phone or g.phone
        email = email or g.email
    return _phone(phone), email


def send_link(s: Session, lesson: Lesson, channel: str) -> str | None:
    text = homework_message(s, lesson)
    phone, email = contact(lesson)
    q = quote(text)
    if channel == "whatsapp":
        return f"https://wa.me/{phone}?text={q}" if phone else f"https://wa.me/?text={q}"
    if channel == "viber":
        return f"viber://forward?text={q}"
    if channel == "sms":
        return f"sms:{'+' + phone if phone else ''}?body={q}"
    if channel == "email":
        return f"mailto:{email or ''}?subject={quote('Εργασία για το επόμενο μάθημα')}&body={q}"
    return None


def mark_sent(s: Session, lesson_id: int, channel: str) -> LessonSend:
    if channel not in CHANNELS:
        raise ValueError("Άγνωστος τρόπος αποστολής")
    row = LessonSend(lesson_id=lesson_id, channel=channel)
    s.add(row)
    s.flush()
    return row


def sends_for(s: Session, lesson_id: int) -> list[LessonSend]:
    return list(s.scalars(select(LessonSend).where(LessonSend.lesson_id == lesson_id)
                          .order_by(LessonSend.sent_at)))
