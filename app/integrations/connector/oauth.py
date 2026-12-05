"""Σύνδεση του Claude με OAuth: το Claude ζητά άδεια, ο χρήστης βάζει τον κωδικό του TeachOS.

Τα tokens αποθηκεύονται μόνο ως sha256 (ποτέ αυτούσια) στο data_dir/connector/state.json.
Εγγραφή επιτρέπεται μόνο σε εφαρμογές με επιστροφή σε claude.ai ή claude.com.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

SCOPE = "teachos.read"
SCOPE_WRITE = "teachos.write"
ALL_SCOPES = [SCOPE, SCOPE_WRITE]
ACCESS_TTL = 3600
REFRESH_TTL = 90 * 24 * 3600
CODE_TTL = 300
PENDING_TTL = 600
ALLOWED_REDIRECT_HOSTS = {"claude.ai", "claude.com"}


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def redirect_allowed(uri: str) -> bool:
    p = urlparse(uri)
    host = (p.hostname or "").lower()
    return p.scheme == "https" and (host in ALLOWED_REDIRECT_HOSTS or any(
        host.endswith("." + h) for h in ALLOWED_REDIRECT_HOSTS))


@dataclass
class Pending:
    client: OAuthClientInformationFull
    params: AuthorizationParams


class Store:
    """Μόνιμη αποθήκευση πελατών και tokens σε JSON, με κλείδωμα για τα threads."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._data = {"clients": {}, "access": {}, "refresh": {}, "codes": {}, "used": {}}
        self._mtime = 0.0
        self._reload()

    def _reload(self) -> None:
        """Ξαναδιαβάζει το αρχείο αν το άλλαξε άλλη διεργασία (π.χ. connector-revoke)."""
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return
        if mtime != self._mtime:
            data = {"clients": {}, "access": {}, "refresh": {}, "codes": {}, "used": {}}
            data.update(json.loads(self.path.read_text(encoding="utf-8")))
            self._data, self._mtime = data, mtime

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)
        self._mtime = self.path.stat().st_mtime

    def _purge(self) -> None:
        now = time.time()
        for kind in ("access", "refresh", "codes", "used"):
            self._data[kind] = {k: v for k, v in self._data[kind].items()
                                if not v.get("expires_at") or v["expires_at"] > now}

    def get_client(self, client_id: str) -> dict | None:
        self._reload()
        return self._data["clients"].get(client_id)

    def put_client(self, client_id: str, info: dict) -> None:
        with self._lock:
            self._reload()
            self._data["clients"][client_id] = info
            self._save()

    def get(self, kind: str, token: str) -> dict | None:
        self._reload()
        rec = self._data[kind].get(_h(token))
        if rec and rec.get("expires_at") and rec["expires_at"] < time.time():
            return None
        return rec

    def put(self, kind: str, token: str, rec: dict) -> None:
        with self._lock:
            self._reload()
            self._purge()
            self._data[kind][_h(token)] = rec
            self._save()

    def delete(self, kind: str, token: str) -> None:
        with self._lock:
            self._reload()
            self._data[kind].pop(_h(token), None)
            self._save()

    def revoke_client(self, client_id: str) -> None:
        with self._lock:
            self._reload()
            for kind in ("access", "refresh"):
                self._data[kind] = {k: v for k, v in self._data[kind].items()
                                    if v["client_id"] != client_id}
            self._save()

    def revoke_all(self) -> int:
        with self._lock:
            self._reload()
            n = len(self._data["refresh"])
            self._data = {"clients": {}, "access": {}, "refresh": {}, "codes": {}, "used": {}}
            self._save()
            return n

    def summary(self) -> dict:
        self._purge()
        return {"clients": len(self._data["clients"]), "sessions": len(self._data["refresh"])}


class Provider:
    """Υλοποίηση του OAuthAuthorizationServerProvider του MCP SDK.

    Τίποτα δεν κρατιέται μόνο στη μνήμη: το αίτημα έγκρισης ταξιδεύει υπογεγραμμένο μέσα στο
    URL και οι κωδικοί έγκρισης γράφονται στο αρχείο. Έτσι αντέχει επανεκκίνηση και
    δεύτερο αντίγραφο της εφαρμογής.
    """

    def __init__(self, store: Store, public_url: str, secret: str) -> None:
        from itsdangerous import URLSafeTimedSerializer

        self.store = store
        self.public_url = public_url.rstrip("/")
        self._signer = URLSafeTimedSerializer(secret, salt="teachos-connector-authorize")

    # --- πελάτες ---
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        info = self.store.get_client(client_id)
        return OAuthClientInformationFull.model_validate(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        if not uris or not all(redirect_allowed(u) for u in uris):
            raise RegistrationError("invalid_redirect_uri",
                                    "Επιτρέπεται μόνο σύνδεση από το Claude")
        self.store.put_client(client_info.client_id,
                              client_info.model_dump(mode="json", exclude_none=True))

    # --- έγκριση ---
    async def authorize(self, client: OAuthClientInformationFull,
                        params: AuthorizationParams) -> str:
        req = self._signer.dumps({"c": client.client_id, "p": params.model_dump(mode="json")})
        return f"{self.public_url}/claude/login?req={req}"

    def pending(self, req: str) -> Pending | None:
        from itsdangerous import BadData

        try:
            payload = self._signer.loads(req, max_age=PENDING_TTL)
        except BadData:
            return None
        if self.store.get("used", req) is not None:
            return None
        info = self.store.get_client(payload["c"])
        if info is None:
            return None
        return Pending(OAuthClientInformationFull.model_validate(info),
                       AuthorizationParams.model_validate(payload["p"]))

    def _consume(self, req: str) -> Pending:
        p = self.pending(req)
        if p is None:
            raise KeyError("Το αίτημα έγκρισης έληξε")
        self.store.put("used", req, {"client_id": p.client.client_id,
                                     "expires_at": time.time() + PENDING_TTL})
        return p

    def approve(self, req: str, allow_write: bool = False) -> str:
        """Μετά τον σωστό κωδικό: φτιάχνει authorization code, επιστρέφει πού να πάει ο browser."""
        p = self._consume(req)
        code = secrets.token_urlsafe(32)
        ac = AuthorizationCode(
            code=code, scopes=ALL_SCOPES if allow_write else [SCOPE], expires_at=time.time() + CODE_TTL,
            client_id=p.client.client_id, code_challenge=p.params.code_challenge,
            redirect_uri=p.params.redirect_uri,
            redirect_uri_provided_explicitly=p.params.redirect_uri_provided_explicitly,
            resource=p.params.resource, subject="owner")
        self.store.put("codes", code, ac.model_dump(mode="json", exclude={"code"}))
        return construct_redirect_uri(str(p.params.redirect_uri), code=code,
                                      state=p.params.state)

    def deny(self, req: str) -> str:
        p = self._consume(req)
        return construct_redirect_uri(str(p.params.redirect_uri), error="access_denied",
                                      state=p.params.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        rec = self.store.get("codes", authorization_code)
        if rec and rec["client_id"] == client.client_id:
            return AuthorizationCode(code=authorization_code, **rec)
        return None

    def _issue(self, client_id: str, resource: str | None, scopes: list[str]) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        now = int(time.time())
        base = {"client_id": client_id, "scopes": scopes, "resource": resource,
                "subject": "owner"}
        self.store.put("access", access, {**base, "expires_at": now + ACCESS_TTL})
        self.store.put("refresh", refresh, {**base, "expires_at": now + REFRESH_TTL})
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, scope=" ".join(scopes),
                          refresh_token=refresh)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        self.store.delete("codes", authorization_code.code)
        return self._issue(client.client_id, authorization_code.resource,
                           authorization_code.scopes)

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        rec = self.store.get("refresh", refresh_token)
        if rec is None or rec["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, **rec)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        self.store.delete("refresh", refresh_token.token)  # περιστροφή: το παλιό ακυρώνεται
        return self._issue(client.client_id, refresh_token.resource, refresh_token.scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        rec = self.store.get("access", token)
        return AccessToken(token=token, **rec) if rec else None

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.store.revoke_client(token.client_id)
