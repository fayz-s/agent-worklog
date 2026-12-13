# Agent Worklog

Agent Worklog is a local-first work-memory ledger for agent-assisted work. It stores concise Decisions, Investigations, and Work Items in SQLite so agents can recover why a choice was made, whether something was already investigated, and what happened during delivery without retaining full conversations.

The repository contains no personal records or harness configuration. Canonical data, state, and configuration live in the platform user directories and are owner-private by default.

## Capabilities

- Extensible typed record registry with Decisions, Investigations, and Work Items.
- Revisions, events, typed links, relationships, containment, explicit projects, and multi-project workstreams.
- Exact-ID inspection, bounded retrieval, deterministic paginated queries, and resumable journal export.
- Optimistic revisions and request-fingerprinted idempotency for safe retries.
- Human-confirmed project and workstream registration, correction, merge, proposal decisions, controlled reopening, pending-capture discard, and backfill import.
- Strict separation between storage-free operations, read-only canonical access, canonical writes, staging writes, and external file publication.
- Verified private backups, bootstrap-safe diagnostics, and an isolated review-gated historical backfill workflow.

## Development

Agent Worklog requires Python 3.11 or newer.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
ruff check src tests scripts
python -m unittest discover -s tests -q
```

Do not put real data inside the repository. The package rejects checkout-local canonical storage, and database files are ignored as a second line of defence.

## Public CLI

The public surface has 56 leaf operations generated from one operation manifest:

```text
agent-worklog
├── protocol
│   ├── guidance
│   ├── capabilities
│   └── contract
├── record
│   ├── query
│   ├── show
│   ├── retrieve
│   ├── route-capture
│   └── checkpoint
├── project
│   ├── show
│   ├── resolve
│   ├── list
│   ├── register
│   ├── update
│   ├── merge
│   └── proposal
│       ├── create
│       ├── show
│       ├── list
│       ├── approve
│       └── reject
├── workstream
│   ├── show
│   ├── resolve
│   ├── list
│   ├── register
│   ├── update
│   ├── merge
│   └── proposal
│       ├── create
│       ├── show
│       ├── list
│       ├── approve
│       └── reject
├── journal
│   ├── list
│   └── export
├── pending-capture
│   ├── list
│   ├── attach
│   ├── create-record
│   └── discard
├── config
│   ├── show
│   └── set
├── backfill
│   ├── inventory
│   ├── batches
│   ├── sources
│   ├── extract
│   ├── add-candidate
│   ├── assign-parents
│   ├── no-material
│   ├── status
│   ├── snapshot-existing
│   ├── discover-projects
│   ├── build-proposals
│   ├── review
│   ├── decide
│   ├── plan-status
│   └── import
├── portfolio
├── backup
└── doctor
```

The dot-joined path is the canonical operation ID, such as `record.checkpoint` or `project.proposal.approve`. Routing, help, capabilities, contracts, and guidance all use those same IDs.

Commands return versioned JSON success or error envelopes. Machine-readable output goes to stdout; diagnostics and errors go to stderr. `--input <path|->` always means a JSON file or stdin. Literal search text uses an explicit option such as `--text`.

## Efficient agent use

Harnesses should keep only a thin adapter and request one package-owned guide for the next operation. Do not load the full protocol, capabilities, help, and schemas for routine work.

```bash
agent-worklog protocol guidance --view capture --type work-item
agent-worklog protocol guidance record.route-capture
agent-worklog protocol guidance record.checkpoint
```

Guidance includes the protocol version and digest. A harness may cache it until this reports a different digest:

```bash
agent-worklog protocol guidance --version
```

Routine capture is one bounded capture guide, `record route-capture`, then `record checkpoint`. Routine reading is one operation guide followed by `record query`, `record show`, or `record retrieve`.

## Recording work

Use `record route-capture` to decide whether to resume, create, or ask for input without changing storage:

```bash
agent-worklog record route-capture --input selectors.json
```

Create or update a record with a discriminated checkpoint and a stable idempotency key:

```bash
agent-worklog record checkpoint --input checkpoint.json --idempotency-key session-42-checkpoint-1 --session-id session-42 --agent codex
```

A minimal Work Item is:

```json
{
  "action": "create",
  "record_type": "work-item",
  "title": "Diagnose request timeout",
  "summary": "Tracing an intermittent timeout at the proxy boundary.",
  "payload": {
    "objective": "Identify the timeout source and verify a correction."
  }
}
```

Updates use `action: "update"`, an exact `record_id`, and `expected_revision`. Use `payload_patch` for partial payload changes. Material scope cannot change during reopening; a changed objective or investigation question belongs in a related follow-up record.

Read progressively:

```bash
agent-worklog record query --text timeout --limit 10 --field id --field title --field summary
agent-worklog record show WORK-20261211-ABC123 --view summary
agent-worklog record retrieve --input retrieval.json
```

Exact IDs never fall through to aliases or weaker selectors. Multiple selectors must agree. Cursors are opaque and valid only for the operation and selector set that produced them.

## Projects, workstreams, and hierarchy

A record can exist without a project or workstream. Project membership is explicit and can be `primary` or `related`. A workstream belongs to one or more registered active projects; every record assigned to it must explicitly share at least one of those projects.

Projects and workstreams are registered only with explicit human authority. When identity is uncertain, create a proposal and let a human approve or reject it.

```bash
agent-worklog project register --input project.json --idempotency-key project-register-1
agent-worklog project proposal create --input proposal.json --idempotency-key project-proposal-1
agent-worklog project proposal approve PROJPROP-ID --input approval.json --idempotency-key project-approval-1
agent-worklog workstream register --input workstream.json --idempotency-key workstream-register-1
```

Use `parent_record_id` when an Investigation or Work Item is genuinely part of a higher-level Investigation or Work Item. Containment is cycle-safe, decisions cannot be parents, and maximum depth is configurable with a default of six. Use typed relationships for non-containment connections.

Approval-sensitive operations display the exact action, subject or digest, consequences, and reason. Only interactive `y` or `yes` confirms them. There is no trusted `--yes` bypass.

## Pending captures

When an agent cannot safely choose whether to reuse or create a record, it can save a pending checkpoint. Resolution is explicit and terminal:

```bash
agent-worklog pending-capture list --limit 20
agent-worklog pending-capture attach PENDING-ID --input attach.json --idempotency-key pending-attach-1
agent-worklog pending-capture create-record PENDING-ID --input create.json --idempotency-key pending-create-1
agent-worklog pending-capture discard PENDING-ID --input discard.json --idempotency-key pending-discard-1
```

An identical retry returns the original outcome. A conflicting terminal retry fails rather than becoming `not_found` or silently changing the decision.

## Storage and diagnostics

The default canonical database is `~/.local/share/agent-worklog/worklog.sqlite3`. Device state defaults to `~/.local/state/agent-worklog`, and configuration defaults to `~/.config/agent-worklog`. XDG variables, `AGENT_WORKLOG_DATA_DIR`, and top-level CLI storage options can override these locations.

Read operations use SQLite read-only and query-only modes. They never create directories, initialise storage, migrate schemas, enable WAL, or bind sessions. Owner-private POSIX modes are `0700` for directories and `0600` for databases, configuration, backups, exports, and temporary publication files.

`doctor` is bootstrap-safe and never repairs anything:

```bash
agent-worklog doctor
```

It reports stable checks for configuration, state, storage presence, ownership, permissions, free space, schema state, migration sequence, integrity, foreign keys, required SQLite features, locks, WAL state, and built-in record types.

`doctor` never repairs findings. During setup or upgrade, the repository utility displays every exact POSIX mode change and applies it only after interactive human `y` or `yes` confirmation:

```bash
python scripts/remediate_permissions.py --reason "Protect private work history"
```

## Backup and restore

`backup` creates a transactionally consistent private copy, verifies integrity, foreign keys, and schema version, and publishes it atomically. Existing destinations require their exact replacement digest.

```bash
agent-worklog backup ~/backups/agent-worklog.sqlite3
```

Restore is intentionally not a public Worklog command. Stop all Worklog processes and use the repository maintenance procedure, which verifies the backup, requires interactive human confirmation, preserves the current database at a separate recovery path, and atomically replaces the canonical file:

```bash
python scripts/restore_verified_backup.py \
  ~/backups/agent-worklog.sqlite3 \
  ~/.local/share/agent-worklog/worklog.sqlite3 \
  ~/backups/agent-worklog-before-restore.sqlite3 \
  --reason "Recover the last verified snapshot"
```

See [docs/restore.md](docs/restore.md) for the checks and recovery procedure.

## Historical backfill

Backfill staging is separate from canonical storage. Inventory, extraction, candidates, hierarchy, canonical snapshots, project discovery, proposals, decisions, readiness, and import remain explicit phases. Only `backfill import` writes canonical records.

Plans are content-addressed by their current digest but are never frozen. Any staging change invalidates the previous digest. Import displays the exact plan and consequences, requires interactive human confirmation, then revalidates the plan digest and live canonical snapshot before one atomic idempotent import.

```bash
agent-worklog backfill plan-status --staging staging.sqlite3
agent-worklog backfill import --staging staging.sqlite3 --plan-digest PLAN-SHA256 --reason "Import the reviewed historical plan"
```

The historical V4→V5 staging conversion is deliberately not installed as a command. Run the copy-only repository utility after closing staging writers:

```bash
python scripts/migrate_v4_staging_to_v5.py staging-v4.sqlite3 staging-v5.sqlite3
```

It refuses to overwrite a destination, leaves the source unchanged, rebuilds content-addressed proposals, preserves old review decisions in history, remaps valid decisions, and validates the target before publication.

## Publication status

The package is licensed under the MIT License. Private databases, history sources, staging files, and harness-specific automatic-logging policy remain outside the repository.
