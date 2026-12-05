"""HTTPS στο σπίτι, χωρίς υπηρεσίες τρίτων.

Η εφαρμογή φτιάχνει τη δική της αρχή πιστοποίησης (CA) και ένα πιστοποιητικό για
τη διεύθυνση του υπολογιστή στο τοπικό δίκτυο. Η CA εγκαθίσταται μία φορά στο
κινητό, ώστε ο Chrome να εμπιστεύεται τη σύνδεση και να επιτρέπει την εγκατάσταση
της εφαρμογής (PWA).

Για ασφάλεια η CA έχει **περιορισμό ονομάτων**: μπορεί να υπογράψει μόνο ιδιωτικές
διευθύνσεις (192.168.x.x, 10.x.x.x, 172.16-31.x.x), localhost και ονόματα .local /
.lan / .home.arpa. Ακόμα κι αν κάποιος έπαιρνε το κλειδί της, δεν θα μπορούσε να
πλαστογραφήσει π.χ. το google.com ή την τράπεζά σου στο κινητό σου.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CA_DAYS = 3650
CERT_DAYS = 825
PRIVATE_NETS = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8"]
PRIVATE_DNS = ["localhost", ".local", ".lan", ".home.arpa"]


@dataclass
class TlsPaths:
    dir: Path

    @property
    def ca_cert(self) -> Path:
        return self.dir / "teachos-ca.crt"

    @property
    def ca_key(self) -> Path:
        return self.dir / "teachos-ca.key"

    @property
    def cert(self) -> Path:
        return self.dir / "server.crt"

    @property
    def key(self) -> Path:
        return self.dir / "server.key"

    def ready(self) -> bool:
        return self.cert.exists() and self.key.exists() and self.ca_cert.exists()


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(data)
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)


def _key_pem(key) -> bytes:  # noqa: ANN001
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def ensure_ca(paths: TlsPaths, now: datetime | None = None) -> x509.Certificate:
    """Δημιουργεί την CA μόνο αν δεν υπάρχει. Έτσι το κινητό δεν χρειάζεται ξανά εγκατάσταση."""
    if paths.ca_cert.exists() and paths.ca_key.exists():
        return x509.load_pem_x509_certificate(paths.ca_cert.read_bytes())
    now = now or datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TeachOS τοπική CA"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "TeachOS")])
    constraints = x509.NameConstraints(
        permitted_subtrees=[x509.IPAddress(ipaddress.ip_network(n)) for n in PRIVATE_NETS]
        + [x509.DNSName(d.lstrip(".")) for d in PRIVATE_DNS],
        excluded_subtrees=None)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=CA_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True,
                                         crl_sign=True, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, encipher_only=False,
                                         decipher_only=False), critical=True)
            .add_extension(constraints, critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                           critical=False)
            .sign(key, hashes.SHA256()))
    _write_private(paths.ca_key, _key_pem(key))
    paths.ca_cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert


def issue_server_cert(paths: TlsPaths, ips: list[str], names: list[str],
                      now: datetime | None = None) -> x509.Certificate:
    ca_cert = ensure_ca(paths, now)
    ca_key = serialization.load_pem_private_key(paths.ca_key.read_bytes(), password=None)
    now = now or datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    sans: list[x509.GeneralName] = [x509.DNSName(n) for n in dict.fromkeys(names) if n]
    sans += [x509.IPAddress(ipaddress.ip_address(ip))
             for ip in dict.fromkeys([*ips, "127.0.0.1"])]
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TeachOS")]))
            .issuer_name(ca_cert.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=CERT_DAYS))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                           critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    _write_private(paths.key, _key_pem(key))
    paths.cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM)
                           + ca_cert.public_bytes(serialization.Encoding.PEM))
    return cert


def local_ips() -> list[str]:
    """Οι ιδιωτικές IPv4 διευθύνσεις του υπολογιστή (Ethernet/Wi-Fi)."""
    found: set[str] = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # δεν στέλνει τίποτα, βρίσκει την κύρια διεπαφή
            found.add(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    allowed = [ipaddress.ip_network(n) for n in PRIVATE_NETS[:-1]]  # χωρίς 127/8
    return sorted(ip for ip in found
                  if any(ipaddress.ip_address(ip) in net for net in allowed))


def hostnames() -> list[str]:
    """Μόνο ονόματα που επιτρέπει ο περιορισμός της CA (όχι σκέτο όνομα υπολογιστή)."""
    host = socket.gethostname().lower().split(".")[0]
    return ["localhost", f"{host}.local"] if host else ["localhost"]


@dataclass
class CertInfo:
    ips: list[str]
    names: list[str]
    expires: datetime

    def covers(self, ip: str) -> bool:
        return ip in self.ips

    @property
    def days_left(self) -> int:
        return (self.expires - datetime.now(UTC)).days


def cert_info(paths: TlsPaths) -> CertInfo | None:
    if not paths.cert.exists():
        return None
    cert = x509.load_pem_x509_certificate(paths.cert.read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return CertInfo(ips=[str(x) for x in san.get_values_for_type(x509.IPAddress)],
                    names=san.get_values_for_type(x509.DNSName),
                    expires=cert.not_valid_after_utc)


def ca_der(paths: TlsPaths) -> bytes:
    cert = x509.load_pem_x509_certificate(paths.ca_cert.read_bytes())
    return cert.public_bytes(serialization.Encoding.DER)


def ca_fingerprint(paths: TlsPaths) -> str:
    cert = x509.load_pem_x509_certificate(paths.ca_cert.read_bytes())
    fp = cert.fingerprint(hashes.SHA256()).hex().upper()
    return ":".join(fp[i:i + 2] for i in range(0, 16, 2))  # τα πρώτα 8 bytes, για έλεγχο
