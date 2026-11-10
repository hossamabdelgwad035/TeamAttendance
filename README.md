# TeamAttendance

## What it is and who it is for

TeamAttendance is a small-team attendance and leave-management application. It is designed for one team, initially four employees, one team leader and one director. It does not provide departments, multiple teams or a separate administrator role.

The application uses Flask-managed accounts and PostgreSQL, with application tables in the dedicated `team_attendance` schema. Business dates and attendance times use `Africa/Cairo`.

## Features

- Phone check-in/out with GPS coordinates and accuracy for each action; no continuous tracking.
- Daily/hourly leave requests, approvals, rejections, pending edits and withdrawals. Future leave has a simplified whole-leave cancellation form and advanced partial cancellation; restoring days for periods already started requires proof of actual work.
- Leave balances, immutable history, adjustments and leave-year opening/closing without automatic carryover. Insufficient-balance approval requires explicit negative-balance authorization and a reason; hourly leave deducts no days.
- Team attendance dashboard and bilingual Excel export with daily details and employee summaries (up to 31 days).
- Private medical documents with authenticated access and download auditing.
- In-app leave notifications: employee requests notify the leader; leader requests notify every active director; cancellation requests notify the reviewer; decisions notify the requester. WebSocket unread-count updates are supported.
- Arabic/English, RTL/LTR, browser language preference and light/dark themes.
- CSRF protection, server-side roles, security headers and sanitized exception logging. Delivery operations include the [post-deploy smoke check](scripts/post_deploy_check.py), [go-live checklist](docs/go-live-checklist.md), and [backup/restore guide](docs/backup-restore.md).

## Roles and permissions

| Role | Access |
|---|---|
| employee | Own attendance, leave requests, balances and permitted documents; no access to another employee's protected records. |
| team_leader | Operational account management, schedules, team attendance and corrections, employee leave decisions, balances and reports, subject to the existing confirmations and audit requirements. |
| director | Read-only team attendance, leave and reporting access, plus the approved exceptions: role-change decisions, team-leader replacement, and decisions on the leader's own leave and balance adjustments. |

There is exactly one active team leader. The leader cannot approve their own leave or balance adjustment. Permission checks are enforced on the server, not just by hiding controls.

## Tech stack

- Python 3.13 and Flask.
- Flask-SQLAlchemy / SQLAlchemy, PostgreSQL through psycopg2, and Alembic / Flask-Migrate.
- Flask-Login, Flask-WTF CSRF protection and Werkzeug password hashing.
- Flask-Babel Arabic and English catalogs.
- Flask-Sock / simple-websocket for notifications.
- Bootstrap 5.3.3, Bootstrap Icons and the Cairo font.
- openpyxl for in-memory Excel exports; Pillow and pypdf for document validation.
- Gunicorn with a threaded worker for Linux production deployment; pytest for tests.

Pinned runtime dependencies are in `requirements.txt`. `requirements-dev.txt` includes them and pytest.

## Quick start: local development

Install Python 3.13 and have access to an explicitly approved development application PostgreSQL database with SSL. The web server running locally does not make the configured database disposable. Do not experiment against production or use a retained validation database as the development application database.

The commands below are for the operator to run; database initialization is a deliberate administration step.

### Windows PowerShell

From the project root:

```powershell
py -3.13 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements-dev.txt
if (-not (Test-Path -LiteralPath '.env')) { Copy-Item -LiteralPath '.env.example' -Destination '.env' }
```

Privately replace every placeholder in the environment file. Never overwrite an existing environment file or commit it. Configure DATABASE_URL and SECRET_KEY, and review the proxy, private-storage and port settings described in [the deployment guide](docs/deployment.md#environment-variables). Use a strong generated SECRET_KEY; the example value is not usable configuration.

Set development mode for local HTTP, then compile translations:

```powershell
$env:APP_ENV = 'development'
.\venv\Scripts\pybabel.exe compile -d translations
```

For an uninitialized, explicitly approved application database, run these commands manually and check the displayed target before confirming:

```powershell
.\venv\Scripts\python.exe -m flask --app app:create_app app-db-upgrade --allow-remote
.\venv\Scripts\python.exe -m flask --app app:create_app initial-setup
```

Omit `--allow-remote` if the application database is local. Do not rerun initial-setup when users or leave types already exist. It creates the first leader and director and four leave types, asks for their policies, and requires a password change on first login. It creates no work schedule, leave year or entitlement. The leader configures those through the UI afterward.

Start the local development server:

```powershell
.\venv\Scripts\python.exe -m flask --app app:create_app run --host 127.0.0.1 --port 5000
```

Open `http://127.0.0.1:5000/auth/login` on that computer.

### Linux

From the project root:

```sh
python3.13 -m venv venv
. venv/bin/activate
pip install -r requirements-dev.txt
test -e .env || cp .env.example .env
```

Privately replace the placeholders for the approved development application database and the other required settings. Preserve any existing environment file. Then:

```sh
export APP_ENV=development
pybabel compile -d translations
flask --app app:create_app app-db-upgrade --allow-remote
flask --app app:create_app initial-setup
flask --app app:create_app run --host 127.0.0.1 --port 5000
```

As on Windows, omit `--allow-remote` for a local application database and run initial-setup only on an uninitialized database. Do not put either initialization command in an automatic startup script.

### Phone attendance and location

The attendance action checks for a phone browser and requires a fresh GPS result for each check-in or check-out. The desktop interface is for viewing and administration; it does not show the phone action card.

Browser location APIs require a secure context: HTTPS, or a browser's localhost exception. On a phone, localhost refers to the phone itself, not the development PC. To test with a real phone, use a properly secured, phone-accessible HTTPS deployment or reverse proxy as described in the deployment guide. Do not expose the Flask development server publicly or weaken GPS checks to work around connectivity.

## Production summary

See [docs/deployment.md](docs/deployment.md) for environment variables, SSL, proxy trust, nginx, private storage, scheduling, backups, health checks and PaaS limitations.

Use the [go-live checklist](docs/go-live-checklist.md), [backup/restore runbook](docs/backup-restore.md), and [credential-free post-deploy smoke check](scripts/post_deploy_check.py) for release operations.

Build:

```sh
pip install -r requirements.txt
pybabel compile -d translations
```

Start on Linux:

```sh
gunicorn --config gunicorn.conf.py 'app:create_app()'
```

Set APP_ENV to production and configure TRUSTED_PROXY_HOPS only for a verified trusted proxy chain. Gunicorn uses one gthread worker, 20 threads and the host's PORT, defaulting to 8000. Protect the backend from direct public access when trusting forwarded headers.

`/health` is an unauthenticated liveness check. It does not verify database access, private storage or background jobs. Production documents require durable private storage; an ephemeral PaaS filesystem is not sufficient.

For an existing active user's password recovery, the explicit interactive command is:

```sh
flask --app app:create_app reset-user-password
```

Passwords are entered through hidden prompts, never as arguments. The command invalidates existing sessions and requires a password change at the next login.

## Running the tests

Install `requirements-dev.txt`. The test configuration is separate from the application's DATABASE_URL; do not supply production credentials to tests.

### Offline tests and verification boundaries

The three live PostgreSQL integration files are:

- `tests/test_postgresql.py` (Core).
- `tests/test_leave_postgresql.py` (Leave).
- `tests/test_maintenance_postgresql.py` (Maintenance and recovery).

They require the dedicated validation runners and must not be invoked against an application database. Many other tests use mocked persistence. The ORM regression files and some receipt-lifecycle tests use private in-memory SQLite, so "offline" does not always mean "no database connection at all." The two parameterized dashboard query-count cases also intentionally open SQLite.

For a run that prohibits every database connection, those SQLite-backed cases must be excluded as well. The final verification report must state the exact exclusions and results; do not treat an unexecuted live integration group as passed.

For the complete offline suite, including private in-memory SQLite regressions, run:

```powershell
.\venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider --tb=short --ignore=tests/test_postgresql.py --ignore=tests/test_leave_postgresql.py --ignore=tests/test_maintenance_postgresql.py
```

On Linux, after activating the virtual environment, use `python` in place of `.\venv\Scripts\python.exe` with the same arguments. This includes the dashboard query-count, ORM and receipt-lifecycle cases using SQLite in memory. In a clean test process, unset DATABASE_URL and inherited TEAMATTENDANCE_* database settings, prevent loading the real environment file, and keep the existing connection guards active. Do not enable live PostgreSQL opt-in environment settings for an offline run.

### Live local PostgreSQL validation

Use the existing separate runners from a normal interactive terminal, only after approval to provision fresh disposable local resources:

```powershell
.\venv\Scripts\python.exe -B .\scripts\validate_local_postgresql.py --resource-suffix <new-16-character-lowercase-hex-suffix>
.\venv\Scripts\python.exe -B .\scripts\validate_leave_postgresql.py --resource-suffix <different-new-16-character-lowercase-hex-suffix>
.\venv\Scripts\python.exe -B .\scripts\validate_maintenance_postgresql.py --resource-suffix <another-new-16-character-lowercase-hex-suffix>
```

Replace each placeholder and run one approved group at a time. These Option B runners target only the explicitly verified local PostgreSQL instance and fresh `teamattendance_test_` databases with limited test roles. They prompt for target confirmation and a hidden local administrator password, verify identity, isolation and privileges, apply the reviewed migrations to the new test database, stop on failure, and retain created resources and synthetic data. They do not use Supabase or the application database. Do not forward the local PostgreSQL port to a remote server. Do not automatically retry, reuse, reset or clean up retained resources.

See [the PostgreSQL validation guide](docs/leave-postgresql-validation-ar.md) for detailed operations and the distinction between current fresh-resource runners and legacy diagnostic tooling. SQLite regressions do not prove PostgreSQL-specific constraints or concurrency behavior.

## Project structure

| Path | Purpose |
|---|---|
| app/__init__.py | Application factory and command registration. |
| app/auth/, app/accounts/, app/permissions.py | Authentication, account management and server-side authorization. |
| app/attendance/ | Attendance services, calendar rules, dashboard and Excel export. |
| app/leave/ | Leave requests, decisions, cancellations, balances and years. |
| app/documents/, app/notifications/ | Private documents and in-app notifications. |
| app/models/ | Existing SQLAlchemy models in the application schema. |
| app/templates/, app/static/ | Bilingual interface, theme and browser scripts. |
| app/production_maintenance.py | Explicit production attendance-maintenance command. |
| app/local_maintenance.py, app/retention.py | Guarded isolated-local maintenance and retention tooling. |
| migrations/ | Existing Alembic revisions and separate application/local-test entry points. |
| translations/ | English msgids and Arabic/English PO and compiled MO catalogs. |
| scripts/, tests/ | Isolated validation tools and automated tests. |
| docs/deployment.md | Administrator deployment instructions. |
| config.py, gunicorn.conf.py, .env.example | Environment configuration, production server settings and placeholder reference. |

## Security notes

- Keep secrets in a private environment file or host settings, never in Git, command arguments or shared logs. Never commit real credentials or uploaded documents.
- CSRF remains enabled for state-changing web operations. Passwords are hashed; active status, session version and role checks protect authenticated access.
- Keep the document directory private and outside static hosting. Downloads require authorization and are audited. File-content validation is not an antivirus scan; do not represent it as one.
- Inspect the displayed database target before any administration command. Never run initial-setup or migrations automatically during deployment, startup, health recovery or retries.
- Back up both the database and private documents; test restores separately. Do not assume a free host supplies durable disks, reliable scheduling or the required backups, and do not enable paid services without approval.

## Known limitations and roadmap

1. Workday start is fixed at 10:00 Cairo time, with a 15-minute grace period and an end of 16:00 or 18:00. Lateness figures are not meaningful for teams starting at 08:00 or 09:00. **The first roadmap item is flexible start times and 6/8-hour durations**, which needs an approved constraint migration and changes that preserve historical schedules and snapshots.
2. General attendance maintenance does not run unless externally scheduled or explicitly invoked. Schedule `attendance-maintenance-prod` every minute using the deployment guide. An individual attendance action can auto-close that user's overdue open record; it is not a team maintenance scheduler.
3. Expired private documents have no production deletion entry point yet. The existing retention command is isolated-local only and must not be forced onto production.
4. Fonts, Bootstrap and icons load from CDNs; the interface currently depends on access to those external assets.
5. Production hosting has not yet been decided.
6. The live database currently contains test data. Create a separate clean application database for go-live and initialize it through the reviewed manual procedure; do not reset or erase the existing database as part of deployment.
7. Password reset by email is not available. Recovery uses the interactive `reset-user-password` command only.

8. There is no in-app login throttling; see the deployment guide's nginx template, which must be verified in the target environment for optional proxy rate limiting.
9. Notifications exist only for leave events, including cancellation requests and decisions; none are sent for role changes, withdrawals or edits.
