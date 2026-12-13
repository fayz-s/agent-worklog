# Restore a verified Agent Worklog backup

Restore is an operator recovery procedure, not a public `agent-worklog` command. It replaces canonical state and therefore requires a stopped system, a verified backup, a separate recovery copy, and interactive human confirmation.

## Preconditions

1. Stop every agent, CLI process, or other program using the canonical database.
2. Confirm that the active database has no `-wal` or `-shm` sidecars. Their presence means the database has not reached the clean restore boundary expected by the procedure.
3. Keep the backup, active database, and recovery copy on owner-controlled paths. Files must be mode `0600`, and destination directories must be mode `0700` on POSIX systems.
4. Choose a new recovery-copy path. The restore utility never overwrites it.

## Run the restore

From a repository checkout with the package environment active:

```bash
python scripts/restore_verified_backup.py \
  /absolute/path/to/verified-backup.sqlite3 \
  /absolute/path/to/worklog.sqlite3 \
  /absolute/path/to/worklog-before-restore.sqlite3 \
  --reason "Recover the last verified snapshot"
```

Before asking for confirmation, the utility verifies the backup with SQLite integrity and foreign-key checks, checks its schema version, calculates the backup and active-database digests, and rejects symlinks or unsafe permissions. The prompt names the exact backup digest, active database, recovery destination, consequences, and reason. Only `y` or `yes` continues.

After confirmation, the utility copies and fsyncs the current database to the new recovery path, verifies the copy digest, copies and fsyncs the backup to a temporary file on the canonical filesystem, atomically replaces the canonical database, fsyncs the directory, and verifies the restored database again.

## After restore

Run:

```bash
agent-worklog doctor
```

Retain the recovery copy until the restored records and journal watermark have been checked. If validation fails after replacement, keep all Worklog processes stopped and use that recovery copy as the input backup for another confirmed restore.

The automated test `tests/test_restore_script.py` exercises verification, recovery-copy preservation, atomic replacement, and post-restore integrity using disposable databases.
