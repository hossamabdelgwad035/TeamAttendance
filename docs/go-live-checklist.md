# Go-live checklist

This is an operator runbook, not an automatic deployment script. Every command below is a **template that must be verified in the target environment**. Replace placeholders privately. No credentials belong in Git, terminal arguments, screenshots or shared logs.

## 1. Confirm the operating conditions

- Assign an IT owner for hosting, backups, monitoring and incident response. Verify provider limits and obtain approval before any paid service or subscription.
- Confirm HTTPS, WebSocket support, reliable minute-by-minute scheduling, PostgreSQL connectivity and durable private storage. A sleeping web instance or ephemeral disk is not sufficient for all features.
- Confirm the actual working day: the current application starts at 10:00 Cairo time, with a 15-minute grace period, and ends at 16:00 or 18:00. If the team needs 08:00 or 09:00, resolve the flexible-schedule roadmap item before accepting lateness reports.
- Record the outstanding retention limitation: there is no production command for expired private-document/notification deletion. Do not run the isolated-local retention command against production. Agree how this gap will be resolved before relying on automatic 30-day deletion.
- LoginHistory cannot currently support the requested normalized-email-and-client-address throttle for unknown accounts: submitted email is not retained. Do not claim that this throttle has been implemented.

## 2. Prepare a clean production database from the administrator's computer

1. Retain the existing application/test databases unchanged. Do not empty or reset them for launch.
2. Provision a **new, empty application PostgreSQL database**, or a new approved Supabase project with a clean application database, through the provider/admin tools. Provider permissions and plan limits differ; do not assume Supabase permits an arbitrary CREATE DATABASE operation. Confirm costs before provisioning.
3. Record the new endpoint and database identity in a protected administrator record. Use the approved direct or session-pooler connection, not a transaction pooler. Configure trusted SSL verification as described in [deployment.md](deployment.md).
4. On the administrator's computer, use the reviewed project version and its Python environment. Set the new DATABASE_URL for this shell session only, with hidden input; override any old application target. Supply the intended deployment SECRET_KEY privately too. Do not paste either value into a command literal.

**PowerShell template — verify the environment and the new target before use:**

```powershell
$env:DATABASE_URL = [System.Net.NetworkCredential]::new('', (Read-Host 'New application database URL (hidden)' -AsSecureString)).Password
$env:SECRET_KEY = [System.Net.NetworkCredential]::new('', (Read-Host 'Deployment SECRET_KEY (hidden)' -AsSecureString)).Password
$env:APP_ENV = 'production'
.\venv\Scripts\python.exe -m flask --app app:create_app app-db-upgrade --allow-remote
.\venv\Scripts\python.exe -m flask --app app:create_app initial-setup
```

Run these two commands individually, checking each result before continuing. app-db-upgrade requires typing the full database name for a remote target; also verify the displayed host and port against the **new** endpoint. It runs the existing application migrations. initial-setup refuses existing users or leave types and creates the leader, director and four explicitly configured leave types together. Its prompts are currently in Arabic, and passwords are hidden and confirmed. No leave year, schedule or balance is granted automatically.

Do not rerun initialization automatically on deployment or on failure. Diagnose a failure safely before any retry. The local-test migration path and retained validation databases must remain untouched.

**PowerShell cleanup template — remove only these process environment entries when administration is finished:**

```powershell
Remove-Item Env:DATABASE_URL, Env:SECRET_KEY, Env:APP_ENV -ErrorAction SilentlyContinue
```

This clears the current shell entries, not host secrets or database data. Close the administration shell afterward. Configure host secrets independently in the next step.

## 3. Configure the host and deploy

Set these variable names in the host's protected settings:

- DATABASE_URL
- SECRET_KEY
- APP_ENV
- TRUSTED_PROXY_HOPS
- TEAMATTENDANCE_PRIVATE_DOCUMENT_ROOT
- PORT, if required by the host

Review [deployment.md](deployment.md) for their values, build/start templates, proxy configuration and storage restrictions. Match DATABASE_URL to the new production database and keep SECRET_KEY consistent with the intended deployment. Restrict direct backend access before enabling proxy trust. Mount private storage before uploads are accepted.

Deploy the reviewed version. **Never add migrations or initial-setup to build/start hooks.** Confirm DEBUG is off and that logs are captured to restricted stdout/stderr destinations without raw exceptions or credentials.

## 4. Run the public smoke check

**Command template — verify the canonical HTTPS hostname first; the command performs real network requests when the operator runs it:**

```sh
python scripts/post_deploy_check.py https://your-host --check-http-redirect
```

The script sends no credentials or cookies, uses default TLS certificate verification, and checks health, the anonymous login form, CSRF-field presence, session-cookie flags, security headers, response time and optional HTTP-to-HTTPS redirection. It does not follow redirects or test authenticated workflows. Review every FAIL; do not weaken TLS or CSRF checks to make it pass. WebSocket and GPS checks remain manual.

## 5. Configure the real team

1. Leader and director sign in and complete their mandatory first password changes.
2. The leader creates the real employee accounts; each employee completes the first-login password change.
3. Set the work schedule from the intended effective date; approve exceptional Friday/Saturday workdays only when needed.
4. Create and open the leave year, verify its dates, and explicitly enter the approved employee balances. Do not invent entitlement values or assume automatic grants/carryover.
5. Review which leave types deduct days and which require certificates. Verify private storage and the retention limitation before using real medical documents.

Use approved synthetic acceptance records if needed and identify them clearly. Do not silently delete history to hide an acceptance test.

## 6. Schedule attendance maintenance

Follow the cron or systemd timer examples in [deployment.md](deployment.md). Enable exactly one scheduler, every minute, using the same reviewed release and application environment.

**Unattended command template — verify the configured application database before enabling the schedule:**

```sh
flask --app app:create_app attendance-maintenance-prod --yes
```

First review a manual invocation without --yes in an interactive terminal. Confirm subsequent scheduled runs return success and record automatic_checkouts / needs_review counts. A successful /health check does not prove that the scheduler runs. The command is not a complete backfill of missing days after prolonged downtime.

## 7. Take the first backup

Back up the application schema and private documents directory together, encrypt the resulting backup set and store it off the server. Follow [backup-restore.md](backup-restore.md). Arrange weekly backups, the latest 12 retained, and monthly restores into a separate environment. Name the person responsible and notify the leader and director of failures through the agreed operations channel; do not assume the app sends backup-failure notifications automatically.

## 8. Phone and role acceptance test

Use the real HTTPS hostname and approved test records. Record pass/fail without recording passwords, CSRF tokens, GPS coordinates or medical contents in the report.

| Test | Acceptance result |
|---|---|
| iPhone check-in/out | On a supported phone browser, allow location, check in, then check out; the correct action/state appears and only one session is recorded. |
| Android check-in/out | Repeat on an Android phone browser; verify location permission messages and retry if permission is denied. No continuous tracking is expected. |
| Role isolation | Employee sees only their own protected data; director cannot perform ordinary employee administration; leader cannot approve their own leave. |
| Leave and approval | Employee submits an eligible request; leader reviews it. Verify day deduction once for daily leave and no day deduction for hourly leave. |
| Notification | With the recipient page open, verify the WebSocket unread indicator; reconnect and confirm persisted notifications remain visible. |
| Dashboard | Leader/director see the expected period, statuses, counts and Cairo times. Missing check-in is not confirmed absence. |
| Excel | Open the download in actual Excel, check both sheets, language/direction, borders, dates/times, print layout and summary reconciliation. |
| Password change | Change the password using the existing current-password flow, then sign in with the new password. Do not share it with the tester. |

## 9. Rollback plan

- Keep the previous reviewed application release and a verified backup set accessible to the administrator.
- On a serious issue, stop new writes through controlled service access and pause scheduled jobs while investigating; communicate the interruption.
- Revert the application release only if its migration/schema compatibility is confirmed. Do not automatically downgrade the database or run destructive cleanup.
- If a restore is required, restore into a separate empty database and private directory, verify them, and change the host target only after approval. Preserve the original database and files for diagnosis. Reconcile writes made after the backup before switching traffic.
- Re-run smoke and acceptance checks before reopening access. Do not rerun initial-setup on a restored database.

## Daily and weekly operations

**Daily:** check /health, HTTP errors, sanitized application errors, scheduler success/exit codes, unusual login failures, notification delivery, storage capacity, and outstanding attendance/leave reviews. Verify certificate expiry monitoring and clock synchronization through the hosting tools. Remember that the smoke check does not authenticate or query database health directly.

**Weekly:** verify a fresh encrypted off-server database-and-documents backup, retention of the latest 12 sets, available disk/database connections, host/provider limits, and recovery ownership/contact details. Review pending retention work and operational incidents. Test a restore monthly, not against the live target.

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
