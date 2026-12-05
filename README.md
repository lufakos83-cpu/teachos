# TeachOS

A self-hosted personal operating system for a freelance educator: lessons, students,
teaching materials, payments, household budget, email, reminders and push notifications,
in one Progressive Web App. It also exposes a secure **MCP server**, so an AI assistant
(Claude) can read the schedule, prepare materials and draft emails on the owner's behalf,
with privacy rules enforced on the server side.

Built for daily real-world use by one person, deployed on a small Linux VPS (2 vCPU, 2 GB).
The UI is in Greek.

![Dashboard](docs/screenshots/dashboard.png)

## Highlights

- **Calendar-driven teaching log.** Google Calendar sync turns events into lessons, detects
  cancellations and make-ups, and keeps per-lesson notes, homework and attached material.
- **Money that matches reality.** Per-student agreements (prepaid cycles, per session,
  monthly arrears for institutions), cash-basis monthly income, balances and late-payment
  detection.
- **Household budget.** Recurring bills and incomes with per-month overrides and partial
  payments, a month sheet that mirrors the owner's Excel, and an importer for
  password-protected `.xlsx` files (decrypted in memory, month by month, with undo).
- **Materials and tests.** File library with versioning, an exercise bank by subject,
  one-file test generation (Markdown to `.docx`), certification readiness tracking and
  syllabus progress for class groups.
- **Email via Gmail SMTP.** Draft-first outbox with approval, lesson summaries sent to the
  student or, for minors, to the guardian, attachments from the library or uploads.
- **Reminders and Web Push.** Exact-time reminders with "Done" and "Snooze" action
  buttons on the phone notification, recurring rules, quiet hours, de-duplication and
  grouping of notifications.
- **AI integration (MCP).** OAuth 2.1 with dynamic client registration, read/write scopes,
  and tools such as `lessons`, `student_overview`, `save_material`, `build_test`,
  `draft_email` and `add_reminder`. Students are exposed by first name only, addresses
  never leave the server, and destructive actions are not available to the assistant.
- **Security.** Argon2 passwords, login throttling, TOTP two-factor authentication with
  "remember this device", signed sessions, secrets kept in the OS keyring (or a 0600 file
  backend on servers), encrypted backups to Google Drive.
- **Operations.** Alembic migrations, nightly verified SQLite backups, a `doctor` health
  check, an encrypted migration bundle (`export-bundle` / `import-bundle`, scrypt +
  AES-GCM), and a one-command VPS installer (systemd + Caddy with automatic HTTPS).

## Screenshots

| Week | Month sheet | Mobile |
|---|---|---|
| ![Week](docs/screenshots/week.png) | ![Month](docs/screenshots/month-sheet.png) | ![Mobile](docs/screenshots/mobile.png) |

| Reminders | Payments | Materials |
|---|---|---|
| ![Reminders](docs/screenshots/reminders.png) | ![Finance](docs/screenshots/finance.png) | ![Materials](docs/screenshots/materials.png) |

All screenshots use demo data.

## Architecture

```
Browser / installed PWA ─┐                    ┌─ Google Calendar, Drive (OAuth)
                         ├─ Caddy (HTTPS) ────┤
Claude (MCP client) ─────┘     │              └─ Gmail SMTP, Web Push (VAPID)
                       ┌───────┴────────┐
                       │ FastAPI app    │  Jinja2 server-rendered UI, APScheduler jobs
                       │ MCP server     │  OAuth 2.1 provider, Streamable HTTP
                       └───────┬────────┘
                         SQLite (WAL) + file store, Alembic migrations
```

- `app/modules/*`: one package per domain (directory, schedule, finance, household,
  materials, teaching, mail, notify, reminders), each with models, service and routes.
- `app/integrations/connector`: the MCP server, OAuth provider and privacy-filtered data layer.
- `app/core`: backups, TOTP, encrypted bundles, keyring backend, TLS helpers.

**Stack:** Python 3.12+, FastAPI, SQLAlchemy 2, Alembic, Jinja2, APScheduler, MCP Python SDK,
pywebpush, openpyxl, python-docx, msoffcrypto-tool, uv, pytest, ruff.

## Run locally

```bash
uv sync
uv run teachos init --username me --password 'a-long-password'
uv run teachos run          # http://localhost:8000
uv run pytest               # ~210 tests
```

Deploy to a fresh Debian/Ubuntu VPS: see [docs/cloud.md](docs/cloud.md).

## About

Built by Konstantinos Kitrou, educator and PhD candidate working on machine learning with
limited data, together with Claude as a pair programmer. The project history (in Greek)
is in [docs/HISTORY.el.md](docs/HISTORY.el.md).

License: MIT.
