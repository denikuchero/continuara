# MCP memory maintenance contract

Connect the project-scoped client through the cabinet's generated command.
See [self-hosting](self-hosting.md) and the [maintenance contract](memory-maintenance.md).

In rc54, tools/list includes `memory_get`, `memory_maintenance_get` and
`memory_maintenance_apply`; discovery is filtered by existing memory read/write
scopes. REST and MCP resolve the project through the authenticated principal.
Restart an existing harness session if it caches tool schemas.

Begin with `context_packet_get`. Follow required_reads and truncated flags before
depending on omitted content. Page `memory_get` with the first page's version.
At milestones inspect one queue page, retain its next_cursor, check evidence, and
apply changes with expected_version and an idempotency key. Never count retrieval
as independent evidence or physical deletion as routine forgetting.

Client/launcher protocol compatibility floor remains rc2; older clients can
transport the new tools but agents must respect the expanded response metadata.
The backend schema is 45. Existing source/history data is retained by additive migration.
