"""Ο δημόσιος server του connector: MCP στο /mcp, OAuth, σελίδα έγκρισης. Τίποτα άλλο.

Τρέχει σε δική του θύρα (8444) με πιστοποιητικό Let's Encrypt. Η υπόλοιπη
εφαρμογή δεν είναι προσβάσιμη από εδώ.
"""

from __future__ import annotations

import html
import json
import logging
from datetime import date

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.utilities.types import Image
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from sqlalchemy import select
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from app.config import Settings
from app.core.models import User
from app.core.security import LoginThrottle, verify_password
from app.integrations.connector import data
from app.integrations.connector.oauth import ALL_SCOPES, SCOPE, SCOPE_WRITE, Provider, Store

log = logging.getLogger(__name__)

INSTRUCTIONS = """\
Αυτός ο connector δίνει πρόσβαση ανάγνωσης στο TeachOS, το σύστημα διδασκαλίας του
Κωνσταντίνου (μαθητές, τμήματα, μαθήματα με σημειώσεις, υλικό και αρχεία, οικονομικά).
Οι μαθητές εμφανίζονται μόνο με το μικρό τους όνομα. Ξεκίνα με find_students ή list_groups
για να βρεις το id, μετά student_overview ή group_overview. Για να διαβάσεις ένα αρχείο
υλικού χρησιμοποίησε read_material με το id του. Οι ημερομηνίες είναι ώρα Ελλάδας.

Αν ο χρήστης έχει δώσει άδεια γραφής: save_material σώζει ό,τι φτιάξεις ως αρχείο στο Υλικό
(με κατάληξη .docx το Markdown γίνεται Word) και το αναθέτει σε μαθητή, τμήμα ή μάθημα.
ΠΡΟΕΠΙΛΟΓΗ: ό,τι φτιάχνεις για μαθητή ή τμήμα το σώζεις με save_material και student_id ή
group_id, οπότε κουμπώνει αυτόματα στο σημερινό ή στο επόμενο μάθημα. Αν ο χρήστης πει
μέρα («για την Πέμπτη»), δώσε lesson_date. Πες του σε ποιο μάθημα κούμπωσε.
save_lesson_note γράφει «τι κάναμε» και «εργασία» σε μάθημα, give_material αναθέτει υλικό
που ήδη υπάρχει.
ΔΙΑΓΩΝΙΣΜΑΤΑ και ΑΣΚΗΣΕΙΣ: όταν ο χρήστης ζητά διαγώνισμα, ασκήσεις ή φυλλάδιο, σώσε τα ως
ΕΝΑ αρχείο με save_material (kind="test" ή "exercises", file_name .docx, οι λύσεις στο τέλος μετά από
γραμμή --- και επικεφαλίδα «# Λύσεις»). ΜΗΝ βάζεις τις ασκήσεις στην τράπεζα, εκτός αν το
ζητήσει ρητά. Τράπεζα ασκήσεων (κατηγορίες: Python, SQL, Java, C++, Microsoft Office κ.λπ.):
add_exercises μόνο με ρητό αίτημα, find_exercises βρίσκει όσες δεν έχουν δοθεί σε κάποιον,
build_test φτιάχνει διαγώνισμα από ασκήσεις που ήδη υπάρχουν στην τράπεζα. Πιστοποιήσεις: certifications, add_practice_score, set_exam_date. Ύλη
τμημάτων: φαίνεται στο group_overview, add_syllabus, mark_syllabus_done.
ΛΗΨΗ ΑΡΧΕΙΩΝ: όταν ο χρήστης θέλει να κατεβάσει αρχεία (π.χ. από υπολογιστή του κολεγίου),
δώσε του σύνδεσμο με download_link (lesson_id για όλα τα αρχεία ενός μαθήματος).
Σώζε μόνο όταν το ζητά ο χρήστης και πες του τι σώθηκε.
EMAIL: όταν ο χρήστης ζητά να σταλεί email, δες πρώτα mail_contacts (επαφές όπως η σύζυγος)
και μετά draft_email: contact_id για επαφή, student_id για μαθητή ή κηδεμόνα (η εφαρμογή
βρίσκει τη διεύθυνση, εσύ δεν τη βλέπεις), ή address αν ο χρήστης σου έδωσε διεύθυνση.
Γράψε το κείμενο στα ελληνικά, φυσικά, χωρίς υπογραφή (μπαίνει αυτόματα). Για συνημμένο
δώσε material_ids (αρχεία του Υλικού, ή ό,τι μόλις σώθηκε με save_material).
ΥΠΕΝΘΥΜΙΣΕΙΣ: «θύμισέ μου...» σημαίνει add_reminder με την ώρα σε ώρα Ελλάδας (υπολόγισε
«αύριο», «την Τρίτη» από τη σημερινή ημερομηνία· χωρίς ώρα βάλε 09:00). list_reminders για
«τι έχω να θυμηθώ». Επιβεβαίωσε στον χρήστη μέρα και ώρα.
ΠΡΟΣΩΠΙΚΑ ΟΙΚΟΝΟΜΙΚΑ: household_month, μόνο αν τα έχει επιτρέψει ο χρήστης. Για αποστολή του
πίνακα μήνα: draft_email με attach_budget_month. send_now=true μόνο
αν ο χρήστης είπε ρητά «στείλ' το». Πες του αν στάλθηκε ή αν περιμένει έγκριση.
"""

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                        openWorldHint=False)
NO_WRITE = ("Δεν υπάρχει άδεια γραφής. Στο Claude: Connectors, TeachOS, Disconnect και ξανά "
            "Connect, με τσεκαρισμένο το «Να μπορεί και να σώζει».")


def _can_write() -> bool:
    from mcp.server.auth.middleware.auth_context import get_access_token

    token = get_access_token()
    return token is not None and SCOPE_WRITE in token.scopes


class ExerciseIn(BaseModel):
    title: str = Field(description="Σύντομος τίτλος")
    body: str = Field(description="Πλήρης εκφώνηση (Markdown, κώδικας σε ```)")
    solution: str | None = Field(default=None, description="Πλήρης λύση")
    subject: str = Field(description="Κατηγορία τράπεζας: Python, SQL, Java, C++, "
                               "Microsoft Office κ.λπ.")
    topic: str | None = Field(default=None, description="Θέμα, π.χ. Λεξικά, JOIN")
    difficulty: int = Field(default=2, ge=1, le=3, description="1 εύκολη, 2 μέτρια, 3 δύσκολη")
    tags: str | None = Field(default=None, description="Ετικέτες χωρισμένες με κόμμα")


def _json(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1, default=str)


def _parse_date(value: str) -> date:
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            from datetime import datetime

            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    raise ValueError("Ημερομηνία σε μορφή ΕΕΕΕ-ΜΜ-ΗΗ")


def build_mcp(settings: Settings, factory, public_url: str, store: Store) -> MCPServer:  # noqa: ANN001
    provider = Provider(store, public_url, settings.secret_key())
    auth = AuthSettings(
        issuer_url=public_url,
        resource_server_url=f"{public_url}/mcp",
        validate_token_resource=False,
        required_scopes=[SCOPE],
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=ALL_SCOPES, default_scopes=ALL_SCOPES),
        revocation_options=RevocationOptions(enabled=True),
    )
    mcp = MCPServer(name="TeachOS", instructions=INSTRUCTIONS, auth=auth,
                    auth_server_provider=provider)
    mcp.provider = provider  # type: ignore[attr-defined]

    def tool(func):  # noqa: ANN001, ANN202
        return mcp.tool(annotations=READ_ONLY, structured_output=False)(func)

    @tool
    def find_students(query: str = "", include_old: bool = False) -> str:
        """Λίστα μαθητών ιδιαίτερων (μικρό όνομα, μαθήματα, στόχοι). Το query ψάχνει στο όνομα,
        χωρίς τόνους. Με include_old=True εμφανίζονται και οι παλιοί μαθητές."""
        with factory() as s:
            return _json(data.find_students(s, query, include_old))

    @tool
    def list_groups() -> str:
        """Τα τμήματα στους οργανισμούς (Κολέγιο, ΙΕΚ, Online κ.λπ.)."""
        with factory() as s:
            return _json(data.list_groups(s))

    @tool
    def student_overview(student_id: int, history: int = 10) -> str:
        """Πλήρης εικόνα μαθητή: στόχοι, σημειώσεις, πρόσφατα μαθήματα με τι κάναμε και
        εργασία, επόμενα μαθήματα, υλικό που του δόθηκε, οικονομική κατάσταση."""
        with factory() as s:
            return _json(data.student_overview(s, student_id, max(1, min(history, 100))))

    @tool
    def group_overview(group_id: int, history: int = 10) -> str:
        """Πλήρης εικόνα τμήματος: πρόσφατα και επόμενα μαθήματα με σημειώσεις, υλικό."""
        with factory() as s:
            return _json(data.group_overview(s, group_id, max(1, min(history, 100))))

    @tool
    def lessons(from_date: str, to_date: str, student_id: int | None = None,
                group_id: int | None = None) -> str:
        """Μαθήματα σε διάστημα ημερομηνιών (ΕΕΕΕ-ΜΜ-ΗΗ), με κατάσταση και σημειώσεις.
        Προαιρετικά μόνο για έναν μαθητή ή ένα τμήμα."""
        with factory() as s:
            return _json(data.lessons(s, _parse_date(from_date), _parse_date(to_date),
                                      student_id, group_id))

    @tool
    def find_materials(query: str = "", student_id: int | None = None,
                       group_id: int | None = None) -> str:
        """Αναζήτηση στο υλικό (τίτλος, ετικέτες, όνομα αρχείου, σημειώσεις). Προαιρετικά
        μόνο όσα δόθηκαν σε έναν μαθητή ή τμήμα. Επιστρέφει id για το read_material."""
        with factory() as s:
            return _json(data.find_materials(s, query, student_id, group_id))

    @tool
    def read_material(material_id: int) -> list:
        """Διαβάζει το περιεχόμενο ενός αρχείου υλικού: κείμενο από pdf, docx, pptx, xlsx,
        κώδικα και txt, ή την ίδια την εικόνα για png και jpg."""
        with factory() as s:
            fc = data.read_material(s, settings, material_id)
        if fc.image is not None:
            fmt = (fc.image_mime or "image/png").split("/")[1]
            return [fc.header, Image(data=fc.image, format=fmt)]
        return [f"{fc.header}\n\n{fc.text}"]

    @tool
    def finance_overview(months: int = 6) -> str:
        """Οικονομικά: αξία μαθημάτων και εισπράξεις ανά μήνα, κατάσταση κάθε μαθητή
        (υπόλοιπο, ποιος πληρώνει στο επόμενο), μήνες οργανισμών και τι εκκρεμεί."""
        with factory() as s:
            return _json(data.finance_overview(s, months))

    @tool
    def certifications() -> str:
        """Όλοι οι στόχοι πιστοποίησης σε εξέλιξη: ημερομηνία εξέτασης, βαθμοί test,
        μέσος όρος, ετοιμότητα (Έτοιμος, Σχεδόν, Όχι ακόμη)."""
        with factory() as s:
            return _json(data.certifications(s))

    @tool
    def find_exercises(query: str = "", subject: str | None = None, topic: str | None = None,
                       difficulty: int | None = None, not_given_student_id: int | None = None,
                       not_given_group_id: int | None = None) -> str:
        """Αναζήτηση στην τράπεζα ασκήσεων. Με not_given_student_id ή not_given_group_id
        επιστρέφει μόνο όσες δεν έχουν δοθεί ακόμη. Δείχνει και τα θέματα της τράπεζας."""
        with factory() as s:
            return _json(data.find_exercises(s, query, subject, topic, difficulty,
                                             not_given_student_id, not_given_group_id))

    @tool
    def download_link(material_ids: list[int] | None = None, lesson_id: int | None = None,
                      hours: float = 2) -> str:
        """Δίνει προσωρινό σύνδεσμο λήψης για αρχεία του Υλικού, για να τα κατεβάσει ο χρήστης
        σε οποιονδήποτε υπολογιστή (π.χ. στο κολέγιο). Με lesson_id δίνει όλα τα αρχεία του
        μαθήματος. Πολλά αρχεία κατεβαίνουν μαζί σε zip. Λήγει σε 2 ώρες (έως 24). Δώσε στον
        χρήστη τον σύνδεσμο ως κανονικό link."""
        from app.integrations.connector import links
        from app.modules.materials import service as mat

        ids = list(material_ids or [])
        with factory() as s:
            if lesson_id:
                ids += [ln.material_id for ln in mat.links_for_lesson(s, lesson_id)]
            names = [m.file_name for m in (s.get(data.Material, i) for i in ids)
                     if m is not None and m.archived_at is None]
        if not names:
            return "Δεν βρέθηκαν αρχεία για λήψη."
        link = links.create(settings.data_dir, ids, hours)
        from datetime import datetime

        return _json({"σύνδεσμος": link.url(public_url), "κωδικός": link.pretty,
                      "αρχεία": names,
                      "λήγει": datetime.fromtimestamp(link.expires_at).strftime("%H:%M")})

    def wtool(func):  # noqa: ANN001, ANN202
        return mcp.tool(annotations=WRITE, structured_output=False)(func)

    @wtool
    def save_material(title: str, content: str, file_name: str, kind: str = "exercises",
                      student_id: int | None = None, group_id: int | None = None,
                      lesson_id: int | None = None, lesson_date: str | None = None,
                      subject: str | None = None, tags: str | None = None,
                      notes: str | None = None) -> str:
        """Σώζει νέο αρχείο στο Υλικό και (προαιρετικά) το αναθέτει σε μαθητή, τμήμα ή μάθημα.
        Αυτός είναι ο τρόπος για διαγώνισμα ή φυλλάδιο σε ένα αρχείο (λύσεις στο τέλος).
        Με student_id ή group_id το αρχείο κουμπώνει ΑΥΤΟΜΑΤΑ στο μάθημα: το σημερινό, αλλιώς
        το επόμενο. lesson_date (ΕΕΕΕ-ΜΜ-ΗΗ) για μάθημα συγκεκριμένης μέρας, lesson_id για
        συγκεκριμένο μάθημα.
        content: το πλήρες κείμενο. file_name με κατάληξη .md, .py, .sql, .txt κ.λπ., ή .docx
        για να γίνει το Markdown έγγραφο Word. kind: notes, exercises, solutions, test,
        student_work, other. tags: λέξεις χωρισμένες με κόμμα."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            return _json(data.save_material(
                s, settings, title=title, content=content, file_name=file_name, kind=kind,
                student_id=student_id, group_id=group_id, lesson_id=lesson_id,
                lesson_date=_parse_date(lesson_date) if lesson_date else None,
                subject=subject, tags=tags, notes=notes))

    @tool
    def household_month(month: str | None = None) -> str:
        """Προσωπικά οικονομικά του μήνα (ΕΕΕΕ-ΜΜ, αλλιώς ο τρέχων): έσοδα και έξοδα με
        αναμενόμενο, πληρωμένο και υπόλοιπο, και σύνολα. Λειτουργεί μόνο αν ο χρήστης το έχει
        επιτρέψει. Δεν αλλάζει τίποτα."""
        with factory() as s:
            try:
                return _json(data.household_month(s, month))
            except PermissionError as exc:
                return str(exc)

    @tool
    def list_reminders(days: int = 14) -> str:
        """Οι υπενθυμίσεις του χρήστη: καθυστερημένες, σημερινές και των επόμενων ημερών."""
        with factory() as s:
            return _json(data.list_reminders(s, days))

    @wtool
    def add_reminder(text: str, when: str, repeat: str = "none", area: str | None = None,
                     notes: str | None = None) -> str:
        """Βάζει υπενθύμιση με ειδοποίηση στο κινητό. when: τοπική ώρα Ελλάδας, μορφή
        2026-12-08T10:00 (αν ο χρήστης δεν πει ώρα, 09:00). repeat: none, daily, weekdays,
        weekly, monthly, yearly. area (προαιρετικό): Διδασκαλία, Έρευνα, Μισθός, 
        ΙΕΚ, Online, Σπίτι, Προσωπικά. Πες στον χρήστη τι μπήκε και για πότε."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            return _json(data.add_reminder(s, text=text, when=when, repeat=repeat, area=area,
                                           notes=notes))

    @tool
    def mail_contacts() -> str:
        """Οι προσωπικές επαφές για email (όνομα, σχέση, contact_id) και αν το Gmail είναι
        ρυθμισμένο. Οι διευθύνσεις δεν εμφανίζονται."""
        with factory() as s:
            return _json(data.mail_contacts(s))

    @wtool
    def draft_email(subject: str, body: str, contact_id: int | None = None,
                    student_id: int | None = None, to_guardian: bool | None = None,
                    address: str | None = None, lesson_id: int | None = None,
                    send_now: bool = False, material_ids: list[int] | None = None,
                    attach_budget_month: str | None = None) -> str:
        """Ετοιμάζει email από το Gmail του χρήστη. Παραλήπτης: ΕΝΑ από contact_id (από
        mail_contacts), student_id (για ανήλικους πάει στον κηδεμόνα, to_guardian=true για
        κηδεμόνα και σε ενήλικα) ή address (μόνο διεύθυνση που έδωσε ο χρήστης). Η υπογραφή
        μπαίνει αυτόματα. Χωρίς send_now μένει για έγκριση και ο χρήστης παίρνει ειδοποίηση στο
        κινητό. send_now=true στέλνει αμέσως μόνο αν ο χρήστης το έχει επιτρέψει στις ρυθμίσεις.
        material_ids: αρχεία του Υλικού ως συνημμένα (βρες τα με find_materials, ή σώσε πρώτα
        νέο αρχείο με save_material και δώσε το id του). Έως 24 MB συνολικά.
        attach_budget_month (ΕΕΕΕ-ΜΜ): επισυνάπτει τον πίνακα οικονομικών του μήνα σε Excel
        (μόνο αν ο χρήστης επέτρεψε την πρόσβαση στα προσωπικά οικονομικά)."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            try:
                return _json(data.draft_email(
                s, settings, subject=subject, body=body, contact_id=contact_id,
                student_id=student_id, to_guardian=to_guardian, address=address,
                lesson_id=lesson_id, send_now=send_now, material_ids=material_ids,
                attach_budget_month=attach_budget_month))
            except PermissionError as exc:
                return str(exc)

    @wtool
    def save_lesson_note(lesson_id: int, topic: str | None = None, homework: str | None = None,
                         append: bool = True) -> str:
        """Γράφει σε μάθημα «τι κάναμε» (topic) και «εργασία για την επόμενη φορά» (homework).
        Με append=True προσθέτει στο υπάρχον κείμενο, με False το αντικαθιστά."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            return _json(data.save_lesson_note(s, lesson_id, topic, homework, append))

    @wtool
    def give_material(material_id: int, student_id: int | None = None,
                      group_id: int | None = None, lesson_id: int | None = None,
                      note: str | None = None, lesson_date: str | None = None) -> str:
        """Κουμπώνει υλικό που ήδη υπάρχει σε μαθητή ή τμήμα, αυτόματα στο σημερινό ή επόμενο
        μάθημα (ή σε μάθημα συγκεκριμένης μέρας με lesson_date ΕΕΕΕ-ΜΜ-ΗΗ)."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            return _json(data.give_material(
                s, material_id, student_id, group_id, lesson_id, note,
                _parse_date(lesson_date) if lesson_date else None))

    @wtool
    def add_exercises(exercises: list[ExerciseIn], source_material_id: int | None = None) -> str:
        """Σώζει ασκήσεις στην τράπεζα. Χρησιμοποίησέ το ΜΟΝΟ όταν ο χρήστης ζητά ρητά να μπουν
        στην τράπεζα. Κάθε άσκηση σε κατηγορία (subject) και θέμα (topic). Ίδια εκφώνηση δεν
        μπαίνει δύο φορές."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            return _json(data.add_exercises(s, [e.model_dump() for e in exercises],
                                            source_material_id))

    @wtool
    def build_test(exercise_ids: list[int], title: str, student_id: int | None = None,
                   group_id: int | None = None, intro: str | None = None,
                   with_solutions: bool = True, single_file: bool = True) -> str:
        """Φτιάχνει διαγώνισμα Word από ασκήσεις που ΥΠΑΡΧΟΥΝ ήδη στην τράπεζα, το σώζει στο
        Υλικό του μαθητή ή τμήματος και σημειώνει ότι οι ασκήσεις δόθηκαν. Με single_file
        (προεπιλογή) οι λύσεις μπαίνουν στο τέλος του ίδιου αρχείου."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            return _json(data.build_test(s, settings, exercise_ids, title, student_id,
                                         group_id, intro, with_solutions, single_file))

    @wtool
    def add_practice_score(student_id: int, goal: str, score_pct: int, source: str,
                           taken_on: str | None = None) -> str:
        """Καταχωρεί βαθμό test προετοιμασίας. goal: ο στόχος όπως λέγεται (π.χ. «PCAP»).
        score_pct: 0 έως 100. source: π.χ. «Udemy test 2». taken_on: ΕΕΕΕ-ΜΜ-ΗΗ (αλλιώς σήμερα)."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            return _json(data.add_practice_score(
                s, student_id, goal, score_pct, source,
                _parse_date(taken_on) if taken_on else None))

    @wtool
    def set_exam_date(student_id: int, goal: str, exam_date: str | None,
                      pass_pct: int | None = None) -> str:
        """Ορίζει ημερομηνία εξέτασης (ΕΕΕΕ-ΜΜ-ΗΗ, ή κενό για αφαίρεση) και βάση επιτυχίας."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            return _json(data.set_exam(s, student_id, goal,
                                       _parse_date(exam_date) if exam_date else None, pass_pct))

    @wtool
    def add_syllabus(group_id: int, lines: str) -> str:
        """Προσθέτει ενότητες ύλης σε τμήμα, μία ανά γραμμή. Προαιρετικά αριθμός εβδομάδας
        μπροστά και ημερομηνία στο τέλος, π.χ. «3. Λίστες και tuples | 12/01/2027»."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            return _json(data.add_syllabus(s, group_id, lines))

    @wtool
    def mark_syllabus_done(item_ids: list[int], lesson_id: int | None = None) -> str:
        """Σημειώνει ενότητες ύλης ως ολοκληρωμένες, προαιρετικά στο μάθημα που έγιναν."""
        if not _can_write():
            return NO_WRITE
        with factory() as s:
            return _json(data.syllabus_done(s, item_ids, lesson_id))

    return mcp


# ---------- Σελίδα έγκρισης ----------

PAGE = """<!doctype html><html lang="el"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>TeachOS</title>
<style>body{{font-family:system-ui,sans-serif;background:#f4f1ea;color:#1f2a27;display:flex;
justify-content:center;padding:40px 16px}}main{{background:#fff;border-radius:16px;padding:28px;
max-width:420px;width:100%;box-shadow:0 6px 24px rgba(0,0,0,.08)}}h1{{font-size:1.3rem;
margin:0 0 8px}}p,li{{line-height:1.5}}input{{width:100%;padding:12px;border:1px solid #ccc;
border-radius:10px;font-size:1rem;box-sizing:border-box}}button{{padding:12px 18px;border:0;
border-radius:10px;font-size:1rem;cursor:pointer;margin-top:12px}}.ok{{background:#2f6f5e;
color:#fff}}.no{{background:#e7e2d8}}.err{{color:#a33}}</style></head><body><main>{body}
</main></body></html>"""


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(PAGE.format(body=body), status_code=status,
                        headers={"X-Frame-Options": "DENY", "Cache-Control": "no-store",
                                 "Referrer-Policy": "no-referrer"})


def _form(req: str, client_name: str, error: str = "") -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return _page(f"""<h1>Σύνδεση του Claude με το TeachOS</h1>
<p>Η εφαρμογή <b>{html.escape(client_name)}</b> ζητά πρόσβαση για <b>ανάγνωση</b> σε:</p>
<ul><li>μαθητές (μόνο μικρό όνομα), στόχους, μαθήματα και σημειώσεις</li>
<li>υλικό και αρχεία</li><li>οικονομικά</li></ul>
<p>Δεν βλέπει επώνυμα, τηλέφωνα, email ή κηδεμόνες.</p>{err}
<form method="post" action="/claude/login"><input type="hidden" name="req" value="{html.escape(req)}">
<p><label style="display:flex;gap:8px;align-items:flex-start"><input type="checkbox"
name="write" value="1" checked style="width:auto;margin-top:4px"><span>Να μπορεί και να
<b>σώζει</b>: νέα αρχεία στο Υλικό, σημειώσεις μαθημάτων, αναθέσεις υλικού. Δεν σβήνει και
δεν αλλάζει ποτέ οικονομικά.</span></label></p>
<label>Κωδικός TeachOS<br><input type="password" name="password" autocomplete="current-password"
autofocus></label><button class="ok" name="action" value="approve">Έγκριση</button>
<button class="no" name="action" value="deny" formnovalidate>Άρνηση</button></form>""")


def _code_form(error: str = "", status: int = 200) -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return _page(f"""<h1>Λήψη υλικού</h1><p>Γράψε τον κωδικό που σου έδωσε το TeachOS.</p>{err}
<form method="get" action="/d"><input name="code" placeholder="π.χ. ABCD-2345" autocomplete="off"
autofocus><button class="ok" type="submit">Λήψη</button></form>""", status)


def build_public_app(settings: Settings, factory, public_url: str) -> Starlette:  # noqa: ANN001
    from urllib.parse import urlparse

    store = Store(settings.data_dir / "connector" / "state.json")
    mcp = build_mcp(settings, factory, public_url, store)
    provider: Provider = mcp.provider  # type: ignore[attr-defined]
    throttle = LoginThrottle()

    @mcp.custom_route("/claude/login", methods=["GET", "POST"])
    async def login(request: Request) -> Response:
        if request.method == "GET":
            req = request.query_params.get("req", "")
            p = provider.pending(req)
            if p is None:
                return _page("<h1>Η σύνδεση έληξε</h1><p>Ξεκίνα ξανά από το Claude.</p>", 400)
            return _form(req, p.client.client_name or "Claude")
        form = await request.form()
        req = str(form.get("req", ""))
        p = provider.pending(req)
        if p is None:
            return _page("<h1>Η σύνδεση έληξε</h1><p>Ξεκίνα ξανά από το Claude.</p>", 400)
        name = p.client.client_name or "Claude"
        log.info("Connector: αίτημα έγκρισης από %s", name)
        if form.get("action") == "deny":
            return RedirectResponse(provider.deny(req), status_code=302)
        if throttle.is_locked():
            return _form(req, name, f"Πολλές λάθος προσπάθειες. Δοκίμασε σε "
                                    f"{throttle.seconds_left() // 60 + 1} λεπτά.")
        with factory() as s:
            user = s.scalar(select(User).order_by(User.id))
        if user is None or not verify_password(user.password_hash, str(form.get("password", ""))):
            throttle.fail()
            log.warning("Connector: λάθος κωδικός από %s", request.client.host
                        if request.client else "?")
            return _form(req, name, "Λάθος κωδικός.")
        throttle.success()
        log.info("Connector: εγκρίθηκε σύνδεση για %s", name)
        return RedirectResponse(provider.approve(req, allow_write=form.get("write") == "1"),
                                status_code=302)

    link_throttle = LoginThrottle()

    def _serve_link(code: str) -> Response:
        from app.integrations.connector import links
        from app.modules.materials import service as mat
        from app.modules.materials.models import Material

        if link_throttle.is_locked():
            return _page("<h1>Πολλές λάθος προσπάθειες</h1><p>Δοκίμασε σε λίγα λεπτά.</p>", 429)
        link = links.resolve(settings.data_dir, code)
        if link is None:
            link_throttle.fail()
            return _code_form("Ο κωδικός δεν υπάρχει ή έληξε.", 404)
        link_throttle.success()
        with factory() as s:
            files = []
            for mid in link.material_ids:
                m = s.get(Material, mid)
                if m is not None and m.archived_at is None:
                    path = mat.material_path(settings, m)
                    if path.exists():
                        files.append((m.file_name, path))
        if not files:
            return _page("<h1>Τα αρχεία δεν βρέθηκαν</h1>", 404)
        headers = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}
        log.info("Λήψη με σύνδεσμο %s (%d αρχεία)", link.pretty, len(files))
        if len(files) == 1:
            from starlette.responses import FileResponse

            return FileResponse(files[0][1], filename=files[0][0], headers=headers)
        from urllib.parse import quote

        headers["Content-Disposition"] = (
            f"attachment; filename=\"teachos.zip\"; filename*=UTF-8''{quote('υλικό.zip')}")
        return Response(links.zip_files(files), media_type="application/zip", headers=headers)

    @mcp.custom_route("/d/{code}", methods=["GET"])
    async def download(request: Request) -> Response:
        return _serve_link(request.path_params["code"])

    @mcp.custom_route("/d", methods=["GET"])
    async def download_form(request: Request) -> Response:
        code = request.query_params.get("code", "").strip()
        return _serve_link(code) if code else _code_form()

    @mcp.custom_route("/", methods=["GET"])
    async def home(_request: Request) -> Response:
        return _code_form()

    host = urlparse(public_url).hostname or "localhost"
    return mcp.streamable_http_app(
        stateless_http=True, json_response=True, host="0.0.0.0",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[host, f"{host}:443", f"{host}:*", "localhost:*", "127.0.0.1:*"],
            allowed_origins=["https://claude.ai", "https://claude.com"]),
    )
