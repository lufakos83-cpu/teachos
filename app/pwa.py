"""Εγκατάσταση ως εφαρμογή στο κινητό (PWA) και HTTPS στο τοπικό δίκτυο.

Ο service worker ΔΕΝ αποθηκεύει σελίδες με προσωπικά δεδομένα. Κρατάει μόνο τα
στατικά αρχεία (στυλ, εικονίδια) και μια σελίδα «χωρίς σύνδεση».
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.core import tls
from app.web import current_user, render, templates

router = APIRouter()

SW_TEMPLATE = """const CACHE = "teachos-static-__V__";
const PRECACHE = ["/offline", "/static/icons/icon-192.png", "/static/app.css?v=__V__"];
self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(PRECACHE)));
  self.skipWaiting();
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((keys) =>
    Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))));
  self.clients.claim();
});
self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/static/")) {
    e.respondWith(caches.open(CACHE).then(async (c) => {
      const hit = await c.match(req);
      const net = fetch(req).then((r) => { if (r.ok) c.put(req, r.clone()); return r; })
        .catch(() => hit);
      return hit || net;
    }));
    return;
  }
  // Σελίδες: πάντα από το δίκτυο, ποτέ από cache (προσωπικά δεδομένα).
  if (req.mode === "navigate") {
    e.respondWith(fetch(req).catch(() => caches.match("/offline")));
  }
});
self.addEventListener("push", (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = { body: e.data && e.data.text() }; }
  const acts = d.actions || [];
  e.waitUntil(self.registration.showNotification(d.title || "TeachOS", {
    body: d.body || "", tag: d.tag, data: { url: d.url || "/", actions: acts },
    actions: acts.map((a) => ({ action: a.action, title: a.title })),
    requireInteraction: acts.length > 0,
    icon: "/static/icons/icon-192.png", badge: "/static/icons/icon-192.png",
  }));
});
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const data = e.notification.data || {};
  const act = (data.actions || []).find((a) => a.action === e.action);
  if (act) {  // κουμπί της ειδοποίησης (π.χ. «Έγινε»): χωρίς να ανοίξει η εφαρμογή
    e.waitUntil(fetch(act.url, { method: "POST", credentials: "same-origin",
                                 headers: { "X-TeachOS-Action": "1" } }));
    return;
  }
  const url = data.url || "/";
  e.waitUntil(clients.matchAll({ type: "window", includeUncontrolled: true }).then((list) => {
    for (const c of list) { if ("focus" in c) { c.navigate(url); return c.focus(); } }
    return clients.openWindow(url);
  }));
});
"""


@router.get("/manifest.webmanifest")
def manifest() -> Response:
    data = {
        "name": "TeachOS", "short_name": "TeachOS", "lang": "el", "dir": "ltr",
        "description": "Μαθήματα, πρόγραμμα, οικονομικά και υλικό",
        "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#f4f5f2", "theme_color": "#2f6f5e",
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "/static/icons/maskable-512.png", "sizes": "512x512", "type": "image/png",
             "purpose": "maskable"},
        ],
        "shortcuts": [
            {"name": "Εβδομάδα", "url": "/week"},
            {"name": "Οικονομικά", "url": "/finance"},
            {"name": "Υλικό", "url": "/materials"},
        ],
    }
    return JSONResponse(data, media_type="application/manifest+json")


@router.get("/sw.js")
def service_worker() -> Response:
    version = templates.env.globals["asset_version"]
    return Response(SW_TEMPLATE.replace("__V__", version), media_type="text/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@router.get("/offline", response_class=HTMLResponse)
def offline(request: Request):
    return render(request, "offline.html", {})


@router.get("/ca.crt")
def ca_certificate(request: Request) -> Response:
    paths = tls.TlsPaths(request.app.state.settings.tls_dir)
    if not paths.ca_cert.exists():
        raise HTTPException(404, "Δεν έχει ρυθμιστεί HTTPS (uv run teachos https-setup)")
    return Response(tls.ca_der(paths), media_type="application/x-x509-ca-cert",
                    headers={"Content-Disposition": 'attachment; filename="teachos-ca.crt"'})


@router.get("/install", response_class=HTMLResponse)
def install(request: Request):
    settings = request.app.state.settings
    paths = tls.TlsPaths(settings.tls_dir)
    info = tls.cert_info(paths)
    host = (request.url.hostname or "").strip("[]")
    secure = request.url.scheme == "https"
    https_url = f"https://{host}:{settings.https_port}/" if info else None
    return render(request, "install.html", {
        "ready": info is not None, "secure": secure, "https_url": https_url,
        "fingerprint": tls.ca_fingerprint(paths) if paths.ca_cert.exists() else None})


@router.get("/remote", response_class=HTMLResponse)
def remote_page(request: Request, _u=Depends(current_user)):  # noqa: ANN001, B008
    from app.integrations import remote

    settings = request.app.state.settings
    state = remote.load_state(settings)
    local = _is_local(request)
    peers = []
    if state and local:
        peers = [{"peer": p, "svg": remote.peer_qr_svg(state, p)} for p in state.peers]
    return render(request, "remote.html", {"state": state, "local": local, "peers": peers,
                                           "https_port": settings.https_port})


def _is_local(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "testclient")


@router.get("/remote/{name}.conf")
def remote_conf(request: Request, name: str, _u=Depends(current_user)):  # noqa: ANN001, B008
    from app.integrations import remote

    if not _is_local(request):
        raise HTTPException(403, "Μόνο από τον υπολογιστή του σπιτιού")
    state = remote.load_state(request.app.state.settings)
    peer = next((p for p in (state.peers if state else []) if p.name == name), None)
    if peer is None:
        raise HTTPException(404, "Δεν βρέθηκε η συσκευή")
    return Response(remote.peer_config(state, peer), media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="teachos-{name}.conf"'})



@router.get("/theme/{name}")
def set_theme(name: str, back: str = "/"):
    from fastapi.responses import RedirectResponse

    from app.web import THEMES

    target = back if back.startswith("/") and not back.startswith("//") else "/"
    resp = RedirectResponse(target, status_code=303)
    if name in THEMES:
        resp.set_cookie("theme", name, max_age=5 * 365 * 24 * 3600, samesite="strict",
                        httponly=True)
    return resp
