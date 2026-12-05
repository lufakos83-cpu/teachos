"""Κανονικό πιστοποιητικό (Let's Encrypt) για τη δημόσια πόρτα του connector.

Η επαλήθευση γίνεται με DNS-01 μέσα από το DuckDNS (εγγραφή TXT), οπότε δεν
χρειάζεται ανοιχτή η θύρα 80. Το κλειδί του λογαριασμού ACME και του
πιστοποιητικού μένουν στον φάκελο δεδομένων (tls/public).
"""

from __future__ import annotations

import logging
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

log = logging.getLogger(__name__)

LETSENCRYPT = "https://acme-v02.api.letsencrypt.org/directory"
RENEW_BEFORE = timedelta(days=30)


@dataclass(frozen=True)
class PublicTls:
    base: Path

    @property
    def dir(self) -> Path:
        return self.base / "public"

    @property
    def account_key(self) -> Path:
        return self.dir / "account.key"

    @property
    def key(self) -> Path:
        return self.dir / "server.key"

    @property
    def cert(self) -> Path:
        return self.dir / "fullchain.pem"

    def ready(self) -> bool:
        return self.key.exists() and self.cert.exists()


def _load_or_create_key(path: Path) -> ec.EllipticCurvePrivateKey:
    if path.exists():
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        assert isinstance(key, ec.EllipticCurvePrivateKey)
        return key
    key = ec.generate_private_key(ec.SECP256R1())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                       serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    return key


def cert_expiry(paths: PublicTls) -> datetime | None:
    if not paths.cert.exists():
        return None
    cert = x509.load_pem_x509_certificate(paths.cert.read_bytes())
    return cert.not_valid_after_utc


def needs_renewal(paths: PublicTls, now: datetime | None = None) -> bool:
    exp = cert_expiry(paths)
    return exp is None or exp - (now or datetime.now(UTC)) < RENEW_BEFORE


TxtSetter = Callable[[str | None], None]


def duckdns_txt(subdomain: str, token: str, opener=urllib.request.urlopen) -> TxtSetter:  # noqa: ANN001
    """Επιστρέφει συνάρτηση που γράφει (ή σβήνει με None) την εγγραφή TXT στο DuckDNS."""

    def setter(value: str | None) -> None:
        params = {"domains": subdomain, "token": token, "verbose": "true"}
        if value is None:
            params.update(txt="removed", clear="true")
        else:
            params["txt"] = value
        q = urllib.parse.urlencode(params)
        with opener(f"https://www.duckdns.org/update?{q}", timeout=20) as resp:
            answer = resp.read().decode().strip()
        if not answer.startswith("OK"):
            raise RuntimeError("Το DuckDNS δεν δέχτηκε την εγγραφή TXT: έλεγξε το token")

    return setter


def issue(paths: PublicTls, domain: str, set_txt: TxtSetter, *,
          directory_url: str = LETSENCRYPT, verify_ssl: bool = True,
          propagation_wait: float = 60.0, timeout: float = 180.0,
          sleep: Callable[[float], None] = time.sleep) -> datetime:
    """Παίρνει (ή ανανεώνει) πιστοποιητικό για το domain. Επιστρέφει τη λήξη του."""
    import josepy as jose
    from acme import challenges, client, crypto_util, errors, messages

    account = _load_or_create_key(paths.account_key)
    jwk = jose.JWKEC(key=account)
    net = client.ClientNetwork(jwk, alg=jose.ES256, user_agent="TeachOS",
                               verify_ssl=verify_ssl)
    directory = client.ClientV2.get_directory(directory_url, net)
    acme = client.ClientV2(directory, net=net)
    try:
        acme.new_account(messages.NewRegistration.from_data(terms_of_service_agreed=True))
    except errors.ConflictError as exc:  # ο λογαριασμός υπάρχει ήδη για αυτό το κλειδί
        acme.net.account = messages.RegistrationResource(
            uri=exc.location, body=messages.Registration())

    key = ec.generate_private_key(ec.SECP256R1())
    key_pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    csr = crypto_util.make_csr(key_pem, [domain])
    order = acme.new_order(csr)

    pending = []
    for authz in order.authorizations:
        if authz.body.status == messages.STATUS_VALID:
            continue
        chall = next((c for c in authz.body.challenges
                      if isinstance(c.chall, challenges.DNS01)), None)
        if chall is None:
            raise RuntimeError("Η Let's Encrypt δεν πρότεινε επαλήθευση DNS")
        pending.append((chall, chall.chall.validation(jwk)))

    try:
        for _chall, value in pending:
            set_txt(value)
        if pending:
            sleep(propagation_wait)
        for chall, _value in pending:
            acme.answer_challenge(chall, chall.chall.response(jwk))
        deadline = datetime.now() + timedelta(seconds=timeout)  # noqa: DTZ005 (απαίτηση acme)
        order = acme.poll_and_finalize(order, deadline=deadline)
    finally:
        if pending:
            try:
                set_txt(None)
            except Exception:  # noqa: BLE001
                log.warning("Δεν σβήστηκε η εγγραφή TXT του DuckDNS")

    paths.dir.mkdir(parents=True, exist_ok=True)
    tmp_key, tmp_cert = paths.key.with_suffix(".tmp"), paths.cert.with_suffix(".tmp")
    tmp_key.write_bytes(key_pem)
    tmp_cert.write_text(order.fullchain_pem, encoding="ascii")
    tmp_key.replace(paths.key)
    tmp_cert.replace(paths.cert)
    exp = cert_expiry(paths)
    assert exp is not None
    return exp
