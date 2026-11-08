# Backup and restore runbook

Every command in this document is a **template that must be verified in the target environment**. Nothing here is an instruction to erase or overwrite the live database. Use an administrator's protected workstation or approved backup runner, compatible PostgreSQL client tools, and an explicitly verified source/restore target. Provider features, permissions, quotas, costs and plan limits must be checked with the provider; they are not assumed to exist on a free plan.

## What to preserve

- The complete application schema, `team_attendance`, including its tables, constraints, indexes, functions/triggers and Alembic version record. Accounts, attendance, leave, ledger and audit metadata live there.
- The entire private documents directory selected by TEAMATTENDANCE_PRIVATE_DOCUMENT_ROOT. Database references do not contain the file contents.
- A protected recovery record of the application release, migration revision, backup time, file-snapshot time and environment requirements. Keep host secrets separately under the organization's secret-recovery process; never include credentials in a manifest committed to Git.

This is an application backup, not a full backup of Supabase-managed schemas or provider infrastructure. Do not alter auth, realtime, storage, vault or extensions to implement it. Roles and infrastructure configuration may require separate administrator provisioning on restore.

Coordinate the database dump and file snapshot in a controlled maintenance window or with an equivalent consistent-snapshot procedure. Upload/deletion activity between them can leave missing files or unreferenced copies. Restrict application writes and file-retention operations while capturing the set when a coordinated snapshot is otherwise unavailable.

## Authentication and URL format

Use protected libpq service definitions and password files outside Git, with restrictive permissions. The service names below are placeholders for administrator-configured entries; no password is shown or passed as an argument. Do not place a password-bearing URL on a command line or in shell history.

DATABASE_URL may use SQLAlchemy's `postgresql+psycopg2://` scheme. pg_dump and pg_restore do **not** accept that driver suffix: their URI scheme is `postgresql://`. If preparing their connection configuration from DATABASE_URL, replace only that scheme, preserve the escaped components and supported SSL settings, and never print the converted URI. Prefer service/password-file configuration instead of passing the URI in arguments.

Use a verified direct or session-pooler connection, with trusted SSL certificate and hostname verification. Do not assume a transaction pooler supports backup/administration operations. Verify the provider's supported connection method and PostgreSQL tool-version compatibility before use.

## Create a backup set

**Database dump template — verify the source service and protected output path:**

```sh
pg_dump --dbname "service=teamattendance_source" --format=custom --schema=team_attendance --no-owner --no-privileges --file "<protected-backup-directory>/teamattendance.dump"
```

The custom-format dump supports selective inspection and pg_restore. On restoration, use the explicit no-owner/no-privileges options below so production ownership and grants are not blindly applied to the test environment. Inspect the dump inventory for unexpected dependencies; do not assume a schema-only dump can reconstruct unrelated provider objects.

**Private-file archive template — verify the private root and a protected destination outside that root:**

```sh
tar -C "<private-documents-root>" -czf "<protected-backup-directory>/private-documents.tar.gz" .
```

Record checksums and the application release in a protected manifest. A custom PostgreSQL dump and a gzip archive are **not encryption**: encrypt the complete backup set using the organization's approved encryption tool before off-server transfer. Protect encryption keys separately, restrict access, and verify the uploaded encrypted copy. Never commit dumps, archives, password files or medical documents. Do not leave plaintext copies in an ephemeral/public directory.

## Restore test into a separate empty environment

1. Arrange a separate, empty PostgreSQL database with a limited restore owner and an isolated private documents directory. Use provider/admin tooling; do not reuse the live application database, an existing retained validation database or a directory containing real operational files.
2. Confirm the restore service points to that new target. Isolate it from real users, production scheduling and production file storage. Take note of the original source and destination identities privately.
3. Decrypt the approved backup into a protected working directory. Validate checksums and inspect the archive inventory before restoring.

**Inventory template — verify the backup file; treat any output as restricted metadata:**

```sh
pg_restore --list "<protected-working-directory>/teamattendance.dump"
```

**Database restore template — verify that the target is empty and separate:**

```sh
pg_restore --dbname "service=teamattendance_restore_test" --no-owner --no-privileges --exit-on-error --single-transaction "<protected-working-directory>/teamattendance.dump"
```

No --clean, DROP, automatic reset or production downgrade is part of this procedure. A restore failure requires investigation, not deleting an existing database to retry. Have the administrator apply the required application-role permissions to the isolated target after review; do not grant broad privileges as a shortcut.

**File restore template — verify that the destination is a separate empty private directory and review archive members before extraction:**

```sh
tar -C "<empty-isolated-private-directory>" -xzf "<protected-working-directory>/private-documents.tar.gz"
```

Do not extract into the live document directory. Restore restrictive ownership and permissions for the test service account, not public read access.

4. Configure an isolated application instance to use the restored database and restored directory together. Confirm the stored migration revision is compatible with the backed-up application release. A restored database already contains its migrations and accounts: do not run initial-setup, and do not automatically run upgrades to make it start.
5. Verify expected counts, key relationships, account access, attendance/leave history, ledger readability and document-reference/file consistency through approved read-only checks. Test an authorized private document download without exposing medical data in the restore report. Do not run production maintenance or retention against this test environment accidentally.
6. Record date, backup set, release/revision, administrator, duration and pass/fail. Resolve failures and notify the responsible IT owner, team leader and director through the agreed operations process. Do not claim that the application currently automates backup/restore notifications.

## Schedule, retention and recovery

Take backups weekly and retain the latest 12 complete encrypted sets, including matching database and file archives. Test restoration monthly into a separate empty environment. Retention rotation is a separately approved administrator process; it must not delete operational history or retained validation databases as part of deployment.

Backup copies may contain documents that have expired from live storage until the backup's retention period ends. Protect them accordingly and document the restoration handling of expired files. The application's production expired-document deletion entry point is still missing; a backup policy does not implement live retention.

For a real recovery, pause new writes, select the approved backup, restore and verify in a new target, then obtain approval before switching the host configuration. Keep the original database/files intact for investigation and account for writes since the snapshot. Never test restoration by overwriting production.
