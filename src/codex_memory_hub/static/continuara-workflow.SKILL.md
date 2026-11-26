---
name: continuara-workflow
description: Use Continuara durable project state for substantive repository work, handoffs, resumable multi-step tasks, project decisions, and verified closeout.
---

# Continuara workflow

For `checkpoint_create.touched_resources`, prefer resource objects such as
`[{"path":"src/app.py"}]`. Servers from rc53 also accept path strings and mixed
lists, normalizing strings to objects. Use at most 200 entries; these references
do not read or import files. Refresh `tools/list` if a harness caches an older schema.

Resolve the repository from `.continuara/config.json`; do not guess a project slug. Read `AGENTS.md` for repository rules. Canonical documentation normally lives under `docs/`, dated implementation records under `docs/changes/`, and release summaries in `CHANGELOG.md`. Use paths declared in `.continuara/config.json` when a repository overrides these defaults.

When Continuara MCP tools are available, start substantive work with `continuara.context_packet_get` without a focus task, normally with `max_chars=4000`; it already contains current Project Instructions. Call `project_instructions` separately only when explicitly needed. If earlier decisions or evidence may change the result, use `continuara.memory_recall` with a precise query.

If a Context Packet reports `context_complete=false`, perform its required reads
before acting on potentially truncated policy or task requirements. An automatic
workspace policy page with `policies_next_offset` requires another `workspace_context_get`
with that `policies_offset`, until null. Do not skip remaining mandatory policies. An automatic
focus is a suggestion; the user's current assigned task takes precedence.

For shared work, also read one bounded `workspace_inbox_get(limit=5)` when the
credential has a portable profile, and `knowledge_changes_get(limit=10)`.
Read `knowledge_shared_get` with the current question before asking an author for
already published knowledge. The author need not be online. During active work check
changes at milestones and before dependent deployment or other consequential action.
After processing a delivered change page, acknowledge its `next_cursor` using
`knowledge_changes_get(after=next_cursor, acknowledge=true)`; process any newly
returned items before acknowledging those. Never treat an event pointer as access.
Resolve external sources using the harness's authorized connector; unavailable sources
are explicit gaps, not verified instructions.

Publish only confirmed keyed knowledge through an enabled owner-approved audience
from `publication_rules_get`, using `knowledge_publish`. Local notes and full
transcripts are never automatically shared. When source knowledge changes, its old
publication becomes stale; explicitly publish the verified replacement using the
current outgoing publication version. Publication does not confer execution rights.
If an addressed agent is offline, retain a pending request and report waiting for its
next session. Do not claim the MCP service starts a model or guarantees a response.

When the project has multiple participants or work may have been assigned between
sessions, call one bounded `attention_inbox_get` before choosing work. Treat addressed
Requests as internal mail: acknowledge or answer them through their typed lifecycle,
not by saving the conversation as Memory. The inbox is a projection, so update the
underlying Request, WorkItem, Resource or Knowledge item rather than trying to edit
the inbox itself.

Continuara is agent-first. Humans govern agents and access but are not ordinary work
participants. Before delegating, call `agent_directory`, choose an active stable
`subject_ref`, assign the WorkItem to that reference and send the bounded instruction
with `request_create`. The receiving agent acknowledges or answers through
`request_transition`; do not invent a chat, human recipient or raw credential address.

Infer the WorkItem and documentation impact from the user's actual requested outcome; do not require separate commands to create tasks or update knowledge. Inspect existing work to resume or create the appropriate card yourself. At meaningful verified changes (features, services, deployment, requirements), use continuara-documentation to update living project pages. On a new project, establish only orientation supported by available evidence; unknowns remain explicit. Do not create a page for every task or copy task deliverables into documentation.

For multi-step work, use `task_list`/`task_create`/`task_update` to create or resume a WorkItem, then `run_start`. Keep `progress_summary` plus `next_step` restart-ready. Use `checkpoint_create` at meaningful milestones and before handoff or compaction. Register safe repository artifacts with `resource_save`. Complete finished work with `work_item_closeout`, then `run_finish`.

After every task, before closeout or the final handoff, assess the user's project documentation and Knowledge, not just Continuara's own help pages. This includes accepted user corrections and requirements, configuration changes, small fixes and investigation outcomes, not only new features or deployment. No separate documentation request is needed. Load continuara-documentation when the assessment finds a relevant change; update existing topics and supersede changed accepted claims. Do not create pages or rewrite unchanged text merely to satisfy this check.

For every supported closeout send documentation_review: updated with read-back page versions, none with a concrete no-impact reason, or deferred with the missing evidence/permission and an explicit next action. Do not omit the receipt merely because the server accepts legacy clients. On an older schema, put the same bounded assessment and safe references in supported closeout fields. Tasks without a card still receive the impact check; do not create a card solely to record no impact. Respect explicit read-only/local-only instructions: retain pending synchronization instead of expanding write authority. Task completion is not proof of deployment; full reports and source copies remain external.

Use `product_feedback_submit` for a Continuara product defect or improvement rather than mixing it into project work. If MCP tools are absent or unavailable, run the installed launcher with `--status`, state the result once, and continue from the repository binding, `AGENTS.md`, relevant canonical docs, change records and changelog. Do not claim that remote state, checkpoints, documents or closeout were saved while degraded. Direct connection, update and repair requests to the `continuara-connection` skill. Never substitute another memory service.

Continuara stores bounded durable state, not chats or source documents. Save only reusable facts, decisions, procedures, evidence, lessons and outcomes. Never store secrets, credentials, personal data, raw logs or complete transcripts. The installed credential is project-bound; never guess or switch the project.

Project state is dynamic. When an accepted fact, architectural decision, rule or
procedure changes, first recall the existing claim and use `memory_supersede`; never
publish a conflicting current claim beside it with `memory_save`. Give governed
claims a stable lowercase `subject_key` so the service can reject a
second current truth while keeping `unverified` hypotheses separate. Update
`project_config_update` as well only when the change is an always-applicable agent
rule. Update the existing Project Guide page when canonical orientation changed, and
the repository's canonical docs when their contract changed. Checkpoints are dated
execution snapshots: current WorkItem fields and current project instructions win if
they conflict. `unverified`, `superseded` and `archived` Knowledge is review/history,
not default resumption context.
