"""Βήμα 8: WireGuard και DuckDNS (χωρίς δίκτυο)."""

from __future__ import annotations

import base64
import io

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from app import cli
from app.integrations import remote
from app.modules.schedule import service as sch
from tests.test_schedule_web import memkeyring  # noqa: F401

TOKEN = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"


def _pub_from_priv(priv_b64):
    key = X25519PrivateKey.from_private_bytes(base64.b64decode(priv_b64))
    raw = key.public_key().public_bytes(serialization.Encoding.Raw,
                                        serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode()


def test_keys_and_configs(settings):
    priv, pub = remote.new_keypair()
    assert len(base64.b64decode(priv)) == 32 and _pub_from_priv(priv) == pub
    state = remote.init(settings, lan_ip="192.168.1.50", endpoint="My-Teachos.duckdns.org")
    phone = remote.add_peer(settings, "kinito")
    laptop = remote.add_peer(settings, "laptop")
    assert (phone.address, laptop.address) == ("10.77.0.2", "10.77.0.3")
    with pytest.raises(ValueError):
        remote.add_peer(settings, "kinito")
    with pytest.raises(ValueError):
        remote.add_peer(settings, "κινητό")
    state = remote.load_state(settings)
    server = remote.server_config(state)
    assert "ListenPort = 51820" in server and phone.public_key in server
    assert phone.private_key not in server  # ο server δεν ξέρει ιδιωτικά κλειδιά συσκευών
    client = remote.peer_config(state, phone)
    assert "Endpoint = my-teachos.duckdns.org:51820" in client
    assert "AllowedIPs = 10.77.0.1/32, 192.168.1.50/32" in client  # όχι όλο το internet
    assert state.server_public in client and "0.0.0.0/0" not in client
    assert "<svg" in remote.peer_qr_svg(state, phone)
    # επανεκτέλεση κρατά τα ίδια κλειδιά
    again = remote.init(settings, lan_ip="192.168.2.20", endpoint="my-teachos.duckdns.org")
    assert again.server_private == state.server_private and len(again.peers) == 2
    remote.remove_peer(settings, "laptop")
    assert laptop.public_key not in remote.server_config(remote.load_state(settings))
    conf = remote.state_path(settings).parent / "teachos.conf"
    assert conf.exists() and "[Interface]" in conf.read_text(encoding="utf-8")


def test_duckdns(factory, memkeyring):  # noqa: F811
    calls = []

    def ok_opener(url, timeout):
        calls.append(url)
        return io.BytesIO(b"OK\n46.177.174.226\n\nUPDATED")

    with pytest.raises(ValueError):
        remote.set_duck_token("not-a-token")
    assert not remote.run_ddns(factory, ok_opener)  # δεν έχει ρυθμιστεί
    remote.set_duck_token(TOKEN)
    with factory() as s:
        sch.set_setting(s, remote.DDNS_DOMAIN_KEY, remote.duck_subdomain("My-Teachos"))
        s.commit()
    assert remote.run_ddns(factory, ok_opener)
    assert "domains=my-teachos" in calls[0] and calls[0].startswith("https://")
    with factory() as s:
        assert sch.get_setting(s, remote.DDNS_IP_KEY) == "46.177.174.226"
    assert not remote.run_ddns(factory, lambda url, timeout: io.BytesIO(b"KO"))
    with factory() as s:
        err = sch.get_setting(s, remote.DDNS_ERROR_KEY)
    assert "KO" in err and TOKEN not in err


def test_remote_setup_cli(settings, initialized, memkeyring, monkeypatch):  # noqa: F811
    monkeypatch.setattr(remote, "duck_update", lambda sub, tok, opener=None: "OK\n1.2.3.4")
    rc = cli.main(["remote-setup", "--name", "my-teachos", "--lan-ip", "192.168.1.50",
                   "--token", TOKEN])
    assert rc == 0
    state = remote.load_state(settings)
    assert state.peers[0].name == "kinito"
    from app.core import tls
    info = tls.cert_info(tls.TlsPaths(settings.tls_dir))
    assert info.covers("10.77.0.1")
    names = {c.name: c for c in __import__("app.services", fromlist=["x"]).doctor(settings)}
    assert names["Πρόσβαση από παντού"].ok


def test_remote_page_local_only(logged_in, settings):
    remote.init(settings, lan_ip="192.168.1.50", endpoint="x.duckdns.org")
    remote.add_peer(settings, "kinito")
    page = logged_in.get("/remote").text  # ο TestClient μετράει ως τοπικός
    assert 'class="qr"' in page and "kinito" in page
    from fastapi.testclient import TestClient
    remote_client = TestClient(logged_in.app, client=("10.77.0.2", 50000))
    remote_client.cookies = logged_in.cookies
    page = remote_client.get("/remote").text
    assert 'class="qr"' not in page and "μόνο" in page


def test_remote_conf_download(logged_in, settings):
    remote.init(settings, lan_ip="192.168.1.50", endpoint="x.duckdns.org")
    remote.add_peer(settings, "laptop")
    r = logged_in.get("/remote/laptop.conf")
    assert r.status_code == 200 and "PrivateKey" in r.text
    assert logged_in.get("/remote/other.conf").status_code == 404
    from fastapi.testclient import TestClient
    far = TestClient(logged_in.app, client=("10.77.0.2", 50000))
    far.cookies = logged_in.cookies
    assert far.get("/remote/laptop.conf").status_code == 403
