# Agent Worklog Protocol

Use Agent Worklog to preserve concise, durable knowledge about substantive agent-assisted work. This protocol is harness agnostic.

## Activation

Use the worklog when the user explicitly asks to record or query work history, or when work becomes material enough to be useful in a later session. Material work includes a multi-step investigation, a durable decision or deliverable, meaningful validation, a blocker or follow-up, or work that spans sessions.

Do not activate it for routine questions, syntax explanations, trivial localized edits, or individual tool calls. Record material checkpoints, not a transcript of activity.

## Workflow

1. When work first becomes material, call `agent-worklog resolve` with only the context you actually know, such as an explicit record ID, session ID, ticket reference, project, working directory, branch, or short hint. Do not invent identifiers.
2. Resume a unique match. If no record matches, create an appropriate Investigation, Decision, or Work Item at the first checkpoint.
3. If several records match or reuse versus creation is genuinely ambiguous, ask the user when interaction is available. Otherwise create a pending capture with the reason and candidate IDs. Never merge records automatically.
4. Use exact-first progressive retrieval when earlier work may matter: exact IDs and registered identifiers first, then scoped filters, then semantic retrieval within explicit result and context budgets. Retrieve detailed sections only after selecting a relevant record.
5. Use `checkpoint` at material boundaries, before a handoff or compaction, and when an outcome, decision, blocker, correction, validation result, or meaningful next step emerges. Batch related events and updates in one checkpoint; do not checkpoint every tool call.
6. Use an idempotency key when a write may be retried. Use `payload_patch` for partial updates and `correction_reason` when correcting previous information.

## Retrieval and continuation

- Use `query` for bounded browsing and `retrieve` for resolving one record into a role-oriented view. Load `guidance --operation query` or `guidance --operation retrieve` for a complete executable command contract; load this conceptual view only when choosing or auditing the retrieval strategy.
- Use selective `get` sections. `resume`, `task`, and `graph` are bounded read models; requesting them does not resume or modify work.
- Use bounded `changes`, `portfolio`, and enriched pending-list views for synchronization, cross-work summaries, and ambiguity review.
- Retrieval is non-mutating. It must not register entities, add memberships, change records, merge candidates, or infer that one record continues another.
- Facets and aliases improve discovery but are metadata, not inferred identity. Semantic similarity and ambiguous `continues` relationships produce candidates for human review, never automatic mutation or continuation.

## Hierarchies

- Use `parent_record_id` when an independently meaningful investigation, decision, or work item belongs beneath an umbrella Investigation or Work Item.
- Keep containment shallow and use typed relationships when work is related but not contained.
- Create a child only when it has its own method, evidence, conclusion, deliverable, or lifecycle. Otherwise checkpoint the parent.
- Pass the parent ID and a typed delegation task contract to delegated agents. Make ownership, bounded scope, acceptance, and handoff state explicit.
- Resolve within the specified parent before considering records elsewhere. Ask when reuse versus creation remains ambiguous.
- Keep detailed evidence on the child. Update the parent only with a concise synthesis when its overall conclusion or outcome changes.
- Use `informs`, `implements`, `depends-on`, `supersedes`, and `continues` for cross-links. Do not use containment to represent duplicates or loose topical similarity.

## Projects and workstreams

- Treat projects and workstreams as registered entities, not inferred labels. Resolve an existing entity by ID, alias, or stable locator before assigning membership.
- Never register either entity merely because a path, repository, ticket namespace, checkpoint label, facet, or conversation mentions it. Store an uncertain discovery as a proposal and wait for explicit approval.
- Registration requires explicit authority. A registration not directly confirmed by the user also requires a stable locator and concise existence evidence.
- Correct registered metadata with an audited update and `correction_reason`. Archive or reactivate through status updates; merge only with an explicit target, rationale, and authority. Resolve merged entities to their recorded successor.
- Project and Workstream discoveries both use proposal, explicit approval or rejection, and registration. A proposal is not a registry entity and cannot receive memberships.
- Use `project_memberships` and `workstream_memberships` to organise records explicitly. Do not infer membership from retrieval metadata.
- A new child inherits its parent's project only when the parent has exactly one membership. If the parent belongs to several projects, supply the child's memberships explicitly.
- Preserve legacy scalar project and workstream labels when encountered, but do not create registry entries or memberships from them. They remain queryable for compatibility.
- Aliases may resolve ambiguously. Ask for direction when resolution returns several candidates.

## Delegation and evidence

- Use the typed delegation payload on substantive delegated Work Items. Do not treat an agent name or conversation mention as a task contract.
- Reference deliverables with artifact links and supporting sources with evidence links. Store stable paths, URLs, identifiers, versions, or digests rather than copied files or large output.
- Treat links, facets, and aliases as retrieval metadata. They can narrow candidates but cannot establish record identity, membership, containment, or continuation on their own.

## Backfill

- Keep source discovery, private staging, reviewed plans, and live Worklog writes as separate phases. Inventory and extraction must not mutate the live Worklog.
- Match staged candidates against existing records before proposing creates, containment, or deduplication. Preserve source keys and content digests so repeated runs are resumable and idempotent.
- Treat proposed merges, parents, projects, and Workstreams as review items. Never infer approval from similarity, a prior command, or an agent recommendation.
- Do not import staged history without explicit approval of the current plan digest. Freezing a plan records its reviewed state; it does not itself authorise import.
- Load the backfill view and the single relevant operation contract instead of the routine capture contract when working with historical staging.

## Record choice

- Use an Investigation to answer a question or reduce uncertainty.
- Use a Decision for a choice, commitment, rejection, or deferral. Agent recommendations remain `proposed`; mark a decision `accepted` only when explicit authority exists and record that authority.
- Use a Work Item for substantive execution or delivery. A ticket reference is optional; do not invent one.
- Link related records rather than merging distinct investigations, decisions, or work items.

## Content and safety

Capture the concise objective or question, material findings, rationale, outcome, validation, limitations, blockers, and remaining work. Record material checkpoints, not transcripts. Reference evidence by stable path, URL, identifier, version, or digest.

Never store credential values, private keys, raw environment files, chat transcripts, large tool output, attachments, copied source files, or generated application data. Logging does not broaden authority to modify code, external systems, tickets, or repositories.

## Contract discovery

Protocol v5 is additive: existing commands and previously valid records remain supported. `agent-worklog guidance` emits a bounded core view; use `--view capture --type <record-type>` for routine writes and load retrieval, hierarchy, delegation, projects, or backfill views only when that concern is active. Each bounded view carries the protocol digest and may be cached until the digest changes. Use `--view full` only for protocol maintenance or auditing.

Routine capture should require no more than compact guidance, `resolve`, and `checkpoint`. Do not call `capabilities`, command help, or full JSON Schema contracts during a familiar capture. Use `agent-worklog capabilities` only when supported operations are uncertain. Inspect one operation contract only when a bounded view is insufficient for a genuinely unfamiliar payload or operation.
