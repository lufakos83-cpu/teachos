"""Email από το Gmail του χρήστη: ρυθμίσεις, πρόχειρα προς έγκριση, αποστολή, κανόνες.

Ο κωδικός εφαρμογής της Google φυλάσσεται στο keyring (Windows Credential Manager), ποτέ
στη βάση. Η αποστολή γίνεται με SMTP (smtp.gmail.com:465). Τα email των κανόνων γίνονται
πρώτα πρόχειρα. Στέλνονται μόνα τους μόνο αν ο κανόνας είναι σε «αυτόματα».
"""

from __future__ import annotations

import logging
import mimetypes
import re
import secrets
import smtplib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings as AppSettings
from app.modules.directory.models import Guardian, Student
from app.modules.mail.models import MailContact, OutgoingAttachment, OutgoingEmail
from app.modules.notify import service as ntf
from app.modules.notify.models import LessonSend
from app.modules.schedule import service as sch
from app.modules.schedule.models import Lesson

log = logging.getLogger(__name__)

KEYRING_USER = "gmail-app-password"
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
LOOKBACK = timedelta(days=2)
MAX_ATTACH = 24 * 1024 * 1024  # το Gmail δέχεται έως 25 MB μαζί

RULES = {"lesson_summary": "Σύνοψη μετά το μάθημα (τι κάναμε, εργασία, υλικό)"}
MODES = {"off": "Ανενεργό", "review": "Με έγκριση", "auto": "Αυτόματα"}
STATUS = {"draft": "Προς αποστολή", "sent": "Στάλθηκε", "failed": "Απέτυχε",
          "dropped": "Απορρίφθηκε"}
DAYS = ["Δευτέρα", "Τρίτη", "Τετάρτη", "Πέμπτη", "Παρασκευή", "Σάββατο", "Κυριακή"]

Sender = Callable[[EmailMessage], None]


class MailError(Exception):
    pass


# ---------------- Ρυθμίσεις ----------------

@dataclass
class MailSettings:
    address: str | None
    from_name: str
    signature: str
    modes: dict[str, str]
    push: bool
    since: str | None

    @property
    def ready(self) -> bool:
        return bool(self.address) and has_password()


def settings(s: Session) -> MailSettings:
    return MailSettings(
        address=sch.get_setting(s, "mail.address"),
        from_name=sch.get_setting(s, "mail.from_name") or "TeachOS",
        signature=sch.get_setting(s, "mail.signature") or "Κωνσταντίνος",
        modes={r: sch.get_setting(s, f"mail.rule.{r}") or "review" for r in RULES},
        push=(sch.get_setting(s, "mail.push") or "1") == "1",
        since=sch.get_setting(s, "mail.since"))


def claude_may_send(s: Session) -> bool:
    """Αν το Claude στέλνει απευθείας όταν του το ζητάς (αλλιώς μόνο πρόχειρα)."""
    return (sch.get_setting(s, "mail.claude_send") or "0") == "1" and settings(s).ready


def save_settings(s: Session, *, address: str, from_name: str, signature: str,
                  modes: dict[str, str], push: bool, claude_send: bool | None = None) -> None:
    address = address.strip()
    if not EMAIL_RE.match(address):
        raise MailError("Το email δεν φαίνεται σωστό.")
    sch.set_setting(s, "mail.address", address)
    sch.set_setting(s, "mail.from_name", from_name.strip() or "TeachOS")
    sch.set_setting(s, "mail.signature", signature.strip())
    for rule in RULES:
        mode = modes.get(rule, "review")
        sch.set_setting(s, f"mail.rule.{rule}", mode if mode in MODES else "review")
    sch.set_setting(s, "mail.push", "1" if push else "0")
    if claude_send is not None:
        sch.set_setting(s, "mail.claude_send", "1" if claude_send else "0")
    if not sch.get_setting(s, "mail.since"):  # δεν φτιάχνει πρόχειρα για παλιά μαθήματα
        sch.set_setting(s, "mail.since", sch.utc_now().isoformat(timespec="minutes"))


def _keyring():  # noqa: ANN202
    import keyring

    from app.integrations import google
    return keyring, google.KEYRING_SERVICE


def save_password(password: str) -> None:
    password = password.replace(" ", "").strip()  # η Google τον δείχνει σε ομάδες των 4
    if len(password) < 12:
        raise MailError("Ο κωδικός εφαρμογής έχει 16 γράμματα.")
    kr, service = _keyring()
    kr.set_password(service, KEYRING_USER, password)


def get_password() -> str | None:
    try:
        kr, service = _keyring()
        return kr.get_password(service, KEYRING_USER)
    except Exception:  # noqa: BLE001  (χωρίς διαθέσιμο keyring)
        return None


def has_password() -> bool:
    return bool(get_password())


def forget_password() -> None:
    try:
        kr, service = _keyring()
        kr.delete_password(service, KEYRING_USER)
    except Exception as exc:  # noqa: BLE001
        log.info("Ο κωδικός email δεν υπήρχε: %s", exc)


def smtp_sender(address: str, password: str) -> Sender:
    def send(msg: EmailMessage) -> None:
        try:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
                smtp.login(address, password)
                smtp.send_message(msg)
        except smtplib.SMTPAuthenticationError as exc:
            raise MailError("Το Gmail δεν δέχτηκε τον κωδικό. Χρειάζεται κωδικός εφαρμογής "
                            "(16 γράμματα), όχι ο κανονικός κωδικός του λογαριασμού.") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise MailError(f"Το email δεν στάλθηκε: {exc}") from exc
    return send


def default_sender(s: Session) -> Sender:
    cfg = settings(s)
    password = get_password()
    if not cfg.address or not password:
        raise MailError("Δεν έχει ρυθμιστεί ακόμη το Gmail (Email → Ρυθμίσεις).")
    return smtp_sender(cfg.address, password)


# ---------------- Παραλήπτες ----------------

@dataclass(frozen=True)
class Recipient:
    ref: str  # "s:3", "g:5", "c:2"
    name: str
    email: str
    label: str
    student_id: int | None = None
    contact_id: int | None = None


def _guardian_label(g: Guardian) -> str:
    return f"{g.full_name} ({g.relation or 'κηδεμόνας'} του/της {g.student.first_name})"


def recipients(s: Session) -> list[Recipient]:
    out: list[Recipient] = []
    for c in s.scalars(select(MailContact).where(MailContact.archived_at.is_(None))
                       .order_by(MailContact.name)):
        rel = f" ({c.relation})" if c.relation else ""
        out.append(Recipient(f"c:{c.id}", c.name, c.email, c.name + rel, contact_id=c.id))
    for st in s.scalars(select(Student).where(Student.archived_at.is_(None))
                        .order_by(Student.first_name)):
        if st.email:
            out.append(Recipient(f"s:{st.id}", st.first_name, st.email,
                                 f"{st.first_name} {st.last_name}".strip(), student_id=st.id))
        for g in st.guardians:
            if g.email:
                out.append(Recipient(f"g:{g.id}", g.full_name, g.email, _guardian_label(g),
                                     student_id=st.id))
    return out


def recipient(s: Session, ref: str) -> Recipient:
    for r in recipients(s):
        if r.ref == ref:
            return r
    raise MailError("Δεν βρέθηκε ο παραλήπτης ή δεν έχει email.")


def lesson_recipient(st: Student) -> tuple[str, str, bool] | None:
    """(email, όνομα, προς κηδεμόνα). Για ανήλικους πάντα στον κηδεμόνα."""
    guardians = sorted((g for g in st.guardians if g.email), key=lambda g: not g.is_payer)
    if st.is_minor or not st.email:
        if guardians:
            return guardians[0].email, guardians[0].full_name, True
        return (st.email, st.first_name, False) if st.email and not st.is_minor else None
    return st.email, st.first_name, False


# ---------------- Πρόχειρα και αποστολή ----------------

def create_draft(s: Session, *, to_addr: str, subject: str, body: str, to_name: str | None = None,
                 rule: str = "manual", key: str | None = None, lesson_id: int | None = None,
                 student_id: int | None = None, contact_id: int | None = None,
                 created_by: str = "me") -> OutgoingEmail:
    to_addr = (to_addr or "").strip()
    if not EMAIL_RE.match(to_addr):
        raise MailError("Το email του παραλήπτη δεν φαίνεται σωστό.")
    if not subject.strip() or not body.strip():
        raise MailError("Χρειάζεται θέμα και κείμενο.")
    row = OutgoingEmail(to_addr=to_addr, to_name=to_name, subject=subject.strip()[:250],
                        body=body.strip(), rule=rule, key=key, lesson_id=lesson_id,
                        student_id=student_id, contact_id=contact_id, created_by=created_by)
    s.add(row)
    s.flush()
    return row


def update_draft(s: Session, mail_id: int, *, to_addr: str, subject: str, body: str) -> OutgoingEmail:
    row = s.get(OutgoingEmail, mail_id)
    if row is None or row.status not in ("draft", "failed"):
        raise MailError("Αυτό το email δεν αλλάζει πια.")
    if not EMAIL_RE.match(to_addr.strip()):
        raise MailError("Το email του παραλήπτη δεν φαίνεται σωστό.")
    if not subject.strip() or not body.strip():
        raise MailError("Χρειάζεται θέμα και κείμενο.")
    row.to_addr, row.subject, row.body = to_addr.strip(), subject.strip()[:250], body.strip()
    return row


def build_message(cfg: MailSettings, row: OutgoingEmail,
                  files: list[tuple[str, bytes, str | None]] | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((cfg.from_name, cfg.address or ""))
    msg["To"] = formataddr((row.to_name or "", row.to_addr))
    msg["Subject"] = row.subject
    msg["Message-ID"] = make_msgid(domain="teachos.local")
    msg.set_content(row.body)
    for name, data, mime in files or []:
        maintype, _, subtype = (mime or "application/octet-stream").partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream",
                           filename=name)
    return msg


def send(s: Session, mail_id: int, sender: Sender | None = None,
         app_settings: AppSettings | None = None) -> OutgoingEmail:
    row = s.get(OutgoingEmail, mail_id)
    if row is None or row.status not in ("draft", "failed"):
        raise MailError("Αυτό το email δεν μπορεί να σταλεί.")
    cfg = settings(s)
    try:
        files = attachment_files(s, app_settings, mail_id)
        (sender or default_sender(s))(build_message(cfg, row, files))
    except MailError as exc:
        row.status, row.error = "failed", str(exc)
        s.flush()
        raise
    except Exception as exc:  # noqa: BLE001
        row.status, row.error = "failed", str(exc)[:500]
        s.flush()
        raise MailError(f"Το email δεν στάλθηκε: {exc}") from exc
    row.status, row.error, row.sent_at = "sent", None, datetime.now(UTC)
    if row.lesson_id:  # η εργασία θεωρείται σταλμένη, σβήνει και η υπενθύμιση
        s.add(LessonSend(lesson_id=row.lesson_id, channel="email"))
    s.flush()
    return row


def drop(s: Session, mail_id: int) -> None:
    row = s.get(OutgoingEmail, mail_id)
    if row is not None and row.status in ("draft", "failed"):
        row.status = "dropped"


def send_test(s: Session, sender: Sender | None = None) -> OutgoingEmail:
    cfg = settings(s)
    if not cfg.address:
        raise MailError("Συμπλήρωσε πρώτα το email σου.")
    row = create_draft(s, to_addr=cfg.address, to_name=cfg.from_name, rule="test",
                       subject="TeachOS: δοκιμαστικό email",
                       body=f"Η αποστολή email από το TeachOS δουλεύει.\n\n{cfg.signature}")
    return send(s, row.id, sender)


def drafts(s: Session) -> list[OutgoingEmail]:
    return list(s.scalars(select(OutgoingEmail).where(OutgoingEmail.status.in_(("draft", "failed")))
                          .order_by(OutgoingEmail.id)))


def draft_count(s: Session) -> int:
    return len(drafts(s))


def recent(s: Session, limit: int = 30) -> list[OutgoingEmail]:
    return list(s.scalars(select(OutgoingEmail).where(OutgoingEmail.status.in_(("sent", "dropped")))
                          .order_by(OutgoingEmail.id.desc()).limit(limit)))


# ---------------- Συνημμένα ----------------

def attachments(s: Session, mail_id: int) -> list[OutgoingAttachment]:
    return list(s.scalars(select(OutgoingAttachment).where(OutgoingAttachment.email_id == mail_id)
                          .order_by(OutgoingAttachment.id)))


def _editable(s: Session, mail_id: int) -> OutgoingEmail:
    row = s.get(OutgoingEmail, mail_id)
    if row is None or row.status not in ("draft", "failed"):
        raise MailError("Αυτό το email δεν αλλάζει πια.")
    return row


def _check_size(s: Session, mail_id: int, extra: int) -> None:
    total = sum(a.size_bytes for a in attachments(s, mail_id)) + extra
    if total > MAX_ATTACH:
        raise MailError(f"Τα συνημμένα ξεπερνούν τα 24 MB ({total / 1048576:.1f} MB). "
                        "Για μεγάλα αρχεία στείλε σύνδεσμο λήψης.")


def _safe_name(name: str) -> str:
    name = Path(name or "αρχείο").name.strip() or "αρχείο"
    return re.sub(r'[\\/:*?"<>|]+', "_", name)[:150]


def attach_upload(s: Session, app_settings: AppSettings, mail_id: int, file_name: str,
                  data: bytes, mime: str | None = None) -> OutgoingAttachment:
    _editable(s, mail_id)
    if not data:
        raise MailError(f"Το αρχείο {file_name} είναι κενό.")
    _check_size(s, mail_id, len(data))
    name = _safe_name(file_name)
    rel = Path("mail") / str(mail_id) / f"{secrets.token_hex(4)}_{name}"
    path = app_settings.files_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    att = OutgoingAttachment(email_id=mail_id, file_name=name, stored_path=rel.as_posix(),
                             size_bytes=len(data),
                             mime=mime or mimetypes.guess_type(name)[0])
    s.add(att)
    s.flush()
    return att


def attach_material(s: Session, mail_id: int, material_id: int) -> OutgoingAttachment:
    from app.modules.materials.models import Material

    _editable(s, mail_id)
    m = s.get(Material, material_id)
    if m is None or m.archived_at is not None:
        raise MailError(f"Δεν υπάρχει αρχείο Υλικού με id {material_id}.")
    if any(a.material_id == m.id for a in attachments(s, mail_id)):
        return next(a for a in attachments(s, mail_id) if a.material_id == m.id)
    _check_size(s, mail_id, m.size_bytes)
    att = OutgoingAttachment(email_id=mail_id, file_name=m.file_name, material_id=m.id,
                             size_bytes=m.size_bytes,
                             mime=m.mime or mimetypes.guess_type(m.file_name)[0])
    s.add(att)
    s.flush()
    return att


def remove_attachment(s: Session, app_settings: AppSettings | None, att_id: int) -> int | None:
    att = s.get(OutgoingAttachment, att_id)
    if att is None:
        return None
    mail_id = att.email_id
    _editable(s, mail_id)
    if att.stored_path and app_settings is not None:
        (app_settings.files_dir / att.stored_path).unlink(missing_ok=True)
    s.delete(att)
    s.flush()
    return mail_id


def attachment_files(s: Session, app_settings: AppSettings | None, mail_id: int
                     ) -> list[tuple[str, bytes, str | None]]:
    atts = attachments(s, mail_id)
    if not atts:
        return []
    if app_settings is None:
        raise MailError("Λείπουν οι ρυθμίσεις για να βρεθούν τα συνημμένα.")
    from app.modules.materials import service as mat
    from app.modules.materials.models import Material

    out = []
    for a in atts:
        if a.material_id:
            m = s.get(Material, a.material_id)
            path = mat.material_path(app_settings, m) if m else None
        else:
            path = app_settings.files_dir / (a.stored_path or "")
        if path is None or not path.is_file():
            raise MailError(f"Δεν βρέθηκε το συνημμένο {a.file_name}.")
        out.append((a.file_name, path.read_bytes(), a.mime))
    return out


def material_choices(s: Session, limit: int = 300) -> list:
    from app.modules.materials.models import Material

    return list(s.scalars(select(Material).where(Material.archived_at.is_(None))
                          .order_by(Material.id.desc()).limit(limit)))


# ---------------- Κανόνας: σύνοψη μαθήματος ----------------

def _when(dt: datetime) -> str:
    d = sch.local(dt)
    return f"{DAYS[d.weekday()]} {d.day}/{d.month}"


def _material_link(s: Session, data_dir: Path | None, lesson: Lesson) -> str | None:
    if data_dir is None:
        return None
    from app.integrations.connector import links, manage
    from app.modules.materials import service as mat

    ids = [ln.material_id for ln in mat.links_for_lesson(s, lesson.id)]
    public = sch.get_setting(s, manage.PUBLIC_URL_KEY)
    if not ids or not public:
        return None
    link = links.create(data_dir, ids, links.EMAIL_HOURS, limit=links.EMAIL_HOURS)
    until = datetime.fromtimestamp(link.expires_at)
    return f"{link.url(public)}  (κωδικός {link.pretty}, ισχύει έως {until.day}/{until.month})"


def lesson_summary(s: Session, lesson: Lesson, data_dir: Path | None = None
                   ) -> tuple[str, str, str, str] | None:
    """(email, όνομα, θέμα, κείμενο) ή None αν δεν γίνεται (τμήμα, χωρίς email ή σημείωση)."""
    st = lesson.student
    note = lesson.note
    if st is None or note is None or not ((note.topic or "").strip() or (note.homework or "").strip()):
        return None
    rcpt = lesson_recipient(st)
    if rcpt is None:
        return None
    email, name, to_guardian = rcpt
    cfg = settings(s)
    nxt = s.scalar(select(Lesson).where(Lesson.status == "scheduled", Lesson.student_id == st.id,
                                        Lesson.start_at > lesson.start_at)
                   .order_by(Lesson.start_at))
    parts = ["Καλησπέρα σας," if to_guardian else f"Γεια σου {st.first_name},", ""]
    if to_guardian:
        parts.append(f"Σας στέλνω σύνοψη από το μάθημα ({st.first_name}, "
                     f"{_when(lesson.start_at)}).")
        parts.append("")
    if (note.topic or "").strip():
        parts += ["Τι κάναμε:", note.topic.strip(), ""]
    if (note.homework or "").strip():
        when = ""
        if nxt is not None:
            when = f" ({_when(nxt.start_at)} στις {sch.local(nxt.start_at):%H:%M})"
        parts += [f"Για το επόμενο μάθημα{when}:", note.homework.strip(), ""]
    link = _material_link(s, data_dir, lesson)
    if link:
        parts += ["Το υλικό του μαθήματος:", link, ""]
    parts.append(cfg.signature)
    subject = f"Μάθημα {_when(lesson.start_at)}: σύνοψη" + (f" ({st.first_name})" if to_guardian else "")
    return email, name, subject, "\n".join(parts)


def draft_for_lesson(s: Session, lesson: Lesson, data_dir: Path | None = None,
                     created_by: str = "me") -> OutgoingEmail:
    key = f"lesson_summary:{lesson.id}"
    existing = s.scalar(select(OutgoingEmail).where(OutgoingEmail.key == key))
    if existing is not None:
        if existing.status == "dropped":  # ξανά, κατ' απαίτηση του χρήστη
            existing.key = f"{key}:dropped:{existing.id}"
            s.flush()
        else:
            return existing
    made = lesson_summary(s, lesson, data_dir)
    if made is None:
        raise MailError("Για αυτό το μάθημα δεν γίνεται σύνοψη: χρειάζεται σημείωση και email "
                        "μαθητή ή κηδεμόνα (για ανήλικους, του κηδεμόνα).")
    email, name, subject, body = made
    return create_draft(s, to_addr=email, to_name=name, subject=subject, body=body,
                        rule="lesson_summary", key=key, lesson_id=lesson.id,
                        student_id=lesson.student_id, created_by=created_by)


def run(s: Session, sender: Sender | None = None, data_dir: Path | None = None,
        now: datetime | None = None, app_settings: AppSettings | None = None
        ) -> tuple[list[OutgoingEmail], int]:
    """Ο χρονοπρογραμματιστής: φτιάχνει πρόχειρα και στέλνει όσα είναι «αυτόματα».

    Επιστρέφει (νέα πρόχειρα προς έγκριση, πόσα στάλθηκαν).
    """
    now = now or sch.utc_now()
    cfg = settings(s)
    if not cfg.address or not cfg.since:
        return [], 0
    since = max(datetime.fromisoformat(cfg.since), now - LOOKBACK)
    new: list[OutgoingEmail] = []
    mode = cfg.modes["lesson_summary"]
    if mode != "off":
        done = set(s.scalars(select(OutgoingEmail.lesson_id).where(
            OutgoingEmail.rule == "lesson_summary", OutgoingEmail.lesson_id.is_not(None))))
        sent_other = set(s.scalars(select(LessonSend.lesson_id)))
        for lesson in s.scalars(select(Lesson).where(
                Lesson.student_id.is_not(None), Lesson.status != "cancelled",
                Lesson.end_at >= since, Lesson.end_at <= now)):
            if lesson.id in done or lesson.id in sent_other:
                continue
            if lesson_summary(s, lesson, None) is None:
                continue
            new.append(draft_for_lesson(s, lesson, data_dir, created_by="app"))
    sent = 0
    quiet = ntf.prefs(s).quiet(sch.local(now).time())
    if not quiet and (sender is not None or cfg.ready):
        auto = [d for d in drafts(s) if d.status == "draft" and cfg.modes.get(d.rule) == "auto"]
        for d in auto:
            try:
                send(s, d.id, sender, app_settings)
                sent += 1
            except MailError as exc:
                log.warning("Αυτόματο email απέτυχε: %s", exc)
        new = [d for d in new if d.status == "draft"]
    return new, sent


def review_notice(new: list[OutgoingEmail]) -> ntf.Notice | None:
    if not new:
        return None
    names = ", ".join(sorted({d.to_name or d.to_addr for d in new}))
    title = "Email προς έγκριση" + (f" ({len(new)})" if len(new) > 1 else "")
    return ntf.Notice(f"mail:{','.join(str(d.id) for d in new)}", "mail_review", title,
                      names, "/mail")


# ---------------- Επαφές ----------------

def save_contact(s: Session, contact_id: int | None, *, name: str, email: str,
                 relation: str | None) -> MailContact:
    if not name.strip():
        raise MailError("Χρειάζεται όνομα.")
    if not EMAIL_RE.match(email.strip()):
        raise MailError("Το email δεν φαίνεται σωστό.")
    c = s.get(MailContact, contact_id) if contact_id else None
    if c is None:
        c = MailContact(name=name.strip(), email=email.strip())
        s.add(c)
    c.name, c.email, c.relation = name.strip(), email.strip(), (relation or "").strip() or None
    s.flush()
    return c


def archive_contact(s: Session, contact_id: int) -> None:
    c = s.get(MailContact, contact_id)
    if c is not None:
        c.archived_at = datetime.now(UTC)


def contacts(s: Session) -> list[MailContact]:
    return list(s.scalars(select(MailContact).where(MailContact.archived_at.is_(None))
                          .order_by(MailContact.name)))
