"""Απομακρυσμένη πρόσβαση: WireGuard και DuckDNS.

Σχεδιασμός:
- Ο υπολογιστής του σπιτιού είναι ο «server» του WireGuard (10.77.0.1).
- Κάθε συσκευή (κινητό, laptop) παίρνει δικό της κλειδί και διεύθυνση 10.77.0.x.
- Μέσα από το τούνελ οι συσκευές φτάνουν ΜΟΝΟ στον υπολογιστή (10.77.0.1 και τη
  διεύθυνσή του στο σπίτι). Η υπόλοιπη κίνηση του κινητού πηγαίνει κανονικά στο
  internet, όχι μέσω του σπιτιού.
- Το TeachOS δεν ανοίγει ποτέ στο internet. Ο router προωθεί μόνο UDP 51820,
  όπου απαντά μόνο όποιος έχει σωστό κλειδί.
- Το DuckDNS δίνει σταθερό όνομα στη δημόσια διεύθυνση που αλλάζει.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import os
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import keyring
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from app.config import Settings
from app.integrations import google

log = logging.getLogger("teachos.remote")

NETWORK = ipaddress.ip_network("10.77.0.0/24")
SERVER_IP = "10.77.0.1"
PORT = 51820
DUCK_TOKEN_USER = "duckdns-token"
TUNNEL_NAME = "teachos"
_NAME_RE = re.compile(r"^[a-z0-9-]{1,30}$")


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def new_keypair() -> tuple[str, str]:
    key = X25519PrivateKey.generate()
    priv = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())
    pub = key.public_key().public_bytes(serialization.Encoding.Raw,
                                        serialization.PublicFormat.Raw)
    return _b64(priv), _b64(pub)


@dataclass
class Peer:
    name: str
    address: str
    private_key: str
    public_key: str
    preshared_key: str


@dataclass
class WgState:
    server_private: str
    server_public: str
    lan_ip: str
    endpoint: str  # π.χ. my-teachos.duckdns.org
    peers: list[Peer]

    def to_json(self) -> str:
        return json.dumps({**self.__dict__, "peers": [p.__dict__ for p in self.peers]},
                          ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, text: str) -> WgState:
        data = json.loads(text)
        data["peers"] = [Peer(**p) for p in data["peers"]]
        return cls(**data)


def state_path(settings: Settings) -> Path:
    return settings.data_dir / "wireguard" / "state.json"


def load_state(settings: Settings) -> WgState | None:
    p = state_path(settings)
    return WgState.from_json(p.read_text(encoding="utf-8")) if p.exists() else None


def _save(settings: Settings, state: WgState) -> None:
    p = state_path(settings)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".part")
    tmp.write_text(state.to_json(), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)
    (p.parent / f"{TUNNEL_NAME}.conf").write_text(server_config(state), encoding="utf-8")


def init(settings: Settings, *, lan_ip: str, endpoint: str) -> WgState:
    """Δημιουργεί τα κλειδιά του server. Αν υπάρχουν ήδη, κρατά τα κλειδιά."""
    ipaddress.ip_address(lan_ip)
    endpoint = endpoint.strip().lower()
    if not re.match(r"^[a-z0-9.-]+$", endpoint):
        raise ValueError("Μη έγκυρο όνομα (π.χ. my-teachos.duckdns.org)")
    state = load_state(settings)
    if state is None:
        priv, pub = new_keypair()
        state = WgState(priv, pub, lan_ip, endpoint, [])
    else:
        state.lan_ip, state.endpoint = lan_ip, endpoint
    _save(settings, state)
    return state


def add_peer(settings: Settings, name: str) -> Peer:
    state = load_state(settings)
    if state is None:
        raise ValueError("Τρέξε πρώτα: uv run teachos remote-setup")
    name = name.strip().lower()
    if not _NAME_RE.match(name):
        raise ValueError("Όνομα συσκευής με λατινικά, αριθμούς και παύλες, π.χ. kinito")
    if any(p.name == name for p in state.peers):
        raise ValueError(f"Υπάρχει ήδη συσκευή «{name}»")
    used = {SERVER_IP, *(p.address for p in state.peers)}
    address = next(str(h) for h in NETWORK.hosts() if str(h) not in used)
    priv, pub = new_keypair()
    peer = Peer(name, address, priv, pub, _b64(os.urandom(32)))
    state.peers.append(peer)
    _save(settings, state)
    return peer


def remove_peer(settings: Settings, name: str) -> None:
    state = load_state(settings)
    if state is None or not any(p.name == name for p in state.peers):
        raise ValueError(f"Δεν υπάρχει συσκευή «{name}»")
    state.peers = [p for p in state.peers if p.name != name]
    _save(settings, state)


def server_config(state: WgState) -> str:
    lines = ["# TeachOS: τούνελ του υπολογιστή. Εισαγωγή στο WireGuard για Windows.",
             "[Interface]", f"PrivateKey = {state.server_private}", f"ListenPort = {PORT}",
             f"Address = {SERVER_IP}/24", ""]
    for p in state.peers:
        lines += [f"# {p.name}", "[Peer]", f"PublicKey = {p.public_key}",
                  f"PresharedKey = {p.preshared_key}", f"AllowedIPs = {p.address}/32", ""]
    return "\n".join(lines)


def peer_config(state: WgState, peer: Peer) -> str:
    return "\n".join([
        "[Interface]", f"PrivateKey = {peer.private_key}", f"Address = {peer.address}/32", "",
        "[Peer]", f"PublicKey = {state.server_public}", f"PresharedKey = {peer.preshared_key}",
        f"Endpoint = {state.endpoint}:{PORT}",
        f"AllowedIPs = {SERVER_IP}/32, {state.lan_ip}/32",
        "PersistentKeepalive = 25", ""])


def peer_qr_svg(state: WgState, peer: Peer) -> str:
    import segno

    return segno.make(peer_config(state, peer), error="m").svg_inline(scale=5, border=2)


# ---------- DuckDNS ----------

DDNS_DOMAIN_KEY = "ddns.domain"
DDNS_LAST_KEY = "ddns.last_update"
DDNS_IP_KEY = "ddns.last_ip"
DDNS_ERROR_KEY = "ddns.last_error"


def set_duck_token(token: str) -> None:
    token = token.strip()
    if not re.match(r"^[0-9a-f-]{36}$", token):
        raise ValueError("Το token του DuckDNS έχει μορφή 8-4-4-4-12 χαρακτήρες")
    keyring.set_password(google.KEYRING_SERVICE, DUCK_TOKEN_USER, token)


def get_duck_token() -> str | None:
    try:
        return keyring.get_password(google.KEYRING_SERVICE, DUCK_TOKEN_USER)
    except Exception:  # noqa: BLE001
        return None


def duck_subdomain(domain: str) -> str:
    domain = domain.strip().lower().removesuffix(".duckdns.org")
    if not _NAME_RE.match(domain):
        raise ValueError("Το όνομα DuckDNS έχει λατινικά, αριθμούς και παύλες")
    return domain


def duck_update(subdomain: str, token: str, opener=urllib.request.urlopen) -> str:  # noqa: ANN001
    """Ενημερώνει το DuckDNS. Επιστρέφει την απάντηση της υπηρεσίας (OK/KO)."""
    q = urllib.parse.urlencode({"domains": subdomain, "token": token, "verbose": "true"})
    with opener(f"https://www.duckdns.org/update?{q}", timeout=20) as resp:
        return resp.read().decode().strip()


def run_ddns(factory, opener=urllib.request.urlopen) -> bool:  # noqa: ANN001
    from app.modules.schedule import service as sch

    with factory() as s:
        domain = sch.get_setting(s, DDNS_DOMAIN_KEY)
        token = get_duck_token()
        if not domain or not token:
            return False
        try:
            answer = duck_update(domain, token, opener)
            lines = answer.splitlines()
            if not lines or lines[0] != "OK":
                raise RuntimeError("Το DuckDNS απάντησε KO: έλεγξε όνομα και token")
            ip = lines[1] if len(lines) > 1 else ""
            sch.set_setting(s, DDNS_LAST_KEY, datetime.now(UTC).isoformat())
            sch.set_setting(s, DDNS_IP_KEY, ip)
            sch.set_setting(s, DDNS_ERROR_KEY, None)
            s.commit()
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("DuckDNS: %s", exc)
            sch.set_setting(s, DDNS_ERROR_KEY, str(exc).replace(token, "***"))
            s.commit()
            return False
