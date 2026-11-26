# Governed memory maintenance

- Date: 2026-11-26
- Release: 2.9.0rc54; schema 45
- Status: verified release candidate
- Documentation review: updated README, memory model, maintenance and MCP contracts

## Why

Obsolete claims must not return as current knowledge. Rarely used knowledge should
leave startup context while remaining searchable. An external harness needs a bounded,
auditable maintenance interface without losing history.

## Changes and contracts

Additive migration 45 preserves existing records and provenance. Accepted keyed
claims cannot be rewritten in place; historical claims cannot be resurrected.
Source changes invalidate fragment references and dependent claims. Expiry and
review deadlines are checked at retrieval time, including inherited publication deadlines.
Soft cooling is independent from validity; decisions and procedures are protected.
Reading does not increase confidence or count as actual application.

New MCP tools `memory_get`, `memory_maintenance_get`, `memory_maintenance_apply`
match REST project authorization. Exact reads are version-pinned and bounded;
maintenance uses evidence locators, version checks and idempotency. Large legacy
recall results now explicitly report clipping and required reads.

## Verification

- 245 tests passed locally and in the standalone Docker test target.
- Compose, shell and JavaScript checks passed.
- Isolated PostgreSQL RLS, denied/expired/revoked/cross-project authorization passed.
- Browser registration, agent pairing, navigation and password login passed.
- A private production backup was restored to an isolated database and migrated
  from schema 44 to 45 with memory, revision, task and activity counts preserved.
- The hosted deployment reported rc54/schema45, healthy container and matching
  artifact hashes. Public REST/MCP smoke covered forgetting, dependency review,
  bounded reads, handoff and authorization. No private data is included here.

Reproduce on a disposable local deployment:

```sh
python scripts/verify-memory-maintenance.py --url http://localhost:8765 --register
```

Use the host port configured in your `.env`. This script creates synthetic
fixtures, archives its projects and revokes generated tokens. Registration mode
is for a disposable installation. Install project test dependencies first.

## Rollout and rollback

Back up PostgreSQL before upgrade and test restoration separately. Rebuild/restart
with the normal self-hosting Compose procedure; migration is additive. Hosted
rollout used a reviewed image, a final backup with application writes stopped,
and public verification after restart.

Prefer forward correction. Earlier binaries do not enforce the new policy;
a full rollback requires the matching old image and pre-migration backup, with
explicit reconciliation of writes made after cutover. Do not silently downgrade.

## Limits and follow-up

The server does not run a model or scheduler, fetch evidence, infer dependencies
from prose or delete history. Verification records the submitting agent's
attestation. External harnesses choose when to process the maintenance queue.
Model-driven consolidation and measured quality/token savings remain future work.
