"""Explicit publication projections. Source memory stays behind its project boundary."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field


class PublicationRule(BaseModel):
    target_project: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=120)
    enabled: bool = True


class KnowledgePublish(BaseModel):
    memory_id: str = Field(min_length=1, max_length=100)
    rule_id: str = Field(min_length=1, max_length=100)
    expected_version: int = Field(default=0, ge=0)


class KnowledgeRead(BaseModel):
    query: str = Field(default="", max_length=500)
    limit: int = Field(default=10, ge=1, le=20)
    outgoing: bool = False


class KnowledgeChanges(BaseModel):
    after: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)
    acknowledge: bool = False


TABLES = (
    """CREATE TABLE publication_rules (
       id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
       target_project_id TEXT NOT NULL REFERENCES projects(id), title TEXT NOT NULL,
       enabled INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL, updated_at TEXT NOT NULL,
       UNIQUE(project_id,target_project_id))""",
    """CREATE TABLE shared_knowledge (
       id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
       target_project_id TEXT NOT NULL REFERENCES projects(id), rule_id TEXT NOT NULL REFERENCES publication_rules(id),
       subject_key TEXT NOT NULL, source_memory_id TEXT NOT NULL REFERENCES memories(id), source_version INTEGER NOT NULL,
       title TEXT NOT NULL, body TEXT NOT NULL, kind TEXT NOT NULL, source_ref TEXT,
       status TEXT NOT NULL, version INTEGER NOT NULL, published_by TEXT NOT NULL, updated_at TEXT NOT NULL,
       UNIQUE(rule_id,subject_key))""",
    """CREATE TABLE knowledge_changes (
       sequence INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL REFERENCES projects(id),
       publication_id TEXT NOT NULL REFERENCES shared_knowledge(id), version INTEGER NOT NULL,
       reason TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE knowledge_receipts (
       project_id TEXT NOT NULL REFERENCES projects(id), principal_id TEXT NOT NULL,
       sequence INTEGER NOT NULL, delivered_sequence INTEGER NOT NULL DEFAULT 0,
       PRIMARY KEY(project_id,principal_id))""",
    "CREATE INDEX shared_knowledge_target ON shared_knowledge(target_project_id,status,updated_at)",
    "CREATE INDEX knowledge_changes_target ON knowledge_changes(project_id,sequence)",
)

SQLITE_TRIGGERS = (
    """CREATE TRIGGER publication_changed AFTER UPDATE ON shared_knowledge BEGIN
       INSERT INTO knowledge_changes(project_id,publication_id,version,reason,created_at)
       VALUES(NEW.target_project_id,NEW.id,NEW.version,NEW.status,NEW.updated_at); END""",
    """CREATE TRIGGER publication_created AFTER INSERT ON shared_knowledge BEGIN
       INSERT INTO knowledge_changes(project_id,publication_id,version,reason,created_at)
       VALUES(NEW.target_project_id,NEW.id,NEW.version,NEW.status,NEW.updated_at); END""",
    """CREATE TRIGGER publication_source_changed AFTER UPDATE ON memories BEGIN
       UPDATE shared_knowledge SET status='stale',version=version+1,updated_at=NEW.updated_at
       WHERE source_memory_id=NEW.id AND status='active' AND
       (NEW.version<>OLD.version OR NEW.status<>OLD.status OR NEW.deleted_at IS NOT NULL); END""",
    """CREATE TRIGGER publication_rule_changed AFTER UPDATE ON publication_rules BEGIN
       UPDATE shared_knowledge SET status='revoked',version=version+1,updated_at=NEW.updated_at
       WHERE rule_id=NEW.id AND NEW.enabled=0 AND status<>'revoked'; END""",
)

POSTGRES = tuple(s.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY") for s in TABLES) + (
    """CREATE FUNCTION continuara_publication_event() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
       SET search_path=pg_catalog,public AS $$ BEGIN
       INSERT INTO knowledge_changes(project_id,publication_id,version,reason,created_at)
       VALUES(NEW.target_project_id,NEW.id,NEW.version,NEW.status,NEW.updated_at); RETURN NEW; END $$""",
    "CREATE TRIGGER publication_changed AFTER INSERT OR UPDATE ON shared_knowledge FOR EACH ROW EXECUTE FUNCTION continuara_publication_event()",
    """CREATE FUNCTION continuara_publication_stale() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
       SET search_path=pg_catalog,public AS $$ BEGIN
       UPDATE shared_knowledge SET status='stale',version=version+1,updated_at=NEW.updated_at
       WHERE source_memory_id=NEW.id AND status='active' AND
       (NEW.version<>OLD.version OR NEW.status<>OLD.status OR NEW.deleted_at IS NOT NULL); RETURN NEW; END $$""",
    "CREATE TRIGGER publication_source_changed AFTER UPDATE ON memories FOR EACH ROW EXECUTE FUNCTION continuara_publication_stale()",
    """CREATE FUNCTION continuara_publication_revoke() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
       SET search_path=pg_catalog,public AS $$ BEGIN
       UPDATE shared_knowledge SET status='revoked',version=version+1,updated_at=NEW.updated_at
       WHERE rule_id=NEW.id AND NEW.enabled=0 AND status<>'revoked'; RETURN NEW; END $$""",
    "CREATE TRIGGER publication_rule_changed AFTER UPDATE ON publication_rules FOR EACH ROW EXECUTE FUNCTION continuara_publication_revoke()",
    "ALTER TABLE publication_rules ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE publication_rules FORCE ROW LEVEL SECURITY",
    "CREATE POLICY publication_rules_project ON publication_rules USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
    "ALTER TABLE shared_knowledge ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE shared_knowledge FORCE ROW LEVEL SECURITY",
    "CREATE POLICY shared_knowledge_read ON shared_knowledge FOR SELECT USING (continuara_can_project(project_id) OR (status='active' AND continuara_can_project(target_project_id)))",
    "CREATE POLICY shared_knowledge_insert ON shared_knowledge FOR INSERT WITH CHECK (continuara_can_project(project_id))",
    "CREATE POLICY shared_knowledge_update ON shared_knowledge FOR UPDATE USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
    "ALTER TABLE knowledge_changes ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE knowledge_changes FORCE ROW LEVEL SECURITY",
    "CREATE POLICY knowledge_changes_read ON knowledge_changes FOR SELECT USING (continuara_can_project(project_id))",
    "ALTER TABLE knowledge_receipts ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE knowledge_receipts FORCE ROW LEVEL SECURITY",
    """CREATE POLICY knowledge_receipts_principal ON knowledge_receipts USING (continuara_can_project(project_id) AND
       principal_id=COALESCE(NULLIF(current_setting('continuara.token_id',true),''),NULLIF(current_setting('continuara.session_id',true),'')))
       WITH CHECK (continuara_can_project(project_id) AND
       principal_id=COALESCE(NULLIF(current_setting('continuara.token_id',true),''),NULLIF(current_setting('continuara.session_id',true),'')))""",
)


class SharedKnowledge:
    def __init__(self, store):
        self.store = store
        self.db = store.db

    def rules(self, project_id: str):
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM publication_rules WHERE project_id=? ORDER BY title LIMIT 100", (project_id,)).fetchall()]

    def rule_save(self, project_id: str, actor: str, data: PublicationRule):
        source = self.store.get_project(actor, project_id)
        target = self.store.get_project(actor, data.target_project)
        if not source or not target or source["organization_id"] != target["organization_id"] or not all(
            self.store.user_can(actor, p["id"], "project:manage") for p in (source, target)
        ):
            raise ValueError("Both publication boundaries require project management access in the same workspace")
        now = datetime.now(timezone.utc).isoformat()
        with self.db.connect() as conn:
            conn.execute("""INSERT INTO publication_rules(id,project_id,target_project_id,title,enabled,created_by,updated_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(project_id,target_project_id)
                DO UPDATE SET title=excluded.title,enabled=excluded.enabled,updated_at=excluded.updated_at""",
                (str(uuid.uuid4()), project_id, target["id"], data.title, int(data.enabled), actor, now))
        return self.rules(project_id)

    def publish(self, project_id: str, actor: str, data: KnowledgePublish):
        from .store import ConflictError
        from .memory_maintenance import effective_state, lineage_deadlines
        now = datetime.now(timezone.utc).isoformat()
        with self.db.connect() as conn:
            lock = " FOR UPDATE" if self.db.backend == "postgres" else ""
            rule = conn.execute("SELECT * FROM publication_rules WHERE id=? AND project_id=? AND enabled=1" + lock, (data.rule_id, project_id)).fetchone()
            memory = conn.execute("SELECT * FROM memories WHERE id=? AND project_id=? AND status='confirmed' AND deleted_at IS NULL" + lock, (data.memory_id, project_id)).fetchone()
            if not rule or not memory or not memory["subject_key"]:
                raise ValueError("Publish requires an enabled audience rule and confirmed keyed knowledge")
            if not effective_state(conn,dict(memory))['eligible']:
                raise ValueError('expired or review-due knowledge cannot be published')
            if len(memory["body"]) > 6000 or len(memory["title"]) > 240:
                raise ValueError("Publish a bounded conclusion (body <= 6000, title <= 240); keep full artifacts external")
            if memory['source_ref']:
                from .models import ResourceCreate
                ResourceCreate.safe_locator(memory['source_ref'])
            old = conn.execute("SELECT * FROM shared_knowledge WHERE rule_id=? AND subject_key=?", (rule["id"], memory["subject_key"])).fetchone()
            if old and old["source_memory_id"] == memory["id"] and old["source_version"] == memory["version"] and old["status"] == "active":
                return dict(old)  # Retry of the same publication is inert.
            if (old["version"] if old else 0) != data.expected_version:
                raise ConflictError("publication version conflict; read current publication before replacing")
            valid_until,review_after = lineage_deadlines(conn,project_id,memory['id'])
            values = (memory["id"], memory["version"], memory["title"], memory["body"], memory["kind"], memory["source_ref"], valid_until,review_after,actor, now)
            if old:
                cur = conn.execute("""UPDATE shared_knowledge SET source_memory_id=?,source_version=?,title=?,body=?,kind=?,source_ref=?,valid_until=?,review_after=?,
                    published_by=?,updated_at=?,status='active',version=version+1 WHERE id=? AND version=?""", values + (old["id"], data.expected_version))
                if cur.rowcount != 1:
                    raise ConflictError("publication version conflict")
                key = old["id"]
            else:
                key = str(uuid.uuid4())
                conn.execute("""INSERT INTO shared_knowledge(id,project_id,target_project_id,rule_id,subject_key,
                    source_memory_id,source_version,title,body,kind,source_ref,valid_until,review_after,published_by,updated_at,status,version)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',1)""", (key, project_id, rule["target_project_id"], rule["id"], memory["subject_key"]) + values)
            return dict(conn.execute("SELECT * FROM shared_knowledge WHERE id=?", (key,)).fetchone())

    def read(self, project_id: str, data: KnowledgeRead, outgoing=False):
        outgoing = outgoing or data.outgoing
        field = "project_id" if outgoing else "target_project_id"
        time = datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
        deadlines = () if outgoing else (time,time)
        with self.db.connect() as conn:
            rows = conn.execute(f"""SELECT id,subject_key,title,body,kind,source_ref,source_version,status,version,updated_at
                {',source_memory_id' if outgoing else ''}
                FROM shared_knowledge WHERE {field}=? AND (?='' OR lower(title) LIKE ? OR lower(body) LIKE ?)
                {' ' if outgoing else "AND status='active' AND (valid_until IS NULL OR valid_until>?) AND (review_after IS NULL OR review_after>?)"} ORDER BY updated_at DESC,id LIMIT ?""",
                (project_id, data.query, '%' + data.query.lower() + '%', '%' + data.query.lower() + '%', *deadlines,data.limit)).fetchall()
        return [dict(r) for r in rows]

    def changes(self, project_id: str, principal: str, data: KnowledgeChanges):
        with self.db.connect() as conn:
            receipt = conn.execute("SELECT sequence,delivered_sequence FROM knowledge_receipts WHERE project_id=? AND principal_id=?", (project_id, principal)).fetchone()
            acknowledged = receipt["sequence"] if receipt else 0
            delivered = receipt["delivered_sequence"] if receipt else 0
            if data.acknowledge:
                if not data.after or data.after > delivered:
                    raise ValueError("Acknowledge only a previously delivered next_cursor using after")
                acknowledged = max(acknowledged, data.after)
            after = max(data.after, acknowledged)
            rows = conn.execute("""SELECT sequence,publication_id,version,reason,created_at FROM knowledge_changes
                WHERE project_id=? AND sequence>? ORDER BY sequence LIMIT ?""", (project_id, after, data.limit + 1)).fetchall()
            items = [dict(r) for r in rows[:data.limit]]
            cursor = items[-1]["sequence"] if items else after
            delivered = max(delivered, items[-1]['sequence'] if items else 0)
            conn.execute("""INSERT INTO knowledge_receipts(project_id,principal_id,sequence,delivered_sequence) VALUES(?,?,?,?)
                ON CONFLICT(project_id,principal_id) DO UPDATE SET
                sequence=MAX(knowledge_receipts.sequence,excluded.sequence),
                delivered_sequence=MAX(knowledge_receipts.delivered_sequence,excluded.delivered_sequence)""".replace("MAX(", "GREATEST(" if self.db.backend == "postgres" else "MAX("), (project_id, principal, acknowledged, delivered))
        return {"items": items, "next_cursor": cursor, "has_more": len(rows) > data.limit,
                "instruction": "Re-read current published knowledge before dependent work; event pointers grant no access."}
