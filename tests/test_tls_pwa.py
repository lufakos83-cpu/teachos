"""Βήμα 7: HTTPS στο τοπικό δίκτυο και εγκατάσταση ως εφαρμογή."""

from __future__ import annotations

import ipaddress
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError

from app.core import tls


def _verify(paths, host):
    ca = x509.load_pem_x509_certificate(paths.ca_cert.read_bytes())
    chain = x509.load_pem_x509_certificates(paths.cert.read_bytes())
    try:
        subject = x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        subject = x509.DNSName(host)
    verifier = PolicyBuilder().store(Store([ca])).build_server_verifier(subject)
    return verifier.verify(chain[0], chain[1:])


def test_ca_and_server_cert(tmp_path):
    paths = tls.TlsPaths(tmp_path / "tls")
    tls.issue_server_cert(paths, ["192.168.1.50"], ["localhost", "desk.local"])
    assert paths.ready()
    assert _verify(paths, "192.168.1.50")
    assert _verify(paths, "desk.local")
    with pytest.raises(VerificationError):
        _verify(paths, "192.168.2.9")  # άλλη διεύθυνση
    info = tls.cert_info(paths)
    assert info.covers("192.168.1.50") and info.days_left > 700
    # η CA μένει ίδια σε νέα έκδοση πιστοποιητικού (το κινητό δεν ξαναθέλει εγκατάσταση)
    fp = tls.ca_fingerprint(paths)
    tls.issue_server_cert(paths, ["192.168.2.20"], ["localhost"])
    assert tls.ca_fingerprint(paths) == fp and _verify(paths, "192.168.2.20")


def test_name_constraints_block_public_names(tmp_path):
    paths = tls.TlsPaths(tmp_path / "tls")
    tls.ensure_ca(paths)
    ca = x509.load_pem_x509_certificate(paths.ca_cert.read_bytes())
    nc = ca.extensions.get_extension_for_class(x509.NameConstraints)
    assert nc.critical
    # Πλαστό πιστοποιητικό για google.com υπογεγραμμένο από τη CA: απορρίπτεται.
    ca_key = serialization.load_pem_private_key(paths.ca_key.read_bytes(), None)
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    fake = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "g")]))
            .issuer_name(ca.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=30))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("google.com")]), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                ca_key.public_key()), False)
            .sign(ca_key, hashes.SHA256()))
    verifier = PolicyBuilder().store(Store([ca])).build_server_verifier(
        x509.DNSName("google.com"))
    with pytest.raises(VerificationError):
        verifier.verify(fake, [])


def test_hostnames_allowed_by_constraints():
    assert all(h == "localhost" or h.endswith(".local") for h in tls.hostnames())


def test_pwa_public_endpoints(client, settings):
    m = client.get("/manifest.webmanifest")
    assert m.status_code == 200 and m.json()["display"] == "standalone"
    sw = client.get("/sw.js")
    assert sw.headers["content-type"].startswith("text/javascript")
    assert "caches.match(\"/offline\")" in sw.text and "no-cache" in sw.headers["cache-control"]
    assert client.get("/offline").status_code == 200
    assert client.get("/ca.crt").status_code == 404
    assert "https-setup" in client.get("/install").text
    tls.issue_server_cert(tls.TlsPaths(settings.tls_dir), ["192.168.1.50"], ["localhost"])
    ca = client.get("/ca.crt")
    assert ca.status_code == 200 and x509.load_der_x509_certificate(ca.content)
    page = client.get("/install").text
    assert "teachos-ca.crt" in page and ":8443" in page


def test_doctor_https(settings):
    from app import services
    names = {c.name: c for c in services.doctor(settings)}
    assert names["HTTPS για το κινητό"].ok


def test_theme_switch(logged_in):
    r = logged_in.get("/theme/night?back=/", follow_redirects=False)
    assert r.status_code == 303 and "theme=night" in r.headers["set-cookie"]
    assert 'data-theme="night"' in logged_in.get("/").text
    from types import SimpleNamespace

    from app.web import current_theme

    assert current_theme(SimpleNamespace(cookies={"theme": "bogus"})) == "vivid"
    assert logged_in.get("/theme/x?back=//evil.com", follow_redirects=False).headers["location"] == "/"
