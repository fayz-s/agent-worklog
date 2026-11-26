# Agent Worklog

Agent Worklog is a local-first work-memory ledger for agent-assisted work. It stores concise Decisions, Investigations, and Work Items in SQLite so agents can recover why a choice was made, whether a topic was already investigated, and what happened during a piece of work.

The source repository contains no personal records or agent deployment configuration. Data is written to the platform user-data directory by default and can be redirected with `AGENT_WORKLOG_DATA_DIR` or `--data-dir`.

## Capabilities

- Extensible record-type registry with Decision, Investigation, and Work Item handlers.
- SQLite WAL storage with FTS5 search, migrations, revisions, events, typed links, relationships, session bindings, and a change journal.
- Batched, idempotent checkpoints that do not require a full-record read.
- Structured context resolution that asks rather than merging when several records match.
- Pending capture for useful work that cannot yet be assigned safely.
- Bounded JSON queries, local-calendar-day filtering, selective record retrieval, and Markdown manifest rendering.
- Transactionally consistent SQLite backups and NDJSON change export.
- Separation between the publishable application, private data, and per-agent automatic-logging policy.

## Install for development

Agent Worklog requires Python 3.11 or newer.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
python -m unittest discover -s tests -q
```

You can also run it from a checkout without installing it:

```bash
PYTHONPATH=src python3 -m agent_worklog --data-dir /tmp/agent-worklog-demo doctor
```

Do not use a directory inside this repository for real data. The application rejects that configuration, and SQLite files are ignored as a second line of defence.

## Agent workflow

The four primary operations are `resolve`, `checkpoint`, `query`, and `get`. Commands emit structured results on stdout and errors or verbose diagnostics on stderr.

Resolve the current context before deciding whether to resume or create work:

```bash
agent-worklog resolve --session-id "$AGENT_SESSION_ID" --project my-project --cwd "$PWD" --branch feature/example
```

Create or update a record with a JSON checkpoint. Use `--input -` to read from stdin or pass a JSON file path. Supplying an idempotency key makes retries safe.

```bash
agent-worklog checkpoint --input checkpoint.json --session-id "$AGENT_SESSION_ID" --agent codex --idempotency-key session-42-checkpoint-1
```

A minimal new Work Item checkpoint is:

```json
{
  "record_type": "work-item",
  "title": "Diagnose request timeout",
  "summary": "Tracing an intermittent timeout at the proxy boundary.",
  "project_id": "example-project",
  "payload": {
    "objective": "Identify the timeout source and verify a correction."
  },
  "events": [
    {
      "type": "finding",
      "summary": "The upstream request expires before the client retry begins."
    }
  ],
  "links": [
    {
      "type": "ticket",
      "target": "PROJECT-123",
      "role": "source"
    }
  ]
}
```

Update it later by passing `record_id` and only the changed fields, events, links, or relationships. Use `payload_patch` for a partial payload update and `correction_reason` when correcting earlier information.

Query a bounded result set:

```bash
agent-worklog query --project example-project --text timeout --limit 10
agent-worklog query --day 2026-11-26 --basis updated
```

Retrieve only what is needed:

```bash
agent-worklog get WORK-20261126-ABC123 --section summary
agent-worklog get WORK-20261126-ABC123 --section timeline --max-events 20
agent-worklog get WORK-20261126-ABC123 --format markdown
```

If an agent cannot safely decide whether to create, reuse, or merge work, it can submit a checkpoint with `"pending": true`, a `pending_reason`, and optional candidate IDs. A user or later agent can then resolve it explicitly:

```bash
agent-worklog pending list
agent-worklog pending attach PEND-20261126-ABC123 --record-id WORK-20261126-DEF456
agent-worklog pending attach PEND-20261126-ABC123 --type work-item --title "New work item"
agent-worklog pending discard PEND-20261126-ABC123
```

## Record contracts

Decisions begin as `proposed`; setting a Decision to `accepted` requires `decision_authority`. Investigations require a `question`. Work Items require an `objective`. Run `agent-worklog COMMAND --help` for command options; payload fields and lifecycle statuses are documented in the typed models under `src/agent_worklog/models.py` and `src/agent_worklog/record_types.py`.

## Storage and maintenance

The default database is `~/.local/share/agent-worklog/worklog.sqlite3` on systems using the standard XDG fallback. Device identity is stored separately under the user state directory. Override locations with `XDG_DATA_HOME`, `XDG_STATE_HOME`, `AGENT_WORKLOG_DATA_DIR`, or the CLI storage options.

```bash
agent-worklog doctor
agent-worklog backup ~/backups/agent-worklog.sqlite3
agent-worklog export --output ~/backups/agent-worklog-changes.ndjson
```

Do not synchronize a live SQLite database with a generic file-sync tool while agents are writing to it. A future remote-sync layer should exchange change-journal entries rather than copying live database files.

## Publication status

The implementation is intentionally free of personal configuration and data. A publication license must be selected before releasing the package.
