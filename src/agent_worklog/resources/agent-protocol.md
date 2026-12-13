# Agent Worklog protocol

## Activation

Use the Worklog when the user explicitly asks to record or query work history, or when substantive multi-step work produces a durable investigation, decision, implementation outcome, blocker, or follow-up. Do not activate it for routine questions, trivial edits, or individual tool calls.

Load only one package-owned guide for the next operation. Routine capture is a capture guide, `record route-capture`, then `record checkpoint`. Routine reading is one operation guide followed by that operation. Cache guidance by its protocol digest and do not load capabilities, help, conceptual views, or JSON Schema when the operation guide is sufficient.

## Record choice

- Use a Work Item for substantive execution, delivery, or follow-up work.
- Use an Investigation for a question or uncertainty requiring an evidence-based conclusion.
- Use a Decision for a choice, commitment, rejection, or deferral and record its authority.
- Send only selectors that are actually known. Exact IDs never fall through, and multiple selectors must agree.
- Resume a unique routed match. Create only when routing says `create`. Ask the user when several candidates remain; if interaction is unavailable, save a pending checkpoint with the ambiguity and candidate IDs.
- Checkpoint material outcomes, decisions, blockers, validation, handoffs, and meaningful next steps. Batch related events; do not log each tool call.

## Retrieval and continuation

- Use `record query` for a deterministic collection, `record show` for one exact ID, and `record retrieve` for one record resolved from non-exact selectors.
- Start with IDs and stable references, then use scoped filters, and use text hints only as the final fallback. A semantic or text match suggests candidates; it never merges records or decides that work should continue.
- Treat `summary`, `resume`, `task`, `tree`, and `graph` as read models. Reading them never resumes or mutates work.
- Continue a cursor only with the same operation and selector set that produced it.

## Hierarchies

- Use `parent_record_id` only when a child has its own question, method, evidence, conclusion, deliverable, or lifecycle beneath an umbrella Investigation or Work Item.
- Decisions cannot be containment parents. Containment has one parent, cannot cycle, and cannot exceed the configured maximum depth.
- Use typed relationships such as `informs`, `implements`, `depends-on`, `supersedes`, or `continues` when the connection is not containment.
- Keep detailed evidence on the child and update the parent only with a concise synthesis that changes the parent outcome.

## Delegation and evidence

- Use the typed delegation payload for substantive delegated Work Items. Make ownership, scope, acceptance conditions, dependencies, allowed actions, and handoff state explicit.
- Link artifacts and evidence with stable references and digests. Do not copy file contents, transcripts, or large tool output into records.
- A delegated child may create its own children within the shared containment rules.

## Projects and workstreams

- Records may exist without projects or workstreams. Project memberships are explicit and may be `primary` or `related`.
- A workstream belongs to one or more registered active projects. A record assigned to a workstream must explicitly share at least one of those projects; either record-project role qualifies.
- Never infer registration or membership from a path, repository name, ticket namespace, label, facet, or conversation. When identity is uncertain, create a proposal for human approval or rejection.
- Registration, correction, merge, archival, proposal decisions, and invariant-affecting repairs require the expected revision or digest and interactive human confirmation where specified.
- Projects do not need to be archived. Archival is explicit, historical, and prevents new qualification; it is never inferred from inactivity.

## Backfill

- Backfill staging is isolated from canonical storage. Inventory, extraction, candidates, hierarchy, snapshot, discovery, proposals, decisions, readiness, and import are explicit phases.
- Plans are content-addressed by their current digest and are never frozen. Any staging change invalidates the prior digest.
- Only `backfill import` writes canonical records. It displays the exact plan and consequences, requires human `y` or `yes`, then revalidates the plan digest and live canonical snapshot before one atomic idempotent import.
- Historical V4→V5 staging conversion is a copy-only repository script, not a package operation.

## Content and safety

- Store concise durable state, not conversations. Preserve findings, rationale, outcomes, uncertainty, evidence references, validation, and remaining work.
- Never store secrets, credentials, private keys, tokens, passwords, or unnecessary personal data.
- Use expected revisions and idempotency keys exactly as the operation guide requires. An identical retry replays; a changed intent conflicts.
- Approval-sensitive actions require an interactive human response of `y` or `yes`. Caller names, process identity, piped input, and generic bypass flags are not authority.
- Read operations must remain read-only. Do not initialise, migrate, repair, bind sessions, or enable WAL while reading.
