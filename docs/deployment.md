# TeamAttendance deployment guide

## Requirements at a glance

TeamAttendance is a Flask application for a small team, backed by PostgreSQL. Deploy it on a company Linux server or a Python PaaS that supports HTTPS and WebSocket connections.

For release operations, follow the [go-live checklist](go-live-checklist.md), [backup/restore runbook](backup-restore.md), and [credential-free smoke check](../scripts/post_deploy_check.py).

| Area | Requirement |
|---|---|
| Software | Python 3.13, a virtual environment, and the packages in requirements.txt. Gunicorn is included. A company server also needs an HTTPS reverse proxy such as nginx and a valid TLS certificate. |
| Network | The web service and scheduled jobs must reach the application PostgreSQL database over SSL. Browsers need HTTPS and WebSocket support. The current interface also loads fonts, Bootstrap and icons from external CDNs. |
| Storage | A private, persistent documents directory, outside the repository and static files, writable by the application service account. |
| Scheduling | An external scheduler that runs attendance maintenance every minute, including when no user is browsing. |
| Backups | Weekly database and private-document backups, retention of the latest 12 backups, and a monthly restore test in a separate environment. |

Use a dedicated, unprivileged operating-system account for the service. Do not purchase subscriptions, storage or other paid services without the owner's explicit approval. Do not use disposable validation databases for daily operation.

## Environment variables

Configure these through the host's environment settings or a protected service environment file outside Git. Never put credentials in command-line arguments, deployment logs or the repository.

Use .env.example as a placeholder-only reference and replace every placeholder before use; never commit the real environment file.

| Name | Required? | Purpose |
|---|---|---|
| DATABASE_URL | Yes | The application PostgreSQL connection, including its SSL settings. For Supabase, use the session pooler connection URL, or a supported direct connection. Avoid the transaction pooler for this deployment's maintenance and migration operations. |
| SECRET_KEY | Yes | A strong random application secret. Keep it stable across deployments and processes, and restrict access to it. |
| APP_ENV | Set explicitly for production | Set to production. The default is production; only development and testing disable Secure cookies. Unrecognized values, including prod, retain production cookie security and produce a warning. |
| TRUSTED_PROXY_HOPS | Required when using a trusted proxy | Defaults to 0, which disables ProxyFix. Set to 1 for the single-nginx example below. Use the actual trusted hop count on a PaaS; do not guess. Invalid values disable proxy trust with a warning. |
| TEAMATTENDANCE_PRIVATE_DOCUMENT_ROOT | Operationally required for durable uploads | An absolute path to private persistent storage, for example /srv/teamattendance-private. Do not expose it through nginx or place it under static. If omitted, storage falls back to instance/medical, which is not automatically persistent. |
| PORT | Optional | Gunicorn's listening port. Defaults to 8000; a PaaS may supply it automatically. |

The application accepts PostgreSQL through the psycopg2 driver. It defaults to `sslmode=require` if the connection does not specify a mode, and also accepts `verify-ca` and `verify-full`. Encryption with require is not the same as certificate and hostname verification. For the intended verified connection, use `sslmode=verify-full` with a trusted Supabase CA certificate and its path in the connection settings. Test this from the deployment server before changing a working connection. Never disable SSL to work around a connection failure.

Production cookies require HTTPS. Local HTTP development remains supported with APP_ENV set to development; do not use that setting for a public deployment. DEBUG is disabled by the current configuration.

## Build command

From the project root, with the deployment virtual environment active:

```sh
pip install -r requirements.txt
pybabel compile -d translations
```

These steps install dependencies and compile the Arabic and English catalogs. Compiled MO files should also be version-controlled; the build recompiles them. Database migrations and account initialization are not build steps.

## Start command

```sh
gunicorn --config gunicorn.conf.py 'app:create_app()'
```

The configuration uses one gthread worker, 20 threads, a 120-second timeout, and a bind address of `0.0.0.0` on PORT, or 8000 by default. Each open notification WebSocket occupies a thread, so keep this small-team deployment in mind when estimating capacity. Threads do not all open database connections at startup; the application's existing connection-pool limits still apply.

Gunicorn is the Linux production server. Do not use Flask's development server for production.

## HTTPS reverse proxy and WebSocket support

When proxy trust is enabled, prevent public access directly to Gunicorn. Permit connections to its port only from the trusted proxy or hosting network. Gunicorn binds to all interfaces by default, so enforce this with the server firewall or platform networking.

TRUSTED_PROXY_HOPS controls how many values ProxyFix trusts for forwarded client addresses, protocol, host and URL prefix. Gunicorn's independent forwarded-scheme handling is disabled in gunicorn.conf.py; the explicit ProxyFix setting controls this trust. The proxy must replace untrusted incoming forwarded headers. A wrong hop count or an exposed backend can allow header spoofing.

The example below is for exactly one nginx proxy, with TRUSTED_PROXY_HOPS set to 1. Replace example.invalid and the certificate paths with your server's settings. The map belongs in nginx's http context, outside the server blocks.

```nginx
# Inside http {}
map $http_upgrade $connection_upgrade {
    default upgrade;
    '' close;
}
server {
    listen 80;
    server_name example.invalid;
    return 301 https://example.invalid$request_uri;
}
server {
    listen 443 ssl;
    server_name example.invalid;
    ssl_certificate /etc/ssl/teamattendance/fullchain.pem;
    ssl_certificate_key /etc/ssl/teamattendance/privkey.pem;
    client_max_body_size 11m;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Prefix "";
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_read_timeout 120s;
    }
}
```

The notification WebSocket validates its Origin against the application's effective scheme and host. Correct forwarded HTTPS and host settings are therefore necessary. Do not loosen that Origin check to compensate for a proxy problem.

Do not impose a global no-referrer policy: form pages use same-origin so HTTPS CSRF checks receive the same-origin Referer. Private document downloads retain no-referrer. Do not disable CSRF to fix proxy or form problems.

## Health check

Use `/health` as the host's unauthenticated liveness endpoint. It returns HTTP 200 with a status of ok without querying the database. A successful response confirms that the web application responds, not that database access, private storage or scheduled maintenance is healthy.

## First-time database initialization

Configure the intended application database first. If it already contains data, take a backup before any migration. Run these commands manually from the project root with the virtual environment active:

```sh
flask --app app:create_app app-db-upgrade --allow-remote
flask --app app:create_app initial-setup
```

Omit `--allow-remote` for a local application database. Review the displayed database name, host and port before confirming. Never run either command automatically during build, startup, deployment retries or health-check recovery.

The upgrade command uses the application migration entry point and the existing migration files. The current chain is `0001_foundation -> 0002_defer_leave_request_fk`, in the dedicated team_attendance schema. It refuses disposable test-database names and inconsistent or unknown migration states. It does not downgrade or reset the database. Keep the separate local-test migration guard unchanged.

initial-setup is only for an uninitialized application database. It refuses existing users or leave types. It creates the first team_leader and director accounts, plus Annual, Sick, Casual and Unpaid leave types. The prompts ask for account names, distinct email addresses, hidden and confirmed passwords of 12-128 characters, and each leave type's balance-deduction and medical-document policy. Both accounts must change their password at first login. All setup changes and audit records commit together. No leave years, work schedules, entitlements or balances are created; the leader configures these through the application afterward.

The current setup and administration prompts are in Arabic, even though this guide is in English. In particular, initial-setup acquires its table locks and checks for existing data before displaying the target confirmation; complete it promptly in a controlled administration session.

For later application releases, review and run their approved upgrades manually after backing up. Do not repeat initial-setup.

### Resetting an existing user's password

Use the existing interactive command when an active user cannot log in:

```sh
flask --app app:create_app reset-user-password
```

Review the target. A remote connection requires typing the full database name; a loopback connection uses a yes/no confirmation. Enter the user's email, a reason, and the new password twice through hidden prompts. The command asks the operator to use an English keyboard layout and not paste the password. Never pass a password as an argument or share it in chat or logs.

The command refuses missing or inactive users. It hashes the password, invalidates previous sessions, requires another password change at the next login, and records an audit entry in one transaction. It does not create or activate an account.

## Schedule attendance maintenance every minute

The web application does not start a scheduler. Configure exactly one external scheduling mechanism: cron, a systemd timer, or the PaaS scheduler.

For the first manual check, run the command without `--yes` in an interactive terminal, review the displayed target and answer its yes/no confirmation:

```sh
flask --app app:create_app attendance-maintenance-prod
```

For unattended scheduling, the command requires:

```sh
flask --app app:create_app attendance-maintenance-prod --yes
```

The command uses the application's configured engine, rejects disposable test-database names, and checks database identity, schema consistency and the expected migration head in a read-only transaction before maintenance. It then runs the existing attendance service once. It processes due automatic checkouts and missing-attendance cases for the previous and current Cairo work dates. Missing check-in is not automatically confirmed absence.

The existing leader-row lock serializes overlapping maintenance transactions, and the service checks for previously processed work. No additional advisory-lock mechanism is used. Capture nonzero exits and monitor the sanitized automatic_checkouts and needs_review counts. Do not publish raw database errors or credentials. If scheduling has been down for more than a day, review earlier dates separately; this command is not a complete missing-attendance backfill tool.

### Cron example

With the service environment already provided securely:

```cron
* * * * * cd /srv/teamattendance && /srv/teamattendance/venv/bin/flask --app app:create_app attendance-maintenance-prod --yes >> /var/log/teamattendance-maintenance.log 2>&1
```

Run this under the application's restricted service account. An administrator must provision a writable, protected log file and configure rotation and failure monitoring. Cron does not inherit an interactive shell's environment; provide the required variables through protected service configuration outside Git. Prefer the systemd example if it makes environment handling clearer on your server.

### systemd service and timer example

These are example deployment files for the administrator to install, not files supplied or enabled automatically by the application. Adjust paths and the service account. Store the environment file outside the repository with restrictive permissions; do not put secrets into the unit itself.

`/etc/systemd/system/teamattendance-maintenance.service`:

```ini
[Unit]
Description=TeamAttendance attendance maintenance
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=teamattendance
Group=teamattendance
WorkingDirectory=/srv/teamattendance
EnvironmentFile=/etc/teamattendance/service.env
ExecStart=/srv/teamattendance/venv/bin/flask --app app:create_app attendance-maintenance-prod --yes
StandardOutput=journal
StandardError=journal
```

`/etc/systemd/system/teamattendance-maintenance.timer`:

```ini
[Unit]
Description=Run TeamAttendance attendance maintenance every minute

[Timer]
OnCalendar=*-*-* *:*:00
AccuracySec=1s
Persistent=true
Unit=teamattendance-maintenance.service

[Install]
WantedBy=timers.target
```

After the first manual verification, an administrator can enable the timer through systemd. Do not enable cron as well. systemd does not start a second instance of the same service while it is running. Persistent=true can trigger a missed activation after downtime; it does not replay every missed minute or backfill every missing workday. Review the journal and arrange failure alerts.

## Private documents and backups

Mount TEAMATTENDANCE_PRIVATE_DOCUMENT_ROOT on durable private storage before accepting uploads. The service account must be able to create, read and eventually delete files there. Do not use a symlinked storage path or publish the directory through static hosting. The web service and any future production file-retention job must use the same files and database metadata.

The application does not provide a complete production backup scheduler. Arrange the following outside the web process:

- Take a weekly database dump using pg_dump from compatible PostgreSQL client tools. Supply authentication through protected local configuration, not a password in command-line arguments.
- Back up the private documents directory as well. A database dump alone cannot restore uploaded files. Coordinate database and file snapshots so their references remain consistent.
- Retain the latest 12 backups under the approved retention process. Backup rotation is a separate administrator task, not an automatic deployment cleanup action.
- Encrypt backups and restrict access. Backup copies can retain documents already deleted from live storage until the backup's own retention expires.
- Test restoration monthly into a separate database and documents directory. Record the outcome and investigate failures; never restore over the running application as a test.

Do not assume the Supabase free plan supplies the required backup and restore features. Verify the actual plan and arrange free tools on a company server where necessary. No plan features or provider availability were verified when preparing this guide.

## PaaS deployment notes

Use the same build and start commands and set environment variables in the host dashboard. Select Python 3.13 and verify HTTPS, WebSocket upgrade support, proxy hop counts, database connectivity and limits, and scheduled-job support.

Do not assume a free tier includes a persistent disk. Many free web services use ephemeral storage, which can disappear on restart or redeployment. If your selected free tier has no durable disk, it cannot safely hold the current private document storage across deployments. Use a suitable company server or obtain an approved storage/hosting decision; do not silently accept upload loss or enable billing.

Free instances may sleep or suspend when idle. In that case neither an in-process task nor an unavailable scheduler can meet minute-by-minute maintenance requirements. Confirm that the web service and scheduled job can run when needed. Do not assume an occasional health check guarantees this, or add a scheduler inside Gunicorn workers.

For Supabase, configure the session pooler URL in DATABASE_URL, or a verified direct connection. Do not substitute a transaction-pooler URL just because it connects. The migration command warns about port 6543; a port number by itself is not proof of connection mode. Verify the mode in the provider's connection settings. Keep the existing SSL requirements and database-pool limits in mind.

## Known limitations

- There is no production entry point yet for automatic deletion of expired private documents or notifications. Their 30-day retention requirement is not automatically fulfilled by the attendance-maintenance command.
- The existing document-retention command is local-only and guarded for isolated test databases:

  ```sh
  python -m app.retention --confirm-retention
  ```

  Do not schedule it against production or bypass its local guard. A future separate production command must validate the application target and migration state before invoking the existing expiration services, with retryable file deletion and sanitized reporting.
- General attendance maintenance does not run automatically: it needs the external schedule above or an explicit manual invocation. An individual attendance registration can auto-close that user's overdue open record; this is not a replacement for scheduled team maintenance.
- Work starts at a fixed 10:00 Cairo time with a 15-minute grace period. Lateness uses floor minutes after the stored scheduled start, minus that grace; a 10:16 check-in is one late minute. The configured end is 16:00 or 18:00. Deployment settings do not make these business rules configurable.

## Security checklist

- Use HTTPS for all users; test login, logout, first-login password change, document upload/download and notifications over the real HTTPS URL.
- Verify Secure, HttpOnly and SameSite cookie behavior, same-origin form Referer handling, and rejection of an unrelated WebSocket Origin. Keep CSRF enabled.
- Restrict direct backend access before enabling proxy trust, and verify that forwarded headers describe the actual trusted proxy chain.
- Keep secrets, .env files, uploads, logs, backups and validation output out of Git. Never expose connection URLs, password hashes, tokens, document contents or private storage paths in public diagnostics.
- Keep DEBUG disabled and the service account unprivileged. Use the intended application database and dedicated schema; do not use or clean up retained validation databases as part of deployment.
- Monitor `/health`, application errors, scheduled maintenance outcomes, backup success and restore-test results separately. A liveness response alone does not verify these operations.
- Run database upgrades and initial setup only through an explicitly reviewed manual administration step. Never retry them automatically after deployment or health-check failures.

## Rate limiting login attempts

The app has no built-in login throttling: login history records user IDs, addresses and outcomes, but not the attempted email for unknown accounts. A future email-and-address throttle needs an approved migration; do not simulate it by locking accounts or repurposing another field. Account passwords have a minimum of 12 characters (maximum 128).

**nginx template - verify and tune in the target environment before use.** Put map and limit_req_zone in the http context, and the exact location inside the existing HTTPS server. Replace the backend address as needed. This is a per-client-IP leaky-bucket rate limit, not the proposed five-failures/15-minute application policy; it cannot distinguish success from failure or one email from another. Shared office/NAT addresses share the limit. Verify the client-address handling when another trusted proxy is in front of nginx; never trust an arbitrary incoming X-Forwarded-For header.

```nginx
# http context: an empty key leaves GET requests unthrottled.
map $request_method $teamattendance_login_key {
    default "";
    POST $binary_remote_addr;
}
limit_req_zone $teamattendance_login_key zone=teamattendance_login:10m rate=5r/m;

# Inside the existing HTTPS server; retain its other locations.
location = /auth/login {
    limit_req zone=teamattendance_login burst=5 nodelay;
    limit_req_status 429;
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Prefix "";
}
```

Test permitted sign-in, rejected bursts and recovery, including multiple employees using the same office connection. nginx-generated 429 responses are proxy responses, not translated application pages. Keep HTTPS, CSRF and the existing login error messages unchanged; do not add password re-entry or automatic account locking.
