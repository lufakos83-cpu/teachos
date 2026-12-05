"""Connector για το Claude: δεδομένα, απόρρητο, OAuth, MCP."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from app.integrations import acme_cert
from app.integrations.connector import data
from app.integrations.connector.oauth import redirect_allowed
from app.integrations.connector.server import build_public_app
from app.modules.directory.models import Guardian, Student
from app.modules.directory.service import add_goal
from app.modules.materials import service as mat
from app.modules.schedule import service as sch
from tests.conftest import PASSWORD
from tests.test_schedule import NOW, _lesson, cal, db  # noqa: F401
from tests.test_schedule_web import memkeyring, synced  # noqa: F401

URL = "https://my-teachos.duckdns.org"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"


def _prepare(db, settings):  # noqa: F811
    sch.complete_past_lessons(db, NOW)
    iek = _lesson(db, "iek")
    sch.save_note(db, iek.id, "Λίστες και slicing", "Ασκήσεις 1 έως 4")
    ef = _lesson(db, "ef")
    st = db.get(Student, ef.student_id)
    st.last_name, st.phone, st.email = "Παπαδοπούλου", "6912345678", "ef@example.com"
    db.add(Guardian(student_id=st.id, full_name="Μαρία Κηδεμόνα", phone="6999999999"))
    add_goal(db, st.id, "Πανελλαδικές", "preparing")
    m = mat.add_material(db, settings, data=b"def f(x):\n    return x * 2\n",
                         file_name="sunartiseis.py", kind="exercises", tags="συναρτήσεις")
    mat.link_material(db, m.material.id, lesson_id=ef.id)
    db.commit()
    return st, iek, m.material


def test_data_privacy_and_content(db, cal, settings):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    st, iek, m = _prepare(db, settings)
    everything = json.dumps([
        data.find_students(db), data.student_overview(db, st.id, now=NOW),
        data.group_overview(db, iek.class_group_id, now=NOW), data.list_groups(db),
        data.find_materials(db), data.finance_overview(db, now=NOW),
        data.lessons(db, NOW.date(), NOW.date())], ensure_ascii=False, default=str)
    for secret in ("Παπαδοπούλου", "6912345678", "ef@example.com", "Κηδεμόνα", "6999999999"):
        assert secret not in everything
    ov = data.student_overview(db, st.id, now=NOW)
    assert ov["όνομα"] == "Δανάη" and ov["στόχοι"][0]["στόχος"] == "Πανελλαδικές"
    assert ov["υλικό"][0]["τίτλος"] == "sunartiseis" and "οικονομικά" in ov["μαθήματα"][0]
    g = data.group_overview(db, iek.class_group_id, now=NOW)
    assert g["πρόσφατα_μαθήματα"][0]["τι_κάναμε"] == "Λίστες και slicing"
    assert [x["id"] for x in data.find_materials(db, "ΣΥΝΑΡΤΗΣΕΙΣ")] == [m.id]
    assert data.find_materials(db, student_id=st.id)[0]["δόθηκε"][0]["σε"] == "Δανάη"
    assert "return x * 2" in data.read_material(db, settings, m.id).text
    assert data.find_students(db, "δαναη")[0]["id"] == st.id


def test_read_material_formats(db, settings):  # noqa: F811
    import docx

    buf = io.BytesIO()
    d = docx.Document()
    d.add_paragraph("Άσκηση 1: γράψε συνάρτηση")
    d.save(buf)
    m = mat.add_material(db, settings, data=buf.getvalue(), file_name="ask.docx").material
    assert "γράψε συνάρτηση" in data.read_material(db, settings, m.id).text
    png = mat.add_material(db, settings, data=b"\x89PNG\r\n\x1a\nxx", file_name="a.png").material
    fc = data.read_material(db, settings, png.id)
    assert fc.image and fc.image_mime == "image/png"


def test_redirect_allowlist():
    assert redirect_allowed(CALLBACK) and redirect_allowed("https://claude.com/x")
    assert not redirect_allowed("https://evil.com/cb")
    assert not redirect_allowed("http://claude.ai/cb")
    assert not redirect_allowed("https://claude.ai.evil.com/cb")


def _pkce():
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.decode().rstrip("=")


def _mcp(c, token, method, params=None, rid=1):
    r = c.post("/mcp", headers={"Authorization": f"Bearer {token}",
                                "Accept": "application/json, text/event-stream",
                                "MCP-Protocol-Version": "2025-06-18"},
               json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
    return r


def test_oauth_and_mcp_flow(db, cal, settings, factory):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    st, _iek, m = _prepare(db, settings)
    app = build_public_app(settings, factory, URL)
    with TestClient(app, base_url=URL) as c:
        assert c.get("/.well-known/oauth-authorization-server").json()["issuer"].startswith(URL)
        assert c.post("/mcp", json={}).status_code == 401
        # μόνο το Claude μπορεί να εγγραφεί
        bad = c.post("/register", json={"redirect_uris": ["https://evil.com/cb"],
                                        "client_name": "x"})
        assert bad.status_code == 400
        reg = c.post("/register", json={"redirect_uris": [CALLBACK], "client_name": "Claude",
                                        "token_endpoint_auth_method": "none"})
        assert reg.status_code == 201, reg.text
        client_id = reg.json()["client_id"]
        verifier, challenge = _pkce()
        r = c.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "st1",
            "scope": "teachos.read"}, follow_redirects=False)
        assert r.status_code == 302, r.text
        req = parse_qs(urlparse(r.headers["location"]).query)["req"][0]
        # δεύτερο αντίγραφο της εφαρμογής (ή επανεκκίνηση) δεν χαλάει την έγκριση
        other = TestClient(build_public_app(settings, factory, URL), base_url=URL)
        page = other.get("/claude/login", params={"req": req})
        assert "ανάγνωση" in page.text and "σώζει" in page.text
        assert "ανάγνωση" in page.text and "σώζει" in page.text
        assert c.get("/claude/login", params={"req": req + "x"}).status_code == 400
        wrong = c.post("/claude/login", data={"req": req, "password": "lathos", "action": "approve"})
        assert "Λάθος κωδικός" in wrong.text
        ok = other.post("/claude/login", data={"req": req, "password": PASSWORD, "action": "approve"},
                        follow_redirects=False)
        assert ok.status_code == 302 and ok.headers["location"].startswith(CALLBACK)
        q = parse_qs(urlparse(ok.headers["location"]).query)
        assert q["state"] == ["st1"]
        # ο ίδιος κωδικός έγκρισης δεν ξαναχρησιμοποιείται
        assert c.post("/claude/login", data={"req": req, "password": PASSWORD,
                                      "action": "approve"}).status_code == 400
        tok = c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                                     "redirect_uri": CALLBACK, "client_id": client_id,
                                     "code_verifier": verifier})
        assert tok.status_code == 200, tok.text
        access = tok.json()["access_token"]
        refresh = tok.json()["refresh_token"]

        init = _mcp(c, access, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"}})
        assert init.status_code == 200, init.text
        tools = _mcp(c, access, "tools/list", rid=2).json()["result"]["tools"]
        names = {t["name"] for t in tools}
        assert {"find_students", "student_overview", "read_material",
                "finance_overview"} <= names
        ro = {t["name"] for t in tools if t["annotations"]["readOnlyHint"]}
        assert {"save_material", "save_lesson_note", "give_material", "add_exercises",
                "build_test", "add_practice_score", "set_exam_date", "add_syllabus",
                "mark_syllabus_done", "draft_email", "add_reminder"} == names - ro
        # χωρίς άδεια γραφής (το τσεκάρισμα δεν στάλθηκε) τα εργαλεία γραφής αρνούνται
        res = _mcp(c, access, "tools/call", {"name": "save_material", "arguments": {
            "title": "x", "content": "y", "file_name": "x.md"}}, rid=9)
        assert "Δεν υπάρχει άδεια γραφής" in res.json()["result"]["content"][0]["text"]
        res = _mcp(c, access, "tools/call", {"name": "student_overview",
                                             "arguments": {"student_id": st.id}}, rid=3)
        text = res.json()["result"]["content"][0]["text"]
        assert "Δανάη" in text and "Παπαδοπούλου" not in text
        res = _mcp(c, access, "tools/call", {"name": "read_material",
                                             "arguments": {"material_id": m.id}}, rid=4)
        assert "return x * 2" in res.json()["result"]["content"][0]["text"]

        # ανανέωση: το παλιό refresh token δεν ξαναδουλεύει
        new = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh,
                                     "client_id": client_id})
        assert new.status_code == 200, new.text
        again = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh,
                                       "client_id": client_id})
        assert again.status_code == 400
        # η κύρια εφαρμογή δεν είναι προσβάσιμη από εδώ
        assert c.get("/students").status_code == 404
        assert c.get("/finance").status_code == 404

    # τα tokens επιβιώνουν επανεκκίνηση και δεν αποθηκεύονται αυτούσια
    raw = (settings.data_dir / "connector" / "state.json").read_text(encoding="utf-8")
    assert new.json()["access_token"] not in raw
    app2 = build_public_app(settings, factory, URL)
    with TestClient(app2, base_url=URL) as c2:
        r = _mcp(c2, new.json()["access_token"], "tools/list")
        assert r.status_code == 200


def test_deny_redirects_with_error(db, settings, factory):  # noqa: F811
    app = build_public_app(settings, factory, URL)
    with TestClient(app, base_url=URL) as c:
        client_id = c.post("/register", json={"redirect_uris": [CALLBACK],
                                              "token_endpoint_auth_method": "none"}).json()[
            "client_id"]
        _v, challenge = _pkce()
        r = c.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"},
            follow_redirects=False)
        req = parse_qs(urlparse(r.headers["location"]).query)["req"][0]
        d = c.post("/claude/login", data={"req": req, "action": "deny"}, follow_redirects=False)
        assert "error=access_denied" in d.headers["location"]


def test_duckdns_txt_and_renewal(tmp_path):
    calls = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(url, timeout):
        calls.append(parse_qs(urlparse(url).query))
        return Resp(b"OK")

    setter = acme_cert.duckdns_txt("my-teachos", "tok", opener)
    setter("abc")
    setter(None)
    assert calls[0]["txt"] == ["abc"] and calls[1]["clear"] == ["true"]
    paths = acme_cert.PublicTls(tmp_path)
    assert acme_cert.needs_renewal(paths)


def test_cli_and_doctor_without_setup(initialized, capsys):
    from app import cli, services

    assert cli.main(["connector-status"]) == 0
    assert "δεν είναι ενεργός" in capsys.readouterr().out
    assert cli.main(["connector-setup"]) == 1  # χωρίς remote-setup
    checks = {c.name: c for c in services.doctor(initialized)}
    assert checks["Connector για το Claude"].ok
    assert cli.main(["connector-revoke"]) == 0


def test_enable_with_fake_issuer(initialized, factory, monkeypatch):
    from app.integrations import remote
    from app.integrations.connector import manage
    from app.modules.schedule import service as sch

    with factory() as s:
        sch.set_setting(s, remote.DDNS_DOMAIN_KEY, "my-teachos")
        s.commit()
    monkeypatch.setattr(remote, "get_duck_token", lambda: "t" * 36)
    seen = {}

    def fake_issue(paths, domain, set_txt, **kw):
        seen["domain"] = domain
        from datetime import UTC, datetime, timedelta
        return datetime.now(UTC) + timedelta(days=90)

    monkeypatch.setattr(acme_cert, "issue", fake_issue)
    reloaded = []
    manage.on_renew(lambda: reloaded.append(1))
    url, _exp = manage.enable(initialized, factory)
    assert url == URL and seen["domain"] == "my-teachos.duckdns.org" and reloaded
    assert manage.public_url(factory) == URL
    manage._reloaders.clear()
    manage.disable(factory)
    assert manage.public_url(factory) is None


def test_write_functions(db, cal, settings):  # noqa: F811
    import docx

    from app.core.models import AuditLog

    sch.sync(db, cal, now=NOW)
    st, iek, _m = _prepare(db, settings)
    md = "# Ασκήσεις SELECT\n\n1. Βρες **όλους** τους πελάτες\n\n```sql\nSELECT * FROM x;\n```\n" \
         "\n| Α | Β |\n|---|---|\n| 1 | 2 |\n"
    out = data.save_material(db, settings, title="SELECT 1", content=md,
                             file_name="select1.docx", kind="exercises", student_id=st.id,
                             tags="sql, select")
    assert out["δόθηκε_σε"] == "Δανάη" and out["αρχείο"] == "select1.docx"
    text = data.read_material(db, settings, out["id"]).text
    assert "Ασκήσεις SELECT" in text and "SELECT * FROM x;" in text and "1 | 2" in text
    d = docx.Document(mat.material_path(settings, db.get(mat.Material, out["id"])))
    assert any(r.bold for p in d.paragraphs for r in p.runs)
    py = data.save_material(db, settings, title="Λύσεις", content="print(1)\n",
                            file_name="lyseis.py", kind="solutions", group_id=iek.class_group_id)
    assert "ΙΕΚ" in py["δόθηκε_σε"] or "·" in py["δόθηκε_σε"]
    import pytest

    with pytest.raises(ValueError):
        data.save_material(db, settings, title="x", content="y", file_name="x.exe")
    # σημειώσεις: προσθήκη και αντικατάσταση
    n = data.save_lesson_note(db, iek.id, homework="Ασκήσεις 5 έως 8")
    assert n["τι_κάναμε"] == "Λίστες και slicing"
    assert n["εργασία_επόμενη_φορά"] == "Ασκήσεις 1 έως 4\nΑσκήσεις 5 έως 8"
    n = data.save_lesson_note(db, iek.id, topic="Tuples", append=False)
    assert n["τι_κάναμε"] == "Tuples"
    g = data.give_material(db, py["id"], lesson_id=_lesson(db, "ef").id)
    assert g["δόθηκε_σε"] == "Δανάη"
    actors = {a.actor for a in db.query(AuditLog).filter(AuditLog.actor == "agent")}
    assert actors == {"agent"}


def test_write_over_mcp(db, cal, settings, factory):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    st, _iek, _m = _prepare(db, settings)
    app = build_public_app(settings, factory, URL)
    with TestClient(app, base_url=URL) as c:
        client_id = c.post("/register", json={"redirect_uris": [CALLBACK],
                                              "token_endpoint_auth_method": "none"}).json()[
            "client_id"]
        verifier, challenge = _pkce()
        r = c.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"},
            follow_redirects=False)
        req = parse_qs(urlparse(r.headers["location"]).query)["req"][0]
        ok = c.post("/claude/login", data={"req": req, "password": PASSWORD, "action": "approve",
                                    "write": "1"}, follow_redirects=False)
        code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
        tok = c.post("/token", data={"grant_type": "authorization_code", "code": code,
                                     "redirect_uri": CALLBACK, "client_id": client_id,
                                     "code_verifier": verifier}).json()
        assert "teachos.write" in tok["scope"]
        res = _mcp(c, tok["access_token"], "tools/call", {"name": "save_material", "arguments": {
            "title": "Ερωτήματα", "content": "SELECT 1;", "file_name": "q.sql",
            "student_id": st.id}})
        body = res.json()["result"]["content"][0]["text"]
        assert '"δόθηκε_σε": "Δανάη"' in body
        ref = c.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                     "refresh_token": tok["refresh_token"]}).json()
        assert "teachos.write" in ref["scope"]


def test_attach_to_lesson(db, cal, settings):  # noqa: F811
    from datetime import date, timedelta

    sch.sync(db, cal, now=NOW)
    ef = _lesson(db, "ef")  # Δευτέρα 30/11 17:00
    gi = _lesson(db, "gi")  # Τρίτη 1/12 18:00
    assert data.pick_lesson(db, ef.student_id, None, now=NOW).id == ef.id
    later = NOW + timedelta(days=1)  # Τρίτη: σήμερα δεν έχει, πάει στο επόμενο
    nxt = data.pick_lesson(db, ef.student_id, None, now=later)
    assert nxt is None or nxt.student_id == ef.student_id
    assert data.pick_lesson(db, gi.student_id, None, day=date(2026, 12, 1)).id == gi.id
    assert data.pick_lesson(db, gi.student_id, None, day=date(2026, 12, 3)) is None
    out = data.save_material(db, settings, title="Φυλλάδιο", content="# Α\nκείμενο",
                             file_name="f.docx", student_id=gi.student_id,
                             lesson_date=date(2026, 12, 1))
    assert out["κούμπωσε_στο_μάθημα"]["lesson_id"] == gi.id
    from app.modules.materials import service as mat2

    assert [ln.material_id for ln in mat2.links_for_lesson(db, gi.id)] == [out["id"]]
    import pytest

    with pytest.raises(data.NotFound):
        data.save_material(db, settings, title="Χ", content="χ", file_name="x.md",
                           student_id=gi.student_id, lesson_date=date(2026, 12, 3))
    g = data.give_material(db, out["id"], lesson_id=ef.id)
    assert g["κούμπωσε_στο_μάθημα"]["lesson_id"] == ef.id


def test_download_links(db, cal, settings, factory, monkeypatch):  # noqa: F811
    import time as _t
    import zipfile

    from app.integrations.connector import links

    sch.sync(db, cal, now=NOW)
    _st, _iek, m = _prepare(db, settings)
    m2 = mat.add_material(db, settings, data=b"second", file_name="sunartiseis.py").material
    db.commit()
    one = links.create(settings.data_dir, [m.id])
    both = links.create(settings.data_dir, [m.id, m2.id])
    assert len(one.code) == 8 and links.resolve(settings.data_dir, one.pretty.lower())
    app = build_public_app(settings, factory, URL)
    with TestClient(app, base_url=URL) as c:
        r = c.get(f"/d/{one.pretty}")
        assert r.status_code == 200 and b"return x * 2" in r.content
        assert "sunartiseis.py" in r.headers["content-disposition"]
        z = c.get("/d", params={"code": both.code})
        names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
        assert sorted(names) == ["sunartiseis (2).py", "sunartiseis.py"]
        assert c.get("/d/AAAA-AAAA").status_code == 404
        assert "κωδικό" in c.get("/").text
        # μετά από πολλές λάθος προσπάθειες κλειδώνει
        for _ in range(5):
            c.get("/d/ZZZZ-ZZZZ")
        assert c.get(f"/d/{one.pretty}").status_code == 429
    # λήξη
    real = _t.time
    monkeypatch.setattr(links.time, "time", lambda: real() + 3 * 3600)
    assert links.resolve(settings.data_dir, one.code) is None


def test_download_link_tool_and_share_page(synced):  # noqa: F811
    client, factory, _cal = synced
    from app.integrations.connector.manage import PUBLIC_URL_KEY
    from app.modules.schedule.models import Lesson

    with factory() as s:
        lesson = s.query(Lesson).first()
        sch.set_setting(s, PUBLIC_URL_KEY, URL)
        s.commit()
    settings = client.app.state.settings
    with factory() as s:
        m = mat.add_material(s, settings, data=b"abc", file_name="a.txt").material
        mat.link_material(s, m.id, lesson_id=lesson.id)
        s.commit()
        mid = m.id
    page = client.post("/materials/share", data={"lesson_id": str(lesson.id)})
    assert page.status_code == 200 and "/d/" in page.text and "a.txt" in page.text
    page = client.post("/materials/share", data={"ids": str(mid)})
    assert "my-teachos.duckdns.org/d" in page.text
    assert "Λήψη σε άλλον υπολογιστή" in client.get(f"/lessons/{lesson.id}").text
