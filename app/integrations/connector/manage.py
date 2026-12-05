"""Ενεργοποίηση, ανανέωση πιστοποιητικού και κατάσταση του connector."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from app.config import Settings
from app.integrations import acme_cert, remote

log = logging.getLogger(__name__)

PUBLIC_URL_KEY = "connector.public_url"
ERROR_KEY = "connector.last_error"
RENEWED_KEY = "connector.renewed_at"

# Ο server της δημόσιας θύρας γράφεται εδώ για να φορτώσει το νέο πιστοποιητικό χωρίς restart.
_reloaders: list[Callable[[], None]] = []


def on_renew(func: Callable[[], None]) -> None:
    _reloaders.append(func)


def paths(settings: Settings) -> acme_cert.PublicTls:
    return acme_cert.PublicTls(settings.tls_dir)


def public_url(factory) -> str | None:  # noqa: ANN001
    from app.modules.schedule import service as sch

    with factory() as s:
        return sch.get_setting(s, PUBLIC_URL_KEY)


def _domain_and_token(factory) -> tuple[str, str]:  # noqa: ANN001
    from app.modules.schedule import service as sch

    with factory() as s:
        sub = sch.get_setting(s, remote.DDNS_DOMAIN_KEY)
    token = remote.get_duck_token()
    if not sub or not token:
        raise RuntimeError("Πρώτα χρειάζεται το remote-setup (όνομα και token DuckDNS)")
    return sub, token


def issue_certificate(settings: Settings, factory, **kwargs) -> datetime:  # noqa: ANN001, ANN003
    sub, token = _domain_and_token(factory)
    exp = acme_cert.issue(paths(settings), f"{sub}.duckdns.org",
                          acme_cert.duckdns_txt(sub, token), **kwargs)
    _record(factory, error=None)
    for reload in _reloaders:
        try:
            reload()
        except Exception:  # noqa: BLE001
            log.exception("Δεν φορτώθηκε το νέο πιστοποιητικό")
    return exp


def enable(settings: Settings, factory, **kwargs) -> tuple[str, datetime]:  # noqa: ANN001, ANN003
    sub, _ = _domain_and_token(factory)
    exp = issue_certificate(settings, factory, **kwargs)
    url = f"https://{sub}.duckdns.org"
    from app.modules.schedule import service as sch

    with factory() as s:
        sch.set_setting(s, PUBLIC_URL_KEY, url)
        s.commit()
    return url, exp


def disable(factory) -> None:  # noqa: ANN001
    from app.modules.schedule import service as sch

    with factory() as s:
        sch.set_setting(s, PUBLIC_URL_KEY, None)
        s.commit()


def _record(factory, error: str | None) -> None:  # noqa: ANN001
    from app.modules.schedule import service as sch

    with factory() as s:
        sch.set_setting(s, ERROR_KEY, error)
        if error is None:
            sch.set_setting(s, RENEWED_KEY, datetime.now(UTC).isoformat())
        s.commit()


def renew_if_needed(settings: Settings, factory) -> bool:  # noqa: ANN001
    """Καλείται κάθε μέρα. Ανανεώνει όταν μένουν λιγότερες από 30 μέρες."""
    if not public_url(factory) or not acme_cert.needs_renewal(paths(settings)):
        return False
    try:
        issue_certificate(settings, factory)
        log.info("Το πιστοποιητικό του connector ανανεώθηκε")
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("Ανανέωση πιστοποιητικού connector: %s", exc)
        _record(factory, str(exc))
        return False


def status(settings: Settings, factory) -> dict:  # noqa: ANN001
    from app.integrations.connector.oauth import Store
    from app.modules.schedule import service as sch

    with factory() as s:
        err = sch.get_setting(s, ERROR_KEY)
    store = Store(settings.data_dir / "connector" / "state.json")
    return {"url": public_url(factory), "expires": acme_cert.cert_expiry(paths(settings)),
            "error": err, **store.summary()}


def revoke_all(settings: Settings) -> int:
    from app.integrations.connector import links
    from app.integrations.connector.oauth import Store

    links.revoke_all(settings.data_dir)  # και οι σύνδεσμοι λήψης παύουν να ισχύουν
    return Store(settings.data_dir / "connector" / "state.json").revoke_all()
