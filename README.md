# Agent Worklog

Agent Worklog is a local-first work-memory ledger for agent-assisted work. It stores concise Decisions, Investigations, and Work Items in SQLite so agents can recover why a choice was made, whether a topic was already investigated, and what happened during a piece of work.

The source repository contains no personal records or agent deployment configuration. Data is written to the platform user-data directory by default and can be redirected with `AGENT_WORKLOG_DATA_DIR` or `--data-dir`.

## Capabilities

- Extensible record-type registry with Decision, Investigation, and Work Item handlers.
- SQLite WAL storage with FTS5 search, migrations, revisions, events, typed links, relationships, session bindings, and a change journal.
- Batched, idempotent material checkpoints that preserve outcomes without storing transcripts.
- Structured context resolution that asks rather than merging when several records match.
- Bounded, enriched pending review for useful work that cannot yet be assigned safely.
- Exact-first progressive retrieval, paginated queries with context budgets, selective record sections, bounded changes, and portfolio summaries.
- Shallow, cycle-safe containment plus typed relationships, delegation task contracts, and artifact or evidence links.
- Explicit project and workstream registries with multi-membership; aliases and facets improve retrieval without asserting identity.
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

Core operations include `resolve`, `checkpoint`, `retrieve`, `query`, and `get`. Commands emit structured results on stdout and errors or verbose diagnostics on stderr. Capture material checkpoints at outcomes, decisions, blockers, validation, and handoffs; do not use the worklog as a transcript.

The schema v5 contract is additive: existing commands and previously valid records remain supported while project and Workstream lifecycle management, organisation, retrieval, delegation, and bounded-view capabilities are added.

Harnesses should load bounded guidance from the installed package instead of maintaining their own protocol copies. Routine capture needs one guidance call, one resolve call, and one checkpoint call:

```bash
agent-worklog guidance --view capture --type work-item
agent-worklog resolve --type work-item --session-id "$AGENT_SESSION_ID" --cwd "$PWD" --branch feature/example
agent-worklog checkpoint --input - --session-id "$AGENT_SESSION_ID" --agent codex
```

Routine reading needs one command-specific guide followed by that command:

```bash
agent-worklog guidance --operation query
agent-worklog guidance --operation retrieve
```

The guidance output carries the protocol digest and can be cached until `agent-worklog guidance --version` reports a change. Operation guidance contains the complete concise execution contract; conceptual `retrieval`, `hierarchy`, `delegation`, `projects`, or `backfill` views are needed only when that concern or strategy is active. `agent-worklog guidance --view full`, `capabilities`, command help, and machine-readable contracts are maintenance or unfamiliar-operation fallbacks. Guidance and discovery commands avoid opening storage, and data-reading commands open existing storage in enforced read-only mode.

Resolve the current context before deciding whether to resume or create work:

```bash
agent-worklog resolve --session-id "$AGENT_SESSION_ID" --project my-project --cwd "$PWD" --branch feature/example
```

Register projects explicitly before assigning membership. Observed or historical registrations require both stable locator metadata and concise evidence; user-confirmed registrations may be smaller. Unknown historical labels should be proposed for review rather than registered automatically.

```bash
agent-worklog contract project-register
agent-worklog project register --input project.json --agent codex --session-id "$AGENT_SESSION_ID"
agent-worklog project resolve --name "My project"
agent-worklog project proposals
agent-worklog project approve PROJPROP-20261127-ABC123 --input approval.json
```

Workstreams are also registered explicitly and assigned through checkpoint memberships. A project or workstream mentioned in a path, label, alias, facet, or conversation is not thereby registered or assigned.

```bash
agent-worklog workstream register --input workstream.json
agent-worklog workstream resolve --name "Incident response" --project example-project
agent-worklog workstream get WORKSTREAM-ID
agent-worklog workstream list --project example-project --limit 25
```

Projects and Workstreams support audited metadata corrections, archival/reactivation, and explicit merges. Workstream discoveries have the same proposal/approval gate as Projects:

```bash
agent-worklog project update PROJECT-ID --input correction.json
agent-worklog project merge DUPLICATE-PROJECT --input merge.json
agent-worklog workstream propose --input proposal.json
agent-worklog workstream approve WSPROP-ID --input approval.json
agent-worklog workstream update WORKSTREAM-ID --input correction.json
agent-worklog workstream merge DUPLICATE-WORKSTREAM --input merge.json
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
  "project_memberships": [
    {
      "project_id": "example-project",
      "role": "primary"
    }
  ],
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

Update it later by passing `record_id` and only the changed fields, events, links, or relationships. Use `payload_patch` for a partial payload update and `correction_reason` when correcting earlier information. Checkpoints can also declare `workstream_memberships`, `facets`, and `aliases`. Facets and aliases are retrieval metadata, not proof that two records are the same.

For delegated work, load `agent-worklog guidance --view delegation` and use the typed delegation task payload so ownership, scope, acceptance, and handoff state remain explicit. Reference outputs and support through typed artifact and evidence links rather than copying files or large tool output into a record. Use the full checkpoint contract only if the bounded guidance is insufficient for an unfamiliar field.

### Hierarchical work

Use `parent_record_id` when a meaningful investigation, decision, or work item belongs beneath an umbrella Investigation or Work Item. Each record has at most one containment parent, while cross-links can connect it to other records.

For example, an “Evaluate security SDK” Investigation can contain separate investigations for the public SDK, CLI transport, app-server, multi-agent behaviour, and an alternative harness. A resulting Decision links back with `informs`. An “Export experiment results” Work Item can contain investigations into result discrepancies and coverage alongside child Work Items for preparing and publishing artifacts.

```json
{
  "record_type": "investigation",
  "title": "Evaluate app-server interruption support",
  "parent_record_id": "INV-20261127-ABC123",
  "payload": {
    "question": "Can app-server interrupt one delegated worker safely?"
  }
}
```

Resolve and query within an umbrella, or retrieve a bounded tree:

```bash
agent-worklog resolve --parent-record-id INV-20261127-ABC123 --type investigation --hint interruption
agent-worklog query --parent-record-id INV-20261127-ABC123
agent-worklog query --ancestor-record-id INV-20261127-ABC123 --status concluded
agent-worklog get INV-20261127-ABC123 --section tree --tree-depth 2 --max-nodes 25
```

Keep containment shallow. Changing or removing an existing parent requires `correction_reason`; containment cannot form cycles, exceed the configured depth, or use a Decision as a parent. Use typed relationships such as `informs`, `implements`, `depends-on`, `supersedes`, and `continues` when containment is not the relationship.

Query a bounded result set:

```bash
agent-worklog query --project example-project --text timeout --limit 10
agent-worklog query --project example-project --project shared-platform --project-match all
agent-worklog query --project shared-platform --project-role related
agent-worklog query --workstream incident-response --facet timeout --alias proxy-timeout --link-type evidence --limit 10 --offset 0 --max-chars 4000
agent-worklog query --day 2026-11-26 --basis updated
```

Queries support pagination and context budgets as well as link, facet, alias, project, and workstream filters. Use `agent-worklog guidance --operation query` for the complete concise request surface, including every supported output field.

`project_memberships` and `workstream_memberships` are explicit organisation. Legacy scalar project and workstream labels remain queryable for compatibility but never create registry entries or memberships. A new child inherits a sole project membership; a child of a multi-project parent requires explicit memberships.

Retrieve progressively and only what is needed. Start with exact record IDs, registered entity IDs, stable locators, and aliases in a narrow scope; then widen to filtered or semantic retrieval under an explicit budget. Semantic similarity can suggest candidates, but it must never mutate records, merge identities, or decide that work should continue automatically.

```bash
agent-worklog guidance --operation retrieve
agent-worklog retrieve --input retrieval.json
agent-worklog get WORK-20261126-ABC123 --section summary
agent-worklog get WORK-20261126-ABC123 --section timeline --max-events 20
agent-worklog get WORK-20261126-ABC123 --section resume
agent-worklog get WORK-20261126-ABC123 --section task
agent-worklog get WORK-20261126-ABC123 --section graph --graph-depth 2 --graph-max-nodes 25
agent-worklog get WORK-20261126-ABC123 --format markdown
```

The `resume`, `task`, and `graph` sections are bounded read models; requesting them does not resume or modify work. If semantic results or `continues` relationships leave identity or continuation ambiguous, present the candidates for human review.

If an agent cannot safely decide whether to create, reuse, or merge work, it can submit a checkpoint with `"pending": true`, a `pending_reason`, and optional candidate IDs. A user or later agent can then resolve it explicitly:

```bash
agent-worklog pending list --limit 25
agent-worklog pending attach PEND-20261126-ABC123 --record-id WORK-20261126-DEF456
agent-worklog pending attach PEND-20261126-ABC123 --type work-item --title "New work item"
agent-worklog pending discard PEND-20261126-ABC123
```

Use bounded operational views for synchronization, review, and cross-work summaries:

```bash
agent-worklog changes --limit 25 --max-chars 8000
agent-worklog portfolio --project example-project --attention-limit 10
```

`changes`, `portfolio`, and the enriched pending list are bounded views. They do not infer registry membership or settle ambiguous identity, hierarchy, or continuation.

## Record contracts

Decisions begin as `proposed`; setting a Decision to `accepted` requires `decision_authority`. Investigations require a `question`. Work Items require an `objective`. Start with `agent-worklog guidance --view capture --type <record-type>`; inspect command help or one full contract only for an unfamiliar operation or field.

## Storage and maintenance

The default database is `~/.local/share/agent-worklog/worklog.sqlite3` on systems using the standard XDG fallback. Device identity is stored separately under the user state directory. Override locations with `XDG_DATA_HOME`, `XDG_STATE_HOME`, `AGENT_WORKLOG_DATA_DIR`, or the CLI storage options.

```bash
agent-worklog doctor
agent-worklog backup ~/backups/agent-worklog.sqlite3
agent-worklog export --output ~/backups/agent-worklog-changes.ndjson
```

The shared containment limit defaults to six levels below a root. User and client preferences control local-day interpretation and bounded tree defaults:

```bash
agent-worklog config show
agent-worklog config set max_containment_depth 6
agent-worklog config set default_timezone Europe/London
agent-worklog config set default_tree_depth 1
agent-worklog config set max_tree_nodes 100
```

Backfill review supports a compact versioned response contract and atomic decision batches:

```bash
agent-worklog contract backfill-review
agent-worklog contract backfill-candidate
agent-worklog backfill review --staging staging.sqlite3 --format compact --limit 10
agent-worklog backfill decide --staging staging.sqlite3 --input decisions.json
agent-worklog backfill discover-projects --staging staging.sqlite3 --limit 25
```

Candidate extraction may include an explicit parent candidate reference. These become review-required hierarchy proposals; parentage also scopes duplicate matching. Refreshing a canonical snapshot after review and rebuilding proposals requires the explicit `--preserve-reviewed-plan` and `--revalidate-reviews` safeguards respectively.

Import requires the exact explicitly approved digest of an already frozen plan. Live writes commit in one transaction and use plan-scoped idempotency keys; a retry reconciles staging results without duplicating records. Freezing is not import approval.

```bash
agent-worklog backfill import --staging staging.sqlite3 --approved-plan-digest PLAN-SHA256
```

Historical project discovery reads only bounded project labels and locators from staging. It resolves registered IDs, aliases, and locators first, then emits proposal payloads for explicit review; it never registers a project.

Do not synchronize a live SQLite database with a generic file-sync tool while agents are writing to it. A future remote-sync layer should exchange change-journal entries rather than copying live database files.

## Publication status

The implementation is intentionally free of personal configuration and data and is licensed under the MIT License. Private databases, history sources, staging files, and harness-specific deployment policy remain outside the package.
