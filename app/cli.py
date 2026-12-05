"""Γραμμή εντολών: `uv run teachos <εντολή>`.

Εντολές: init, migrate, run, backup, backups, restore, doctor.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from app import services
from app.config import Settings, load_settings
from app.core.backup import BackupError, list_backups, restore_backup
from app.db import make_engine, make_session_factory
from app.migrate import current_revision, head_revision, upgrade


def _factory(settings: Settings):
    return make_session_factory(make_engine(settings.db_path))


def cmd_migrate(settings: Settings) -> int:
    settings.ensure_dirs()
    cur, head = current_revision(settings.db_path), head_revision(settings.db_path)
    if cur == head:
        print(f"Η βάση είναι ενημερωμένη ({cur}).")
        return 0
    if settings.db_path.exists() and cur is not None:
        info = services.run_backup(settings, _factory(settings), kind="pre-migrate")
        print(f"Backup πριν το migration: {info.path.name}")
    upgrade(settings.db_path)
    print(f"Migration ολοκληρώθηκε: {cur} -> {head}")
    return 0


def cmd_init(settings: Settings, username: str, password: str | None) -> int:
    cmd_migrate(settings)
    factory = _factory(settings)
    with factory() as session:
        if services.admin_exists(session):
            print("Ο λογαριασμός διαχειριστή υπάρχει ήδη. Τίποτα δεν άλλαξε.")
            return 0
        if password is None:
            password = getpass.getpass("Νέος κωδικός (τουλάχιστον 10 χαρακτήρες): ")
            if password != getpass.getpass("Επανάληψη κωδικού: "):
                print("Οι κωδικοί δεν ταιριάζουν.", file=sys.stderr)
                return 1
        try:
            services.create_admin(session, username, password)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        session.commit()
    info = services.run_backup(settings, factory, kind="manual")
    print(f"Έτοιμο. Πρώτο backup: {info.path.name}")
    print(f"Δεδομένα στο: {settings.data_dir}")
    return 0


def cmd_reset_password(settings: Settings, password: str | None) -> int:
    if password is None:
        password = getpass.getpass("Νέος κωδικός (τουλάχιστον 10 χαρακτήρες): ")
        if password != getpass.getpass("Επανάληψη κωδικού: "):
            print("Οι κωδικοί δεν ταιριάζουν.", file=sys.stderr)
            return 1
    with _factory(settings)() as session:
        try:
            user = services.reset_password(session, password)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        session.commit()
    print(f"Ο κωδικός του χρήστη «{user.username}» άλλαξε.")
    return 0


def cmd_setup(settings: Settings, path: str) -> int:
    from pathlib import Path

    from app.setup_data import load_setup_file

    file = Path(path)
    if not file.exists():
        print(f"Δεν βρέθηκε το αρχείο {file}", file=sys.stderr)
        return 1
    factory = _factory(settings)
    info = services.run_backup(settings, factory, kind="manual")
    print(f"Backup πριν τη ρύθμιση: {info.path.name}")
    with factory() as session:
        report = load_setup_file(session, file)
        session.commit()
    for item in report.created:
        print(f"+ {item}")
    for item in report.existing:
        print(f"= {item} (υπήρχε ήδη)")
    print("Η ρύθμιση ολοκληρώθηκε.")
    return 0


def cmd_backup(settings: Settings) -> int:
    try:
        info = services.run_backup(settings, _factory(settings), kind="manual")
    except BackupError as exc:
        print(f"Το backup απέτυχε: {exc}", file=sys.stderr)
        return 1
    print(f"{info.status.upper()}: {info.path.name} ({info.size_bytes} bytes)")
    if info.message:
        print(info.message)
    return 0 if info.status == "ok" else 2


def cmd_backups(settings: Settings) -> int:
    items = list_backups(settings.backup_dir)
    if not items:
        print("Δεν υπάρχουν backups.")
        return 0
    for b in items:
        rows = sum(b.row_counts.values())
        print(f"{b.created_at:%Y-%m-%d %H:%M} UTC  {b.status:8} {rows:7} εγγραφές  {b.path.name}")
    return 0


def cmd_restore(settings: Settings, name: str | None, yes: bool) -> int:
    items = list_backups(settings.backup_dir)
    if not items:
        print("Δεν υπάρχουν backups.", file=sys.stderr)
        return 1
    if name is None:
        cmd_backups(settings)
        print("\nΔώσε το όνομα αρχείου: teachos restore <όνομα>")
        return 0
    match = next((b for b in items if b.path.name == name), None)
    if match is None:
        print(f"Δεν βρέθηκε το {name}", file=sys.stderr)
        return 1
    if not yes:
        answer = input(f"Επαναφορά από {name}; Σταμάτησε πρώτα την εφαρμογή. [ναι/όχι] ")
        if answer.strip().lower() not in {"ναι", "ναί", "yes", "y", "ν"}:
            print("Ακυρώθηκε.")
            return 0
    try:
        previous = restore_backup(match, settings.db_path)
    except BackupError as exc:
        print(f"Η επαναφορά απέτυχε, η βάση δεν άλλαξε: {exc}", file=sys.stderr)
        return 1
    print("Η επαναφορά ολοκληρώθηκε.")
    if previous:
        print(f"Η προηγούμενη βάση φυλάχτηκε ως: {previous.name}")
    return 0


def cmd_doctor(settings: Settings) -> int:
    checks = services.doctor(settings)
    for c in checks:
        print(f"[{'OK ' if c.ok else '!! '}] {c.name}: {c.detail}")
    all_ok = all(c.ok for c in checks)
    print("\nΕντάξει." if all_ok else "\nΥπάρχουν θέματα που θέλουν προσοχή.")
    return 0 if all_ok else 1


def cmd_google_connect(settings: Settings, path: str | None) -> int:
    from pathlib import Path

    from app.integrations import google

    file = Path(path) if path else None
    if file is not None and not file.exists():
        print(f"Δεν βρέθηκε το αρχείο {file}", file=sys.stderr)
        return 1
    if file is None and google.stored_client_config() is None:
        print("Την πρώτη φορά χρειάζεται το αρχείο client:\n"
              "  uv run teachos google-connect <αρχείο client_secret...json>", file=sys.stderr)
        return 1
    print("Ανοίγει ο browser. Διάλεξε τον λογαριασμό σου και πάτα «Συνέχεια».")
    try:
        google.connect(file)
    except Exception as exc:  # noqa: BLE001
        print(f"Η σύνδεση απέτυχε: {exc}", file=sys.stderr)
        return 1
    print("Η σύνδεση αποθηκεύτηκε στο Windows Credential Manager.")
    print("Μπορείς πλέον να διαγράψεις το αρχείο client από τις Λήψεις.\n")
    return cmd_google_calendars(settings)


def cmd_google_calendars(settings: Settings) -> int:
    from app.integrations import google
    from app.modules.schedule import service as sch

    try:
        calendars = google.list_calendars()
    except Exception as exc:  # noqa: BLE001
        print(google.friendly_error(exc), file=sys.stderr)
        return 1
    with _factory(settings)() as session:
        current = sch.get_setting(session, sch.CALENDAR_ID_KEY, "primary")
    print("Ημερολόγια του λογαριασμού:")
    for c in calendars:
        mark = "*" if c["id"] == current or (current == "primary" and c["primary"]) else " "
        print(f" {mark} {c['summary']}\n     id: {c['id']}")
    print("\n* = αυτό διαβάζει η εφαρμογή. Για αλλαγή: uv run teachos google-use <id>")
    return 0


def cmd_google_use(settings: Settings, calendar_id: str) -> int:
    from app.modules.schedule import service as sch

    with _factory(settings)() as session:
        sch.set_setting(session, sch.CALENDAR_ID_KEY, calendar_id)
        session.commit()
    print(f"Η εφαρμογή θα διαβάζει το ημερολόγιο: {calendar_id}")
    return 0


def cmd_google_disconnect() -> int:
    from app.integrations import google

    google.disconnect()
    print("Η σύνδεση με τη Google αφαιρέθηκε από αυτόν τον υπολογιστή.")
    print("Για πλήρη ανάκληση: myaccount.google.com/permissions")
    return 0


def cmd_sync(settings: Settings, date_from: str | None, date_to: str | None) -> int:
    from datetime import date, timedelta

    from app.integrations import google
    from app.modules.schedule import service as sch

    kw = {}
    if date_from:
        kw["start"], _ = sch.local_day_bounds(date.fromisoformat(date_from))
    if date_to:
        kw["end"], _ = sch.local_day_bounds(date.fromisoformat(date_to) + timedelta(days=1))
    report = google.run_sync(_factory(settings), **kw)
    if report is None:
        with _factory(settings)() as session:
            print(sch.get_setting(session, sch.LAST_ERROR_KEY, "Ο συγχρονισμός δεν έτρεξε."),
                  file=sys.stderr)
        return 1
    print(f"Συγχρονισμός: {report.text()}")
    for title in sorted(report.unmatched_titles):
        print(f"  ? άγνωστος τίτλος: {title}")
    return 0


def cmd_drive_setup(settings: Settings, passphrase: str | None) -> int:
    import getpass

    from app.core.crypto import MIN_PASSPHRASE, CryptoError
    from app.integrations import drive_backup, google

    if not google.has_scope(drive_backup.DRIVE_SCOPE):
        print("Η σύνδεση με τη Google δεν έχει άδεια για το Drive.\n"
              "Τρέξε πρώτα: uv run teachos google-connect", file=sys.stderr)
        return 1
    if passphrase is None:
        print("Διάλεξε κωδικό για την κρυπτογράφηση των backup στο Drive.")
        print(f"Τουλάχιστον {MIN_PASSPHRASE} χαρακτήρες. ΓΡΑΨΕ ΤΟΝ ΣΕ ΧΑΡΤΙ και φύλαξέ τον:")
        print("χωρίς αυτόν, τα backup του Drive δεν ανοίγουν, ούτε από εσένα.\n")
        passphrase = getpass.getpass("Κωδικός backup: ")
        if getpass.getpass("Ξανά τον ίδιο: ") != passphrase:
            print("Οι δύο κωδικοί δεν ταιριάζουν.", file=sys.stderr)
            return 1
    try:
        drive_backup.set_passphrase(passphrase)
    except CryptoError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        drive_backup.setup(_factory(settings))
    except Exception as exc:  # noqa: BLE001
        print(google.friendly_error(exc), file=sys.stderr)
        return 1
    print(f"Ο φάκελος «{drive_backup.FOLDER_NAME}» είναι έτοιμος στο Drive.")
    return cmd_drive_backup(settings, force=True)


def cmd_drive_backup(settings: Settings, force: bool = False) -> int:
    from app.integrations import drive_backup
    from app.modules.schedule import service as sch

    factory = _factory(settings)
    result = drive_backup.upload_latest(settings, factory, force=force)
    if result is None:
        with factory() as s:
            print("Το ανέβασμα απέτυχε: " + (sch.get_setting(s, drive_backup.LAST_ERROR_KEY)
                                             or "άγνωστο σφάλμα"), file=sys.stderr)
        return 1
    files = drive_backup.upload_files(settings, factory)
    if files and (files.uploaded or files.failed):
        print(f"Αρχεία υλικού: ανέβηκαν {files.uploaded}"
              + (f", απέτυχαν {files.failed}" if files.failed else ""))
    if result.skipped:
        print(f"Το πιο πρόσφατο backup ({result.name}) είναι ήδη στο Drive.")
    else:
        print(f"Ανέβηκε κρυπτογραφημένο: {result.name}")
        if result.removed:
            print(f"Σβήστηκαν {result.removed} παλιά αντίγραφα από το Drive (κανόνας διατήρησης).")
    return 0


def cmd_drive_list(settings: Settings) -> int:
    from app.integrations import drive_backup, google

    try:
        files = drive_backup.list_remote(_factory(settings))
    except Exception as exc:  # noqa: BLE001
        print(google.friendly_error(exc), file=sys.stderr)
        return 1
    if not files:
        print("Δεν υπάρχουν backup στο Drive.")
    for f in files:
        size = int(f.get("size", 0)) / 1024
        print(f"  {f['name']}  ({size:,.0f} KB, {f['createdTime'][:16].replace('T', ' ')} UTC)")
    return 0


def cmd_drive_download(settings: Settings, name: str) -> int:
    import getpass

    from app.integrations import drive_backup

    passphrase = drive_backup.get_passphrase() or getpass.getpass("Κωδικός backup: ")
    try:
        path = drive_backup.download(settings, _factory(settings), name, passphrase)
    except Exception as exc:  # noqa: BLE001
        print(f"Δεν κατέβηκε: {exc}", file=sys.stderr)
        return 1
    print(f"Κατέβηκε και αποκρυπτογραφήθηκε: {path.name}")
    print(f"Για επαναφορά: uv run teachos restore {path.name}")
    return 0


def cmd_drive_restore_files(settings: Settings) -> int:
    import getpass

    from app.integrations import drive_backup

    passphrase = drive_backup.get_passphrase() or getpass.getpass("Κωδικός backup: ")
    try:
        restored, present = drive_backup.restore_files(settings, _factory(settings), passphrase)
    except Exception as exc:  # noqa: BLE001
        print(f"Η επαναφορά αρχείων απέτυχε: {exc}", file=sys.stderr)
        return 1
    print(f"Επανήλθαν {restored} αρχεία ({present} υπήρχαν ήδη).")
    return 0


def cmd_remote_setup(settings: Settings, endpoint: str | None, lan_ip: str | None,
                     token: str | None) -> int:
    import getpass

    from app.core import tls
    from app.integrations import remote
    from app.modules.schedule import service as sch

    ips = tls.local_ips()
    lan_ip = lan_ip or (ips[0] if ips else None)
    if not lan_ip:
        print("Δεν βρέθηκε η διεύθυνση του υπολογιστή στο σπίτι.", file=sys.stderr)
        return 1
    if endpoint is None:
        endpoint = input("Όνομα DuckDNS (π.χ. my-teachos): ").strip()
    try:
        sub = remote.duck_subdomain(endpoint)
        if token is None:
            token = getpass.getpass("Token DuckDNS (δεν φαίνεται καθώς το επικολλάς): ")
        remote.set_duck_token(token)
        state = remote.init(settings, lan_ip=lan_ip, endpoint=f"{sub}.duckdns.org")
        if not state.peers:
            remote.add_peer(settings, "kinito")
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    factory = _factory(settings)
    with factory() as s:
        sch.set_setting(s, remote.DDNS_DOMAIN_KEY, sub)
        s.commit()
    ok = remote.run_ddns(factory)
    with factory() as s:
        ip = sch.get_setting(s, remote.DDNS_IP_KEY)
        err = sch.get_setting(s, remote.DDNS_ERROR_KEY)
    print(f"DuckDNS: {sub}.duckdns.org -> {ip}" if ok else f"DuckDNS: πρόβλημα: {err}")
    paths = tls.TlsPaths(settings.tls_dir)
    tls.issue_server_cert(paths, [*ips, remote.SERVER_IP], tls.hostnames())
    print("Το πιστοποιητικό HTTPS ανανεώθηκε ώστε να δουλεύει και μέσα από το τούνελ.")
    conf = remote.state_path(settings).parent / f"{remote.TUNNEL_NAME}.conf"
    print(f"\nΑρχείο για το WireGuard του υπολογιστή:\n  {conf}")
    print(f"Διεύθυνση εφαρμογής (σπίτι και έξω): https://{lan_ip}:{settings.https_port}")
    print("QR για το κινητό: άνοιξε στον υπολογιστή http://localhost:8000/remote")
    return 0


def cmd_remote_peer(settings: Settings, action: str, name: str) -> int:
    from app.integrations import remote

    try:
        if action == "add":
            peer = remote.add_peer(settings, name)
            print(f"Νέα συσκευή «{peer.name}» ({peer.address}).")
        else:
            remote.remove_peer(settings, name)
            print(f"Η συσκευή «{name}» αφαιρέθηκε. Δεν μπορεί πια να συνδεθεί.")
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("Ξαναφόρτωσε το τούνελ στο WireGuard του υπολογιστή (Edit, επικόλληση του νέου "
          "αρχείου teachos.conf, Save) για να ισχύσει η αλλαγή.")
    return 0


def cmd_run(settings: Settings) -> int:
    import asyncio

    import uvicorn

    from app.core.tls import TlsPaths
    from app.main import create_app

    app = create_app(settings)
    if settings.server_mode:
        return _run_server_mode(settings, app, uvicorn, asyncio)
    paths = TlsPaths(settings.tls_dir)
    if not paths.ready():
        uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
        return 0
    # HTTPS για το κινητό, HTTP για τον υπολογιστή (localhost) και για το πρώτο
    # κατέβασμα της CA. Ο scheduler ξεκινά μόνο μία φορά (lifespan μόνο στο HTTPS).
    https = uvicorn.Server(uvicorn.Config(
        app, host=settings.host, port=settings.https_port, log_level="info", lifespan="on",
        ssl_certfile=str(paths.cert), ssl_keyfile=str(paths.key)))
    http = uvicorn.Server(uvicorn.Config(app, host=settings.host, port=settings.port,
                                         log_level="info", lifespan="off"))

    servers = [https.serve(), http.serve()]
    public = _connector_server(settings, uvicorn)
    if public is not None:
        servers.append(public.serve())

    async def serve_both() -> None:
        await asyncio.gather(*servers)

    asyncio.run(serve_both())
    return 0


def _run_server_mode(settings: Settings, app, uvicorn, asyncio) -> int:  # noqa: ANN001
    """Στο cloud: ο Caddy κάνει το HTTPS και μοιράζει τα αιτήματα στις δύο τοπικές θύρες."""
    from app.db import make_engine, make_session_factory
    from app.integrations.connector import manage
    from app.integrations.connector.server import build_public_app

    common = {"host": "127.0.0.1", "log_level": "info", "proxy_headers": True,
              "forwarded_allow_ips": "127.0.0.1"}
    servers = [uvicorn.Server(uvicorn.Config(app, port=settings.port, lifespan="on", **common))]
    factory = make_session_factory(make_engine(settings.db_path))
    url = manage.public_url(factory)
    if url:
        public = build_public_app(settings, factory, url)
        servers.append(uvicorn.Server(uvicorn.Config(public, port=settings.connector_port,
                                                     lifespan="on", **common)))

    async def serve_all() -> None:
        await asyncio.gather(*(srv.serve() for srv in servers))

    asyncio.run(serve_all())
    return 0


def _connector_server(settings: Settings, uvicorn):  # noqa: ANN001, ANN202
    """Η δημόσια θύρα για το Claude, μόνο αν έχει ενεργοποιηθεί με connector-setup."""
    from app.db import make_engine, make_session_factory
    from app.integrations.connector import manage
    from app.integrations.connector.server import build_public_app

    factory = make_session_factory(make_engine(settings.db_path))
    url = manage.public_url(factory)
    paths = manage.paths(settings)
    if not url or not paths.ready():
        return None
    app = build_public_app(settings, factory, url)
    config = uvicorn.Config(app, host=settings.host, port=settings.connector_port,
                            log_level="info", lifespan="on", proxy_headers=False,
                            ssl_certfile=str(paths.cert), ssl_keyfile=str(paths.key))
    server = uvicorn.Server(config)

    def reload_cert() -> None:  # οι νέες συνδέσεις παίρνουν το νέο πιστοποιητικό
        if config.ssl is not None:
            config.ssl.load_cert_chain(str(paths.cert), str(paths.key))

    manage.on_renew(reload_cert)
    return server


def _ask_pass(confirm: bool) -> str:
    import getpass

    pw = getpass.getpass("Κωδικός πακέτου (δεν φαίνεται όσο γράφεις): ")
    if confirm and getpass.getpass("Ξανά, για επιβεβαίωση: ") != pw:
        raise SystemExit("Οι δύο κωδικοί δεν ταιριάζουν.")
    return pw


def cmd_export_bundle(settings: Settings, out: str | None) -> int:
    from datetime import date

    from app.core.bundle import BundleError, export_bundle

    desktop = Path.home() / "Desktop"
    target = Path(out) if out else (desktop if desktop.is_dir() else Path.cwd()) / (
        f"TeachOS-metafora-{date.today():%Y%m%d}.teachos")
    print("Φτιάχνω πακέτο με όλα τα δεδομένα και τους κωδικούς του TeachOS.")
    print("Διάλεξε κωδικό για το πακέτο. Θα τον ξαναγράψεις στον server.")
    try:
        info = export_bundle(settings, target, _ask_pass(confirm=True))
    except BundleError as exc:
        print(f"Απέτυχε: {exc}", file=sys.stderr)
        return 1
    print(f"Έτοιμο: {target} ({info['size_mb']} MB, {info['files']} αρχεία, "
          f"{info['secrets']} κωδικοί).")
    return 0


def cmd_import_bundle(settings: Settings, file: str, force: bool, domain: str | None) -> int:
    from app.core.bundle import BundleError, import_bundle

    try:
        info = import_bundle(settings, Path(file), _ask_pass(confirm=False), force=force)
    except BundleError as exc:
        print(f"Απέτυχε: {exc}", file=sys.stderr)
        return 1
    print(f"Άνοιξε: {info['files']} αρχεία, {info['secrets']} κωδικοί.")
    rc = cmd_migrate(settings)
    if rc:
        return rc
    if domain:
        _point_to_server(settings, domain)
    return 0


def _point_to_server(settings: Settings, domain: str) -> None:
    """Η διεύθυνση του connector και του DuckDNS γίνεται η νέα (ο server)."""
    from app.db import make_engine, make_session_factory
    from app.integrations import remote
    from app.integrations.connector import manage
    from app.modules.schedule import service as sch

    factory = make_session_factory(make_engine(settings.db_path))
    with factory() as s:
        sch.set_setting(s, manage.PUBLIC_URL_KEY, f"https://{domain}")
        if domain.endswith(".duckdns.org"):
            sch.set_setting(s, remote.DDNS_DOMAIN_KEY, remote.duck_subdomain(domain))
        s.commit()
    if domain.endswith(".duckdns.org") and remote.get_duck_token():
        try:
            ok = remote.run_ddns(factory)
            print("DuckDNS: η διεύθυνση δείχνει πλέον σε αυτόν τον server." if ok
                  else "DuckDNS: δεν ενημερώθηκε, έλεγξε το token.")
        except Exception as exc:  # noqa: BLE001
            print(f"DuckDNS: {exc}")


def cmd_2fa_off(settings: Settings) -> int:
    from app.db import make_engine, make_session_factory
    from app.modules.schedule import service as sch

    factory = make_session_factory(make_engine(settings.db_path))
    with factory() as s:
        sch.set_setting(s, "auth.totp_secret", "")
        s.commit()
    print("Ο κωδικός από το κινητό απενεργοποιήθηκε. Ενεργοποίησέ τον ξανά από την Ασφάλεια.")
    return 0


def cmd_connector_setup(settings: Settings) -> int:
    from app.db import make_engine, make_session_factory
    from app.integrations.connector import manage

    factory = make_session_factory(make_engine(settings.db_path))
    print("Παίρνω πιστοποιητικό από το Let's Encrypt (περίπου 1-2 λεπτά)...")
    try:
        url, exp = manage.enable(settings, factory)
    except Exception as exc:  # noqa: BLE001
        print(f"Απέτυχε: {exc}", file=sys.stderr)
        return 1
    print(f"Έτοιμο. Το πιστοποιητικό λήγει {exp:%d/%m/%Y} και ανανεώνεται μόνο του.")
    from app.core.tls import local_ips

    lan = next(iter(local_ips()), "τη διεύθυνση του υπολογιστή")
    print("\n1. Στο router: port forwarding TCP, εξωτερική θύρα 443 προς "
          f"{lan} θύρα {settings.connector_port}.")
    print("2. PowerShell ως διαχειριστής:")
    print(f'   New-NetFirewallRule -DisplayName "TeachOS Claude" -Direction Inbound '
          f'-Protocol TCP -LocalPort {settings.connector_port} -Action Allow')
    print("   Stop-ScheduledTask -TaskName TeachOS; Start-ScheduledTask -TaskName TeachOS")
    print(f"3. Στο Claude: Ρυθμίσεις, Connectors, Add custom connector, διεύθυνση:\n   {url}/mcp")
    return 0


def cmd_connector_status(settings: Settings) -> int:
    from app.db import make_engine, make_session_factory
    from app.integrations.connector import manage

    st = manage.status(settings, make_session_factory(make_engine(settings.db_path)))
    if not st["url"]:
        print("Ο connector δεν είναι ενεργός. Τρέξε: teachos connector-setup")
        return 0
    print(f"Διεύθυνση για το Claude: {st['url']}/mcp")
    if st["expires"]:
        print(f"Πιστοποιητικό: λήγει {st['expires']:%d/%m/%Y}")
    print(f"Συνδεδεμένες εφαρμογές: {st['sessions']}")
    if st["error"]:
        print(f"Τελευταίο σφάλμα ανανέωσης: {st['error']}")
    return 0


def cmd_connector_off(settings: Settings, revoke_only: bool) -> int:
    from app.db import make_engine, make_session_factory
    from app.integrations.connector import manage

    n = manage.revoke_all(settings)
    print(f"Αποσυνδέθηκαν όλες οι εφαρμογές ({n}). Για να ξαναμπεί το Claude θα ζητήσει κωδικό.")
    if not revoke_only:
        manage.disable(make_session_factory(make_engine(settings.db_path)))
        print("Ο connector απενεργοποιήθηκε. Ισχύει μετά την επανεκκίνηση της εφαρμογής.")
    return 0


def cmd_https_setup(settings: Settings, trust: bool | None) -> int:
    import platform
    import subprocess

    from app.core import tls

    paths = tls.TlsPaths(settings.tls_dir)
    new_ca = not paths.ca_cert.exists()
    ips = tls.local_ips()
    if not ips:
        print("Δεν βρέθηκε οικιακή διεύθυνση (192.168.x.x, 10.x.x.x, 172.16-31.x.x).\n"
              "Είναι συνδεδεμένος ο υπολογιστής στο δίκτυο του σπιτιού;", file=sys.stderr)
        return 1
    from app.integrations.remote import SERVER_IP

    tls.issue_server_cert(paths, [*ips, SERVER_IP], tls.hostnames())
    print("Το πιστοποιητικό HTTPS δημιουργήθηκε για:")
    for ip in ips:
        print(f"  https://{ip}:{settings.https_port}")
    print(f"\nΑποτύπωμα CA (για έλεγχο στο κινητό): {tls.ca_fingerprint(paths)}")
    if platform.system() == "Windows":
        if trust is None:
            trust = input("\nΝα εμπιστευτεί και αυτός ο υπολογιστής την CA; [Ν/ο] ").strip().lower() \
                in ("", "ν", "y", "ναι", "yes")
        if trust:
            r = subprocess.run(["certutil", "-user", "-addstore", "Root", str(paths.ca_cert)],
                               capture_output=True, text=True, check=False)
            print("Ο υπολογιστής εμπιστεύεται την CA." if r.returncode == 0
                  else f"Η εγκατάσταση στον υπολογιστή απέτυχε: {r.stdout or r.stderr}")
        print("\nΓια να φτάνει το κινητό στη θύρα HTTPS, σε PowerShell «Ως διαχειριστής»:")
        print(f'  New-NetFirewallRule -DisplayName "TeachOS HTTPS" -Direction Inbound '
              f'-Protocol TCP -LocalPort {settings.https_port} -Action Allow -Profile Private')
    print("\nΜετά ξεκίνα ξανά την εφαρμογή: Stop-ScheduledTask -TaskName TeachOS; "
          "Start-ScheduledTask -TaskName TeachOS")
    if new_ca:
        print(f"Στο κινητό άνοιξε: http://{ips[0]}:{settings.port}/install")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="teachos", description="TeachOS")
    sub = parser.add_subparsers(dest="command", required=True)
    p_init = sub.add_parser("init", help="Αρχική εγκατάσταση")
    p_init.add_argument("--username", default="admin")
    p_init.add_argument("--password", help=argparse.SUPPRESS)  # μόνο για αυτοματοποιημένα tests
    sub.add_parser("migrate", help="Ενημέρωση βάσης")
    sub.add_parser("run", help="Εκκίνηση εφαρμογής")
    sub.add_parser("backup", help="Backup τώρα")
    sub.add_parser("backups", help="Λίστα backups")
    p_restore = sub.add_parser("restore", help="Επαναφορά από backup")
    p_restore.add_argument("name", nargs="?")
    p_restore.add_argument("--yes", action="store_true")
    sub.add_parser("doctor", help="Έλεγχος εγκατάστασης")
    p_reset = sub.add_parser("reset-password", help="Νέος κωδικός διαχειριστή")
    p_reset.add_argument("--password", help=argparse.SUPPRESS)
    p_setup = sub.add_parser("setup", help="Αρχική παραμετροποίηση από αρχείο JSON")
    p_setup.add_argument("file")
    p_gc = sub.add_parser("google-connect", help="Σύνδεση με το Google Calendar")
    p_gc.add_argument("client_file", nargs="?")
    sub.add_parser("google-calendars", help="Λίστα ημερολογίων")
    p_gu = sub.add_parser("google-use", help="Επιλογή ημερολογίου")
    p_gu.add_argument("calendar_id")
    sub.add_parser("google-disconnect", help="Αφαίρεση σύνδεσης Google")
    p_sync = sub.add_parser("sync", help="Συγχρονισμός τώρα")
    p_sync.add_argument("--from", dest="date_from", help="π.χ. 2026-09-01")
    p_sync.add_argument("--to", dest="date_to")
    p_ds = sub.add_parser("drive-setup", help="Ρύθμιση κρυπτογραφημένου backup στο Drive")
    p_ds.add_argument("--passphrase", help=argparse.SUPPRESS)
    p_db = sub.add_parser("drive-backup", help="Ανέβασμα backup στο Drive τώρα")
    p_db.add_argument("--force", action="store_true")
    sub.add_parser("drive-list", help="Τα backup που υπάρχουν στο Drive")
    p_dd = sub.add_parser("drive-download", help="Κατέβασμα backup από το Drive")
    p_dd.add_argument("name")
    sub.add_parser("drive-restore-files", help="Επαναφορά αρχείων υλικού από το Drive")
    p_rs = sub.add_parser("remote-setup", help="Πρόσβαση από παντού με WireGuard και DuckDNS")
    p_rs.add_argument("--name", dest="endpoint")
    p_rs.add_argument("--lan-ip")
    p_rs.add_argument("--token", help=argparse.SUPPRESS)
    p_ra = sub.add_parser("remote-add", help="Νέα συσκευή για το WireGuard")
    p_ra.add_argument("name")
    p_rr = sub.add_parser("remote-remove", help="Αφαίρεση συσκευής από το WireGuard")
    p_rr.add_argument("name")
    p_https = sub.add_parser("https-setup", help="HTTPS για το κινητό στο τοπικό δίκτυο")
    p_https.add_argument("--trust", action=argparse.BooleanOptionalAction, default=None)
    p_exp = sub.add_parser("export-bundle", help="Πακέτο μεταφοράς σε άλλον υπολογιστή ή server")
    p_exp.add_argument("out", nargs="?")
    p_imp = sub.add_parser("import-bundle", help="Άνοιγμα πακέτου μεταφοράς")
    p_imp.add_argument("file")
    p_imp.add_argument("--force", action="store_true")
    p_imp.add_argument("--domain", help="Η νέα διεύθυνση (π.χ. my-teachos.duckdns.org)")
    sub.add_parser("2fa-off", help="Απενεργοποίηση του κωδικού από το κινητό (αν χάθηκε)")
    sub.add_parser("connector-setup", help="Σύνδεση του Claude με το TeachOS")
    sub.add_parser("connector-status", help="Κατάσταση του connector για το Claude")
    sub.add_parser("connector-revoke", help="Αποσύνδεση όλων των εφαρμογών από τον connector")
    sub.add_parser("connector-off", help="Απενεργοποίηση του connector")
    args = parser.parse_args(argv)
    settings = load_settings()

    if args.command == "init":
        return cmd_init(settings, args.username, args.password)
    if args.command == "migrate":
        return cmd_migrate(settings)
    if args.command == "run":
        return cmd_run(settings)
    if args.command == "backup":
        return cmd_backup(settings)
    if args.command == "backups":
        return cmd_backups(settings)
    if args.command == "restore":
        return cmd_restore(settings, args.name, args.yes)
    if args.command == "doctor":
        return cmd_doctor(settings)
    if args.command == "reset-password":
        return cmd_reset_password(settings, args.password)
    if args.command == "setup":
        return cmd_setup(settings, args.file)
    if args.command == "google-connect":
        return cmd_google_connect(settings, args.client_file)
    if args.command == "google-calendars":
        return cmd_google_calendars(settings)
    if args.command == "google-use":
        return cmd_google_use(settings, args.calendar_id)
    if args.command == "google-disconnect":
        return cmd_google_disconnect()
    if args.command == "drive-setup":
        return cmd_drive_setup(settings, args.passphrase)
    if args.command == "drive-backup":
        return cmd_drive_backup(settings, args.force)
    if args.command == "drive-list":
        return cmd_drive_list(settings)
    if args.command == "drive-download":
        return cmd_drive_download(settings, args.name)
    if args.command == "drive-restore-files":
        return cmd_drive_restore_files(settings)
    if args.command == "remote-setup":
        return cmd_remote_setup(settings, args.endpoint, args.lan_ip, args.token)
    if args.command == "remote-add":
        return cmd_remote_peer(settings, "add", args.name)
    if args.command == "remote-remove":
        return cmd_remote_peer(settings, "remove", args.name)
    if args.command == "https-setup":
        return cmd_https_setup(settings, args.trust)
    if args.command == "export-bundle":
        return cmd_export_bundle(settings, args.out)
    if args.command == "import-bundle":
        return cmd_import_bundle(settings, args.file, args.force, args.domain)
    if args.command == "2fa-off":
        return cmd_2fa_off(settings)
    if args.command == "connector-setup":
        return cmd_connector_setup(settings)
    if args.command == "connector-status":
        return cmd_connector_status(settings)
    if args.command == "connector-revoke":
        return cmd_connector_off(settings, revoke_only=True)
    if args.command == "connector-off":
        return cmd_connector_off(settings, revoke_only=False)
    if args.command == "sync":
        return cmd_sync(settings, args.date_from, args.date_to)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
