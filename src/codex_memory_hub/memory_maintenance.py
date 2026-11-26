"""Deterministic memory eligibility and bounded, harness-owned maintenance.

No model calls, background source downloads, or physical history deletion.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .models import ResourceCreate, _validate_timestamp


MIGRATION = (
    "ALTER TABLE memories ADD COLUMN context_tier TEXT NOT NULL DEFAULT 'auto' CHECK(context_tier IN ('auto','cold'))",
    "ALTER TABLE memories ADD COLUMN protected INTEGER NOT NULL DEFAULT 0 CHECK(protected IN (0,1))",
    "ALTER TABLE memories ADD COLUMN cool_after_days INTEGER NOT NULL DEFAULT 90 CHECK(cool_after_days BETWEEN 0 AND 3650)",
    "ALTER TABLE memories ADD COLUMN valid_until TEXT",
    "ALTER TABLE memories ADD COLUMN review_after TEXT",
    "ALTER TABLE memories ADD COLUMN last_verified_at TEXT",
    "ALTER TABLE memories ADD COLUMN last_applied_at TEXT",
    "ALTER TABLE memories ADD COLUMN applied_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE memory_revisions ADD COLUMN maintenance_metadata TEXT NOT NULL DEFAULT '{}'",
    "CREATE INDEX memories_review_due ON memories(project_id,review_after,id)",
    # Propagate time-based eligibility without granting recipients access to source rows.
    "ALTER TABLE shared_knowledge ADD COLUMN valid_until TEXT",
    "ALTER TABLE shared_knowledge ADD COLUMN review_after TEXT",
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def instant(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def source_root(value: str | None) -> str | None:
    # Exact document identity, never a prefix match (a.md is not a.md.backup).
    return value.split('#', 1)[0] if value else value


def eligibility_sql(alias: str = '') -> str:
    p = alias + '.' if alias else ''
    return (f"{p}status IN ('active','confirmed') AND {p}deleted_at IS NULL "
            f"AND ({p}valid_until IS NULL OR {p}valid_until>?) "
            f"AND ({p}review_after IS NULL OR {p}review_after>?)")


def dependency_sql(alias='memories'):
    """Reject ineligible ancestors, including clock expiry without a running worker."""
    return f"""NOT EXISTS (
      WITH RECURSIVE ancestors(id) AS (
        SELECT CASE WHEN e.relation='depends_on' THEN e.to_memory_id ELSE e.from_memory_id END
        FROM memory_edges e WHERE e.project_id={alias}.project_id AND
          ((e.relation='depends_on' AND e.from_memory_id={alias}.id) OR
           (e.relation IN ('supports','resulted_in') AND e.to_memory_id={alias}.id))
        UNION
        SELECT CASE WHEN e.relation='depends_on' THEN e.to_memory_id ELSE e.from_memory_id END
        FROM memory_edges e JOIN ancestors a ON
          (e.relation='depends_on' AND e.from_memory_id=a.id) OR
          (e.relation IN ('supports','resulted_in') AND e.to_memory_id=a.id)
        WHERE e.project_id={alias}.project_id
      ) SELECT 1 FROM memories dependency JOIN ancestors a ON dependency.id=a.id
        WHERE dependency.project_id={alias}.project_id AND
        (dependency.deleted_at IS NOT NULL OR dependency.status NOT IN ('active','confirmed') OR
         (dependency.valid_until IS NOT NULL AND dependency.valid_until<=?) OR
         (dependency.review_after IS NOT NULL AND dependency.review_after<=?))
    )"""


def lineage_deadlines(conn, project_id, memory_id):
    row = conn.execute("""WITH RECURSIVE lineage(id) AS (
        SELECT ? UNION SELECT CASE WHEN e.relation='depends_on' THEN e.to_memory_id ELSE e.from_memory_id END
        FROM memory_edges e JOIN lineage a ON
          (e.relation='depends_on' AND e.from_memory_id=a.id) OR
          (e.relation IN ('supports','resulted_in') AND e.to_memory_id=a.id)
        WHERE e.project_id=?
      ) SELECT min(m.valid_until) AS valid_until,min(m.review_after) AS review_after
        FROM memories m JOIN lineage a ON m.id=a.id WHERE m.project_id=?""",(memory_id,project_id,project_id)).fetchone()
    return row['valid_until'],row['review_after']


def effective_state(conn, row):
    result = state(row)
    if result['eligible'] and not conn.execute('SELECT id FROM memories WHERE project_id=? AND id=? AND '+dependency_sql(),
            (row['project_id'],row['id'],now(),now())).fetchone():
        result.update(eligible=False,exclusion_reason='dependency_unverified')
    return result


def state(row: dict) -> dict:
    time = datetime.now(timezone.utc)
    reason = None
    if row.get('deleted_at'):
        reason = 'deleted'
    elif row['status'] not in ('active', 'confirmed'):
        reason = row['status']
    elif instant(row.get('valid_until')) and instant(row['valid_until']) <= time:
        reason = 'expired'
    elif instant(row.get('review_after')) and instant(row['review_after']) <= time:
        reason = 'review_due'
    protected = bool(row.get('protected')) or row['kind'] in ('decision', 'procedure')
    age = instant(row.get('last_applied_at') or row.get('created_at'))
    days = row.get('cool_after_days', 90)
    cold = not protected and (row.get('context_tier') == 'cold' or bool(days and age and age < time-timedelta(days=days)))
    return {'eligible': reason is None, 'exclusion_reason': reason,
            'context_tier': 'cold' if cold else 'auto', 'protected': protected}


class MemoryRead(BaseModel):
    memory_id: str = Field(min_length=1, max_length=100)
    offset: int = Field(default=0, ge=0, le=50_000)
    limit: int = Field(default=2000, ge=1, le=8000)
    expected_version: int | None = Field(default=None, ge=1)

    @model_validator(mode='after')
    def pin_pages(self):
        if self.offset and self.expected_version is None:
            raise ValueError('continuation pages require expected_version')
        return self


class MaintenanceQuery(BaseModel):
    after: str = Field(default='', max_length=100)
    limit: int = Field(default=10, ge=1, le=30)


class MaintenanceApply(BaseModel):
    memory_id: str = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=1)
    action: Literal['verify', 'review', 'cool', 'warm', 'archive', 'applied']
    reason: str = Field(min_length=1, max_length=1000)
    evidence: str = Field(min_length=1, max_length=2000)
    source_version: int | None = Field(default=None, ge=1)
    review_after: str | None = None
    idempotency_key: str | None = Field(default=None,min_length=8,max_length=128)

    @field_validator('evidence')
    @classmethod
    def safe_evidence(cls, value):
        return ResourceCreate.safe_locator(value)

    @field_validator('review_after')
    @classmethod
    def timestamp(cls, value):
        value = _validate_timestamp(value, 'review_after')
        if value and instant(value) <= datetime.now(timezone.utc):
            raise ValueError('review_after must be in the future')
        return value


class MemoryMaintenance:
    def __init__(self, store):
        self.store = store

    def read(self, project_id, data: MemoryRead):
        from .store import ConflictError
        row = self.store.get_memory(project_id, data.memory_id)
        if not row:
            raise ValueError('memory not found')
        if data.expected_version is not None and row['version'] != data.expected_version:
            raise ConflictError('memory version changed; restart paginated read')
        body = row['body']
        end = min(len(body), data.offset + data.limit)
        return {k: row.get(k) for k in ('id', 'title', 'kind', 'status', 'version', 'subject_key', 'source_ref')} | {
            'body': body[data.offset:end], 'offset': data.offset, 'original_chars': len(body),
            'truncated': data.offset > 0 or end < len(body), 'next_offset': end if end < len(body) else None,
            'eligibility': row['eligibility'], 'read_is_not_verification': True}

    def queue(self, project_id, data: MaintenanceQuery):
        # Scan one keyset page; never let an old first page starve later records.
        with self.store.db.connect() as conn:
            rows = conn.execute('SELECT * FROM memories WHERE project_id=? AND deleted_at IS NULL AND id>? ORDER BY id LIMIT ?',
                                (project_id, data.after, data.limit+1)).fetchall()
            items = []
            for raw in rows[:data.limit]:
                row = dict(raw)
                s = effective_state(conn,row)
                if row['status'] in ('archived', 'superseded'):
                    continue
                if not s['eligible'] or s['context_tier'] == 'cold':
                    items.append({k: row.get(k) for k in ('id', 'title', 'version', 'review_after', 'valid_until','applied_count','last_applied_at','last_verified_at')} | {
                        'reason': s['exclusion_reason'] or 'cold', 'protected': s['protected'],
                        'next_action': 'read and verify evidence before applying a versioned maintenance action'})
        return {'items': items, 'next_cursor': rows[data.limit-1]['id'] if len(rows)>data.limit else None,
                'scanned': min(len(rows),data.limit), 'mutated': False, 'worker': 'external_harness'}

    def apply(self, project_id, actor, data: MaintenanceApply):
        return self.store.idempotent_mutation(project_id,actor,'memory.maintenance',data.idempotency_key,
            data.model_dump(),lambda:self._apply(project_id,actor,data))

    def _apply(self, project_id, actor, data: MaintenanceApply):
        from .store import ConflictError
        with self.store.db.connect() as conn:
            lock = ' FOR UPDATE' if self.store.db.backend == 'postgres' else ''
            if not lock:
                conn.execute('BEGIN IMMEDIATE')
            # Match resource invalidation's resource -> memory lock ordering.
            source = None
            if data.action=='verify':
                before = conn.execute('SELECT source_ref FROM memories WHERE project_id=? AND id=?',(project_id,data.memory_id)).fetchone()
                if before and before['source_ref']:
                    source = conn.execute('SELECT * FROM resources WHERE project_id=? AND locator=?'+lock,
                                          (project_id,source_root(before['source_ref']))).fetchone()
            raw = conn.execute('SELECT * FROM memories WHERE project_id=? AND id=? AND deleted_at IS NULL'+lock,
                               (project_id,data.memory_id)).fetchone()
            if not raw:
                raise ValueError('memory not found')
            row = dict(raw)
            if row['version'] != data.expected_version:
                raise ConflictError('stale memory version')
            s = effective_state(conn,row)
            if row['status'] in ('archived','superseded'):
                raise ConflictError('historical knowledge is terminal; create a reviewed replacement')
            if data.action in ('cool','archive') and s['protected']:
                raise ConflictError('protected knowledge cannot be automatically cooled or archived')
            timestamp = now()
            fields = {}
            if data.action == 'verify':
                if s['exclusion_reason'] == 'expired':
                    raise ConflictError('expired knowledge needs a replacement, not reactivation')
                # Serialize against the source writer. A changed source version is never accepted.
                if row.get('source_ref'):
                    if not source or data.source_version != source['version'] or source['deleted_at'] or source['status']=='archived':
                        raise ConflictError('current source version is required for verification')
                if not conn.execute('SELECT id FROM memories WHERE project_id=? AND id=? AND '+dependency_sql(),
                                    (project_id,data.memory_id,timestamp,timestamp)).fetchone():
                    raise ConflictError('dependency requires re-verification first')
                fields = {'status':'confirmed', 'last_verified_at':timestamp, 'review_after':data.review_after}
            elif data.action == 'review':
                fields = {'status':'unverified', 'review_after':timestamp}
            elif data.action in ('cool','warm'):
                fields = {'context_tier':'cold' if data.action=='cool' else 'auto'}
                if data.action=='warm':
                    fields['cool_after_days'] = 0
            elif data.action == 'archive':
                fields = {'status':'archived'}
            elif data.action == 'applied':
                if not s['eligible']:
                    raise ConflictError('ineligible knowledge cannot be marked applied')
                fields = {'last_applied_at':timestamp, 'applied_count':row['applied_count']+1}
            # Application evidence does not change confidence, semantic updated_at or source verification.
            assignments = ','.join(f'{key}=?' for key in fields)
            conn.execute(f'UPDATE memories SET {assignments},version=version+1 WHERE project_id=? AND id=?',
                         (*fields.values(),project_id,data.memory_id))
            self.store._snapshot_memory(conn,data.memory_id,actor,'maintenance.'+data.action)
            if data.action in ('archive','review'):
                self.store._invalidate_memory_dependents(conn,project_id,data.memory_id,actor)
            self.store._activity(conn,project_id,'decision',data.memory_id,'memory.maintenance',
                                 data.model_dump(),actor)
        return self.read(project_id,MemoryRead(memory_id=data.memory_id,limit=2000))


def bounded_context(payload: dict, max_chars: int = 12000) -> dict:
    """Keep legacy keys; mark excerpts and expose exact reads, never silent clipping."""
    payload['budget'] = {'max_chars':max_chars,'actual_chars':0}
    payload['required_reads'] = []
    payload['context_complete'] = True
    size = lambda: len(json.dumps(payload,ensure_ascii=False,separators=(',',':')))
    if size() <= max_chars-30:
        payload['budget']['actual_chars'] = size()
        payload['budget']['actual_chars'] = size()
        return payload
    for section in ('memories','tasks'):
        payload[section] = [dict(row) for row in payload[section]]
        for row in payload[section]:
            original = {key:len(value) for key,value in row.items() if isinstance(value,str)}
            for key,length in original.items():
                if length > 500:
                    row[key] = row[key][:500]
                    row['truncated'] = True
            if row.get('truncated'):
                row['original_chars'] = original
                row['read_tool'] = 'memory_get' if section=='memories' else 'task_workflow_get'
                payload['required_reads'].append(row['read_tool'])
                payload['context_complete'] = False
    while size() > max_chars-30 and (payload['tasks'] or payload['memories']):
        section = 'tasks' if payload['tasks'] else 'memories'
        payload[section].pop()
        payload['context_complete'] = False
        payload['omitted_items'] = payload.get('omitted_items',0)+1
    payload['required_reads'] = sorted(set(payload['required_reads']))
    payload['budget']['actual_chars'] = size()
    payload['budget']['actual_chars'] = size()
    return payload
