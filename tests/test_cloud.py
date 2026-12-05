"""Βήμα 18: μεταφορά στο cloud (πακέτο, αποθήκη κωδικών, 2FA, λειτουργία server)."""

from __future__ import annotations

import os
import stat

import keyring
import pytest

from app.config import Settings
from app.core import bundle, totp
from app.integrations import google
from tests.conftest import PASSWORD
from tests.test_schedule_web import memkeyring  # noqa: F401


def test_totp_known_vector():
    # RFC 6238, κλειδί "12345678901234567890" σε base32, χρόνος 59 -> 287082 (6 ψηφία)
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert totp.now_code(secret, at=59) == "287082"
    assert totp.verify(secret, "287 082", at=59)
    assert totp.verify(secret, "287082", at=59 + 30)  # ανοχή ενός βήματος
    assert not totp.verify(secret, "287082", at=59 + 120)
    assert not totp.verify(secret, "12", at=59)
    assert "otpauth://totp/TeachOS:kostas?secret=" in totp.uri(secret, "kostas")


def test_file_keyring(tmp_path, monkeypatch):
    from app.core.filekeyring import FileKeyring

    monkeypatch.setenv("TEACHOS_DATA_DIR", str(tmp_path))
    kr = FileKeyring()
    assert kr.get_password("TeachOS", "x") is None
    kr.set_password("TeachOS", "x", "μυστικό")
    assert kr.get_password("TeachOS", "x") == "μυστικό"
    mode = stat.S_IMODE(os.stat(tmp_path / ".secrets.json").st_mode)
    assert mode == 0o600
    kr.delete_password("TeachOS", "x")
    assert kr.get_password("TeachOS", "x") is None


def test_bundle_roundtrip(initialized, tmp_path, memkeyring):  # noqa: F811
    keyring.set_password(google.KEYRING_SERVICE, google.KEYRING_USER, '{"token": "t"}')
    keyring.set_password(google.KEYRING_SERVICE, "gmail-app-password", "abcdabcdabcdabcd")
    (initialized.files_dir / "sub").mkdir(parents=True, exist_ok=True)
    (initialized.files_dir / "sub" / "a.txt").write_text("γεια")
    (initialized.data_dir / "logs").mkdir(exist_ok=True)
    (initialized.data_dir / "logs" / "x.log").write_text("όχι")
    out = tmp_path / "m.teachos"
    with pytest.raises(bundle.BundleError):
        bundle.export_bundle(initialized, out, "short")
    info = bundle.export_bundle(initialized, out, "kodikos-paketou")
    assert info["secrets"] == 2 and out.exists()
    assert b"abcdabcdabcdabcd" not in out.read_bytes()  # κρυπτογραφημένο

    target = Settings(data_dir=tmp_path / "server")
    keyring.delete_password(google.KEYRING_SERVICE, "gmail-app-password")
    with pytest.raises(bundle.BundleError, match="Λάθος κωδικός"):
        bundle.import_bundle(target, out, "lathos-kodikos")
    res = bundle.import_bundle(target, out, "kodikos-paketou")
    assert res["secrets"] == 2
    assert (target.files_dir / "sub" / "a.txt").read_text() == "γεια"
    assert not (target.data_dir / "logs" / "x.log").exists()
    assert target.db_path.exists()
    assert keyring.get_password(google.KEYRING_SERVICE, "gmail-app-password") == \
        "abcdabcdabcdabcd"
    with pytest.raises(bundle.BundleError, match="--force"):
        bundle.import_bundle(target, out, "kodikos-paketou")
    bundle.import_bundle(target, out, "kodikos-paketou", force=True)


def test_two_factor_login(logged_in, initialized):
    client = logged_in
    page = client.get("/security")
    assert page.status_code == 200 and "<svg" in page.text
    secret = client.get("/security").text.split("<code>")[1].split("</code>")[0]
    client.post("/security/enable", data={"code": "000000"})
    assert "Ενεργοποίηση" in client.get("/security").text  # δεν ενεργοποιήθηκε
    client.post("/security/enable", data={"code": totp.now_code(secret)})
    assert "ενεργός" in client.get("/security").text

    client.post("/logout")
    client.cookies.clear()
    r = client.post("/login", data={"username": "kostas", "password": PASSWORD},
                    follow_redirects=False)
    assert r.headers["location"] == "/login/code"
    assert client.get("/", follow_redirects=False).status_code == 303  # όχι ακόμη μέσα
    bad = client.post("/login/code", data={"code": "123456"})
    assert bad.status_code == 401
    ok = client.post("/login/code", data={"code": totp.now_code(secret), "remember": "1"},
                     follow_redirects=False)
    assert ok.status_code == 303 and "teachos_trusted" in ok.headers.get("set-cookie", "")
    assert client.get("/", follow_redirects=False).status_code == 200

    client.post("/logout")  # η «θυμημένη» συσκευή μπαίνει χωρίς κωδικό
    r = client.post("/login", data={"username": "kostas", "password": PASSWORD},
                    follow_redirects=False)
    assert r.headers["location"] == "/"

    client.post("/security/disable", data={"code": totp.now_code(secret)})
    assert "Ενεργοποίηση" in client.get("/security").text


def test_server_mode_settings(monkeypatch):
    from app.config import load_settings

    monkeypatch.setenv("TEACHOS_SERVER", "1")
    assert load_settings().server_mode
    monkeypatch.delenv("TEACHOS_SERVER")
    assert not load_settings().server_mode
