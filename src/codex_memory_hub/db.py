from __future__ import annotations

import sqlite3
import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator, Protocol


_request_identity: ContextVar[dict[str, str] | None] = ContextVar("continuara_database_identity", default=None)
SQLITE_SCHEMA_VERSION = 45


SCHEMA = r"""
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_version (
  version INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS api_tokens (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  project_id TEXT REFERENCES projects(id) ON DELETE RESTRICT,
  subject_ref TEXT,
  name TEXT NOT NULL,
  secret_hash TEXT NOT NULL,
  scopes TEXT NOT NULL,
  last_used_at TEXT,
  expires_at TEXT,
  revoked_at TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY,
  owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  slug TEXT NOT NULL,
  name TEXT NOT NULL,
  instructions TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(owner_id, slug)
);

CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK(kind IN ('fact','decision','procedure','preference','lesson','note','evidence','outcome')),
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','unverified','confirmed','superseded','archived')),
  confidence REAL NOT NULL DEFAULT 0.5 CHECK(confidence >= 0 AND confidence <= 1),
  source_ref TEXT,
  tags TEXT NOT NULL DEFAULT '[]',
  subject_key TEXT,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS memories_project_time ON memories(project_id, updated_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
  title, body, tags, content='memories', content_rowid='rowid', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
  INSERT INTO memories_fts(rowid,title,body,tags) VALUES(new.rowid,new.title,new.body,new.tags);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
  INSERT INTO memories_fts(memories_fts,rowid,title,body,tags) VALUES('delete',old.rowid,old.title,old.body,old.tags);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
  INSERT INTO memories_fts(memories_fts,rowid,title,body,tags) VALUES('delete',old.rowid,old.title,old.body,old.tags);
  INSERT INTO memories_fts(rowid,title,body,tags) VALUES(new.rowid,new.title,new.body,new.tags);
END;

CREATE TABLE IF NOT EXISTS memory_edges (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  from_memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
  to_memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
  relation TEXT NOT NULL CHECK(relation IN ('supports','contradicts','supersedes','depends_on','resulted_in','applies_to','related_to')),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(project_id, from_memory_id, to_memory_id, relation),
  CHECK(from_memory_id <> to_memory_id)
);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  task_number INTEGER NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'backlog' CHECK(status IN ('backlog','ready','in_progress','blocked','done','cancelled')),
  priority INTEGER NOT NULL DEFAULT 2 CHECK(priority BETWEEN 0 AND 4),
  position REAL NOT NULL DEFAULT 0,
  progress_summary TEXT NOT NULL DEFAULT '',
  next_step TEXT NOT NULL DEFAULT '',
  result_summary TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(project_id, task_number)
);
CREATE INDEX IF NOT EXISTS tasks_board ON tasks(project_id, status, position, updated_at DESC);

CREATE TABLE IF NOT EXISTS task_events (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  event_type TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

INSERT OR IGNORE INTO schema_version(version) VALUES(1);
"""


SQLITE_TEAM_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS organizations (
  id TEXT PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS organization_memberships (
  organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK(role IN ('owner','admin','member','auditor')),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  PRIMARY KEY(organization_id,user_id)
);

CREATE TABLE IF NOT EXISTS teams (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  slug TEXT NOT NULL,
  name TEXT NOT NULL,
  created_by TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(organization_id,slug)
);

CREATE TABLE IF NOT EXISTS team_memberships (
  team_id TEXT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK(role IN ('manager','member')),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  PRIMARY KEY(team_id,user_id)
);

CREATE TABLE IF NOT EXISTS project_grants (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
  team_id TEXT REFERENCES teams(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK(role IN ('project_admin','editor','reviewer','viewer','auditor')),
  created_by TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  CHECK((user_id IS NOT NULL AND team_id IS NULL) OR (user_id IS NULL AND team_id IS NOT NULL)),
  UNIQUE(project_id,user_id),
  UNIQUE(project_id,team_id)
);

CREATE TABLE IF NOT EXISTS audit_events (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,
  actor_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  action TEXT NOT NULL,
  target_type TEXT NOT NULL,
  target_id TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE INDEX IF NOT EXISTS organization_memberships_user ON organization_memberships(user_id,organization_id);
CREATE INDEX IF NOT EXISTS team_memberships_user ON team_memberships(user_id,team_id);
CREATE INDEX IF NOT EXISTS project_grants_user ON project_grants(user_id,project_id);
CREATE INDEX IF NOT EXISTS project_grants_team ON project_grants(team_id,project_id);
CREATE INDEX IF NOT EXISTS audit_events_project_time ON audit_events(project_id,created_at DESC);
"""


SQLITE_AUTH_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS web_sessions (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  secret_hash TEXT NOT NULL,
  csrf_hash TEXT NOT NULL,
  user_agent TEXT,
  last_used_at TEXT,
  expires_at TEXT NOT NULL,
  revoked_at TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS web_sessions_user ON web_sessions(user_id,revoked_at,expires_at);
CREATE TABLE IF NOT EXISTS organization_invites (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK(role IN ('admin','member','auditor')),
  secret_hash TEXT NOT NULL,
  max_uses INTEGER NOT NULL DEFAULT 1 CHECK(max_uses BETWEEN 1 AND 100),
  uses INTEGER NOT NULL DEFAULT 0,
  expires_at TEXT NOT NULL,
  revoked_at TEXT,
  created_by TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS organization_invites_org ON organization_invites(organization_id,revoked_at,expires_at);
CREATE TABLE IF NOT EXISTS external_identities (
  provider TEXT NOT NULL,
  subject TEXT NOT NULL,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  provider_username TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  PRIMARY KEY(provider,subject),
  UNIQUE(provider,user_id)
);
CREATE INDEX IF NOT EXISTS external_identities_user ON external_identities(user_id);
"""

SQLITE_CONTEXT_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
  principal_id TEXT NOT NULL,
  harness TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running','completed','failed','cancelled')),
  metadata TEXT NOT NULL DEFAULT '{}',
  started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS runs_project_time ON runs(project_id,started_at DESC);
CREATE TABLE IF NOT EXISTS checkpoints (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
  sequence INTEGER NOT NULL CHECK(sequence > 0),
  trigger TEXT NOT NULL CHECK(trigger IN ('manual','context_threshold','milestone','handoff','pre_compaction')),
  context_usage TEXT NOT NULL DEFAULT '{}', current_goal TEXT NOT NULL, next_action TEXT NOT NULL,
  constraints TEXT NOT NULL DEFAULT '[]', task_tree TEXT NOT NULL DEFAULT '[]', current_work TEXT NOT NULL DEFAULT '',
  touched_resources TEXT NOT NULL DEFAULT '[]', discovered_relations TEXT NOT NULL DEFAULT '[]',
  errors_and_fixes TEXT NOT NULL DEFAULT '[]', runtime_state TEXT NOT NULL DEFAULT '{}',
  architecture_decisions TEXT NOT NULL DEFAULT '[]', notes TEXT NOT NULL DEFAULT '', source_event_cursor TEXT,
  created_by TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(run_id,sequence)
);
CREATE INDEX IF NOT EXISTS checkpoints_project_time ON checkpoints(project_id,created_at DESC);
CREATE TABLE IF NOT EXISTS context_retrievals (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  run_id TEXT REFERENCES runs(id) ON DELETE SET NULL, principal_id TEXT NOT NULL,
  query TEXT NOT NULL, focus_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
  budget TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS context_retrievals_project_time ON context_retrievals(project_id,created_at DESC);
CREATE TABLE IF NOT EXISTS context_retrieval_items (
  retrieval_id TEXT NOT NULL REFERENCES context_retrievals(id) ON DELETE CASCADE,
  source_type TEXT NOT NULL, source_id TEXT NOT NULL, section TEXT NOT NULL, reason TEXT NOT NULL, rank INTEGER NOT NULL,
  PRIMARY KEY(retrieval_id,source_type,source_id,section)
);
"""

SQLITE_WORK_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS activities (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  object_type TEXT NOT NULL CHECK(object_type IN ('project','work_item','run','checkpoint','decision','resource')),
  object_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}',
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS activities_project_time ON activities(project_id,created_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS activities_object_time ON activities(project_id,object_type,object_id,created_at DESC,id DESC);
CREATE TABLE IF NOT EXISTS lesson_proposals (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  work_item_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  source_activity_id TEXT NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL,
  body TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','accepted','rejected')),
  proposed_by TEXT NOT NULL,
  reviewed_by TEXT,
  review_note TEXT NOT NULL DEFAULT '',
  published_memory_id TEXT REFERENCES memories(id) ON DELETE SET NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  reviewed_at TEXT,
  UNIQUE(source_activity_id,ordinal)
);
CREATE INDEX IF NOT EXISTS lesson_proposals_project_status ON lesson_proposals(project_id,status,created_at DESC);
CREATE TABLE IF NOT EXISTS resources (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK(kind IN ('document','repository','url','artifact','reference')),
  title TEXT NOT NULL,
  locator TEXT NOT NULL,
  l0_abstract TEXT NOT NULL,
  l1_overview TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','stale','archived')),
  fingerprint TEXT,
  metadata TEXT NOT NULL DEFAULT '{}',
  created_by TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(project_id,locator)
);
CREATE INDEX IF NOT EXISTS resources_project_status ON resources(project_id,status,updated_at DESC);
"""


POSTGRES_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS schema_version (
         version INTEGER PRIMARY KEY,
         applied_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
    """CREATE TABLE IF NOT EXISTS users (
         id TEXT PRIMARY KEY, name TEXT NOT NULL, username TEXT, password_hash TEXT, password_updated_at TEXT,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
    """CREATE TABLE IF NOT EXISTS web_sessions (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
         secret_hash TEXT NOT NULL, csrf_hash TEXT NOT NULL, user_agent TEXT, last_used_at TEXT,
         expires_at TEXT NOT NULL, revoked_at TEXT,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
    """CREATE TABLE IF NOT EXISTS external_identities (
         provider TEXT NOT NULL, subject TEXT NOT NULL,
         user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
         provider_username TEXT,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         PRIMARY KEY(provider,subject), UNIQUE(provider,user_id))""",
    """CREATE TABLE IF NOT EXISTS projects (
         id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
         slug TEXT NOT NULL, name TEXT NOT NULL, instructions TEXT NOT NULL DEFAULT '', organization_id TEXT,
         version INTEGER NOT NULL DEFAULT 1,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         UNIQUE(owner_id,slug))""",
    """CREATE TABLE IF NOT EXISTS api_tokens (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
         project_id TEXT REFERENCES projects(id) ON DELETE RESTRICT, subject_ref TEXT, name TEXT NOT NULL,
         secret_hash TEXT NOT NULL, scopes TEXT NOT NULL, last_used_at TEXT, expires_at TEXT, revoked_at TEXT,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
    """CREATE TABLE IF NOT EXISTS memories (
         id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
         kind TEXT NOT NULL CHECK(kind IN ('fact','decision','procedure','preference','lesson','note','evidence','outcome')),
         title TEXT NOT NULL, body TEXT NOT NULL,
         status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','unverified','confirmed','superseded','archived')),
         confidence DOUBLE PRECISION NOT NULL DEFAULT 0.5 CHECK(confidence >= 0 AND confidence <= 1),
         source_ref TEXT, tags TEXT NOT NULL DEFAULT '[]', created_by TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
    """CREATE TABLE IF NOT EXISTS memory_edges (
         id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
         from_memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
         to_memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
         relation TEXT NOT NULL CHECK(relation IN ('supports','contradicts','supersedes','depends_on','resulted_in','applies_to','related_to')),
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         UNIQUE(project_id,from_memory_id,to_memory_id,relation), CHECK(from_memory_id <> to_memory_id))""",
    """CREATE TABLE IF NOT EXISTS tasks (
         id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
         task_number INTEGER NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
         status TEXT NOT NULL DEFAULT 'backlog' CHECK(status IN ('backlog','ready','in_progress','blocked','done','cancelled')),
         priority INTEGER NOT NULL DEFAULT 2 CHECK(priority BETWEEN 0 AND 4), position DOUBLE PRECISION NOT NULL DEFAULT 0,
         progress_summary TEXT NOT NULL DEFAULT '', next_step TEXT NOT NULL DEFAULT '', result_summary TEXT NOT NULL DEFAULT '',
         created_by TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         UNIQUE(project_id,task_number))""",
    """CREATE TABLE IF NOT EXISTS task_events (
         id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
         event_type TEXT NOT NULL, payload TEXT NOT NULL, created_by TEXT NOT NULL,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
    """CREATE TABLE IF NOT EXISTS organizations (
         id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
         owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
    """CREATE TABLE IF NOT EXISTS organization_invites (
         id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
         role TEXT NOT NULL CHECK(role IN ('admin','member','auditor')), secret_hash TEXT NOT NULL,
         max_uses INTEGER NOT NULL DEFAULT 1 CHECK(max_uses BETWEEN 1 AND 100), uses INTEGER NOT NULL DEFAULT 0,
         expires_at TEXT NOT NULL, revoked_at TEXT, created_by TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
    """CREATE TABLE IF NOT EXISTS organization_memberships (
         organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
         user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
         role TEXT NOT NULL CHECK(role IN ('owner','admin','member','auditor')),
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         PRIMARY KEY(organization_id,user_id))""",
    """CREATE TABLE IF NOT EXISTS teams (
         id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
         slug TEXT NOT NULL, name TEXT NOT NULL, created_by TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         UNIQUE(organization_id,slug))""",
    """CREATE TABLE IF NOT EXISTS team_memberships (
         team_id TEXT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
         user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
         role TEXT NOT NULL CHECK(role IN ('manager','member')),
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         PRIMARY KEY(team_id,user_id))""",
    """CREATE TABLE IF NOT EXISTS project_grants (
         id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
         user_id TEXT REFERENCES users(id) ON DELETE CASCADE, team_id TEXT REFERENCES teams(id) ON DELETE CASCADE,
         role TEXT NOT NULL CHECK(role IN ('project_admin','editor','reviewer','viewer','auditor')),
         created_by TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
         CHECK((user_id IS NOT NULL AND team_id IS NULL) OR (user_id IS NULL AND team_id IS NOT NULL)),
         UNIQUE(project_id,user_id), UNIQUE(project_id,team_id))""",
    """CREATE TABLE IF NOT EXISTS audit_events (
         id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
         project_id TEXT REFERENCES projects(id) ON DELETE CASCADE, actor_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
         action TEXT NOT NULL, target_type TEXT NOT NULL, target_id TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '{}',
         created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
    "CREATE INDEX IF NOT EXISTS api_tokens_project ON api_tokens(project_id,revoked_at)",
    "CREATE INDEX IF NOT EXISTS web_sessions_user ON web_sessions(user_id,revoked_at,expires_at)",
    "CREATE INDEX IF NOT EXISTS organization_invites_org ON organization_invites(organization_id,revoked_at,expires_at)",
    "CREATE INDEX IF NOT EXISTS api_tokens_subject ON api_tokens(subject_ref,revoked_at)",
    "CREATE INDEX IF NOT EXISTS memories_project_time ON memories(project_id,updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS memories_search ON memories USING GIN (to_tsvector('simple'::regconfig,coalesce(title,'') || ' ' || coalesce(body,'') || ' ' || coalesce(tags,'')))",
    "CREATE INDEX IF NOT EXISTS tasks_board ON tasks(project_id,status,position,updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS organization_memberships_user ON organization_memberships(user_id,organization_id)",
    "CREATE INDEX IF NOT EXISTS team_memberships_user ON team_memberships(user_id,team_id)",
    "CREATE INDEX IF NOT EXISTS project_grants_user ON project_grants(user_id,project_id)",
    "CREATE INDEX IF NOT EXISTS project_grants_team ON project_grants(team_id,project_id)",
    "CREATE INDEX IF NOT EXISTS audit_events_project_time ON audit_events(project_id,created_at DESC)",
)


POSTGRES_FORWARD_MIGRATIONS: tuple[tuple[int, str, tuple[str, ...]], ...] = (
    (
        7,
        "versioned-migration-baseline",
        (
            "CREATE INDEX IF NOT EXISTS external_identities_user ON external_identities(user_id)",
        ),
    ),
    (
        8,
        "runs-checkpoints-context-lineage",
        (
            """CREATE TABLE IF NOT EXISTS runs (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL, principal_id TEXT NOT NULL, harness TEXT NOT NULL,
                 status TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running','completed','failed','cancelled')),
                 metadata TEXT NOT NULL DEFAULT '{}',
                 started_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'), finished_at TEXT)""",
            "CREATE INDEX IF NOT EXISTS runs_project_time ON runs(project_id,started_at DESC)",
            """CREATE TABLE IF NOT EXISTS checkpoints (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE, task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
                 sequence INTEGER NOT NULL CHECK(sequence > 0),
                 trigger TEXT NOT NULL CHECK(trigger IN ('manual','context_threshold','milestone','handoff','pre_compaction')),
                 context_usage TEXT NOT NULL DEFAULT '{}', current_goal TEXT NOT NULL, next_action TEXT NOT NULL,
                 constraints TEXT NOT NULL DEFAULT '[]', task_tree TEXT NOT NULL DEFAULT '[]', current_work TEXT NOT NULL DEFAULT '',
                 touched_resources TEXT NOT NULL DEFAULT '[]', discovered_relations TEXT NOT NULL DEFAULT '[]',
                 errors_and_fixes TEXT NOT NULL DEFAULT '[]', runtime_state TEXT NOT NULL DEFAULT '{}',
                 architecture_decisions TEXT NOT NULL DEFAULT '[]', notes TEXT NOT NULL DEFAULT '', source_event_cursor TEXT,
                 created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 UNIQUE(run_id,sequence))""",
            "CREATE INDEX IF NOT EXISTS checkpoints_project_time ON checkpoints(project_id,created_at DESC)",
            """CREATE TABLE IF NOT EXISTS context_retrievals (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 run_id TEXT REFERENCES runs(id) ON DELETE SET NULL, principal_id TEXT NOT NULL, query TEXT NOT NULL,
                 focus_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL, budget TEXT NOT NULL DEFAULT '{}',
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS context_retrievals_project_time ON context_retrievals(project_id,created_at DESC)",
            """CREATE TABLE IF NOT EXISTS context_retrieval_items (
                 retrieval_id TEXT NOT NULL REFERENCES context_retrievals(id) ON DELETE CASCADE,
                 source_type TEXT NOT NULL, source_id TEXT NOT NULL, section TEXT NOT NULL, reason TEXT NOT NULL, rank INTEGER NOT NULL,
                 PRIMARY KEY(retrieval_id,source_type,source_id,section))""",
        ),
    ),
    (
        9,
        "work-items-and-activity-stream",
        (
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS type TEXT NOT NULL DEFAULT 'task' CHECK(type IN ('task','epic','milestone'))",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS parent_id TEXT REFERENCES tasks(id) ON DELETE SET NULL",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS acceptance_criteria TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS dependencies TEXT NOT NULL DEFAULT '[]'",
            "CREATE INDEX IF NOT EXISTS tasks_parent ON tasks(project_id,parent_id,position)",
            """CREATE TABLE IF NOT EXISTS activities (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 object_type TEXT NOT NULL CHECK(object_type IN ('project','work_item','run','checkpoint','decision','resource')),
                 object_id TEXT NOT NULL, event_type TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}',
                 created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS activities_project_time ON activities(project_id,created_at DESC,id DESC)",
            "CREATE INDEX IF NOT EXISTS activities_object_time ON activities(project_id,object_type,object_id,created_at DESC,id DESC)",
            """INSERT INTO activities(id,project_id,object_type,object_id,event_type,payload,created_by,created_at)
                 SELECT e.id,t.project_id,'work_item',e.task_id,'task.' || e.event_type,e.payload,e.created_by,e.created_at
                 FROM task_events e JOIN tasks t ON t.id=e.task_id ON CONFLICT (id) DO NOTHING""",
        ),
    ),
    (
        10,
        "work-item-ownership-lifecycle-closeout",
        (
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS assignee_ref TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS watchers TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS due_at TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS started_at TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completed_at TEXT",
            "CREATE INDEX IF NOT EXISTS tasks_assignee ON tasks(project_id,assignee_ref,status,updated_at DESC)",
            "CREATE INDEX IF NOT EXISTS tasks_due ON tasks(project_id,due_at) WHERE due_at IS NOT NULL AND status NOT IN ('done','cancelled')",
        ),
    ),
    (
        11,
        "reviewed-closeout-lessons",
        (
            """CREATE TABLE IF NOT EXISTS lesson_proposals (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 work_item_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                 source_activity_id TEXT NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
                 ordinal INTEGER NOT NULL, body TEXT NOT NULL,
                 status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','accepted','rejected')),
                 proposed_by TEXT NOT NULL, reviewed_by TEXT, review_note TEXT NOT NULL DEFAULT '',
                 published_memory_id TEXT REFERENCES memories(id) ON DELETE SET NULL,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 reviewed_at TEXT, UNIQUE(source_activity_id,ordinal))""",
            "CREATE INDEX IF NOT EXISTS lesson_proposals_project_status ON lesson_proposals(project_id,status,created_at DESC)",
        ),
    ),
    (
        12,
        "layered-project-resources",
        (
            """CREATE TABLE IF NOT EXISTS resources (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 kind TEXT NOT NULL CHECK(kind IN ('document','repository','url','artifact','reference')),
                 title TEXT NOT NULL, locator TEXT NOT NULL, l0_abstract TEXT NOT NULL, l1_overview TEXT NOT NULL DEFAULT '',
                 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','stale','archived')),
                 fingerprint TEXT, metadata TEXT NOT NULL DEFAULT '{}', created_by TEXT NOT NULL,
                 version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 UNIQUE(project_id,locator))""",
            "CREATE INDEX IF NOT EXISTS resources_project_status ON resources(project_id,status,updated_at DESC)",
            "CREATE INDEX IF NOT EXISTS resources_search ON resources USING GIN (to_tsvector('simple'::regconfig,coalesce(title,'') || ' ' || coalesce(l0_abstract,'') || ' ' || coalesce(l1_overview,'')))",
        ),
    ),
    (
        13,
        "reversible-project-trash",
        (
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS deleted_at TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS deleted_by TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS deletion_reason TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE memories ADD COLUMN IF NOT EXISTS deleted_at TEXT",
            "ALTER TABLE memories ADD COLUMN IF NOT EXISTS deleted_by TEXT",
            "ALTER TABLE memories ADD COLUMN IF NOT EXISTS deletion_reason TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE resources ADD COLUMN IF NOT EXISTS deleted_at TEXT",
            "ALTER TABLE resources ADD COLUMN IF NOT EXISTS deleted_by TEXT",
            "ALTER TABLE resources ADD COLUMN IF NOT EXISTS deletion_reason TEXT NOT NULL DEFAULT ''",
            "CREATE INDEX IF NOT EXISTS tasks_trash ON tasks(project_id,deleted_at) WHERE deleted_at IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS memories_trash ON memories(project_id,deleted_at) WHERE deleted_at IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS resources_trash ON resources(project_id,deleted_at) WHERE deleted_at IS NOT NULL",
        ),
    ),
    (
        14,
        "idempotent-agent-mutations",
        (
            """CREATE TABLE IF NOT EXISTS idempotency_records (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 principal_id TEXT NOT NULL, operation TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                 request_hash TEXT NOT NULL, response_json TEXT, created_at TEXT NOT NULL,
                 completed_at TEXT, UNIQUE(project_id,principal_id,operation,idempotency_key))""",
            "CREATE INDEX IF NOT EXISTS idempotency_records_project_time ON idempotency_records(project_id,created_at DESC)",
        ),
    ),
    (
        15,
        "typed-coordination-requests",
        (
            """CREATE TABLE IF NOT EXISTS coordination_requests (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 work_item_id TEXT REFERENCES tasks(id) ON DELETE RESTRICT,
                 request_type TEXT NOT NULL CHECK(request_type IN ('question','action','approval','review')),
                 from_principal TEXT NOT NULL, on_behalf_of TEXT, to_principal TEXT NOT NULL,
                 subject TEXT NOT NULL, context TEXT NOT NULL DEFAULT '', expected_response TEXT NOT NULL DEFAULT '',
                 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','acknowledged','answered','resolved','cancelled','expired')),
                 response TEXT NOT NULL DEFAULT '', due_at TEXT, expires_at TEXT,
                 acknowledged_at TEXT, answered_at TEXT, resolved_at TEXT, cancelled_at TEXT,
                 created_by TEXT NOT NULL, updated_by TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS coordination_requests_inbox ON coordination_requests(project_id,to_principal,status,updated_at DESC)",
            "CREATE INDEX IF NOT EXISTS coordination_requests_task ON coordination_requests(project_id,work_item_id,status,updated_at DESC)",
        ),
    ),
    (
        16,
        "postgres-project-rls",
        (
            """CREATE OR REPLACE FUNCTION continuara_current_user_id() RETURNS TEXT
               LANGUAGE SQL STABLE AS $$ SELECT NULLIF(current_setting('continuara.user_id', true), '') $$""",
            """CREATE OR REPLACE FUNCTION continuara_valid_operator() RETURNS BOOLEAN
               LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               SELECT current_setting('continuara.is_operator',true)='true' AND EXISTS(
                 SELECT 1 FROM api_tokens t WHERE t.id=NULLIF(current_setting('continuara.token_id',true),'')
                 AND t.user_id=NULLIF(current_setting('continuara.user_id',true),'') AND t.project_id IS NULL
                 AND t.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at>to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))
                 AND t.scopes::jsonb @> '[\"admin\"]'::jsonb) $$""",
            """CREATE OR REPLACE FUNCTION continuara_valid_human() RETURNS BOOLEAN
               LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               SELECT current_setting('continuara.principal_kind',true)='human' AND EXISTS(
                 SELECT 1 FROM web_sessions s WHERE s.id=NULLIF(current_setting('continuara.session_id',true),'')
                 AND s.user_id=NULLIF(current_setting('continuara.user_id',true),'') AND s.revoked_at IS NULL
                 AND s.expires_at>to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"')) $$""",
            """CREATE OR REPLACE FUNCTION continuara_can_project(candidate TEXT) RETURNS BOOLEAN
               LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               SELECT continuara_valid_operator() OR (
                 NULLIF(current_setting('continuara.bound_project_id',true),'')=candidate AND EXISTS(
                   SELECT 1 FROM api_tokens t WHERE t.id=NULLIF(current_setting('continuara.token_id',true),'')
                   AND t.user_id=NULLIF(current_setting('continuara.user_id',true),'') AND t.project_id=candidate
                   AND t.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at>to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"')))
               ) OR (
                 NULLIF(current_setting('continuara.bound_project_id',true),'') IS NULL AND continuara_valid_human() AND EXISTS(
                   SELECT 1 FROM projects p WHERE p.id=candidate AND (p.owner_id=continuara_current_user_id()
                     OR EXISTS(SELECT 1 FROM project_grants g WHERE g.project_id=p.id AND g.user_id=continuara_current_user_id())
                     OR EXISTS(SELECT 1 FROM project_grants g JOIN team_memberships tm ON tm.team_id=g.team_id WHERE g.project_id=p.id AND tm.user_id=continuara_current_user_id())))
               ) $$""",
            """CREATE OR REPLACE FUNCTION continuara_can_org(candidate TEXT) RETURNS BOOLEAN
               LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               SELECT continuara_valid_operator() OR (continuara_valid_human() AND EXISTS(
                 SELECT 1 FROM organization_memberships m WHERE m.organization_id=candidate AND m.user_id=continuara_current_user_id())) $$""",
            "ALTER TABLE projects ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE projects FORCE ROW LEVEL SECURITY",
            "CREATE POLICY projects_tenant ON projects USING (continuara_can_project(id)) WITH CHECK (continuara_can_project(id) OR (continuara_valid_human() AND owner_id=continuara_current_user_id()))",
            "ALTER TABLE project_grants ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE project_grants FORCE ROW LEVEL SECURITY",
            "CREATE POLICY project_grants_tenant ON project_grants USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE tasks ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE tasks FORCE ROW LEVEL SECURITY",
            "CREATE POLICY tasks_tenant ON tasks USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE memories ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE memories FORCE ROW LEVEL SECURITY",
            "CREATE POLICY memories_tenant ON memories USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE memory_edges ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE memory_edges FORCE ROW LEVEL SECURITY",
            "CREATE POLICY memory_edges_tenant ON memory_edges USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE resources ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE resources FORCE ROW LEVEL SECURITY",
            "CREATE POLICY resources_tenant ON resources USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE activities ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE activities FORCE ROW LEVEL SECURITY",
            "CREATE POLICY activities_tenant ON activities USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE runs ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE runs FORCE ROW LEVEL SECURITY",
            "CREATE POLICY runs_tenant ON runs USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE checkpoints ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE checkpoints FORCE ROW LEVEL SECURITY",
            "CREATE POLICY checkpoints_tenant ON checkpoints USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE context_retrievals ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE context_retrievals FORCE ROW LEVEL SECURITY",
            "CREATE POLICY context_retrievals_tenant ON context_retrievals USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE lesson_proposals ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE lesson_proposals FORCE ROW LEVEL SECURITY",
            "CREATE POLICY lesson_proposals_tenant ON lesson_proposals USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE idempotency_records ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE idempotency_records FORCE ROW LEVEL SECURITY",
            "CREATE POLICY idempotency_records_tenant ON idempotency_records USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE coordination_requests ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE coordination_requests FORCE ROW LEVEL SECURITY",
            "CREATE POLICY coordination_requests_tenant ON coordination_requests USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE audit_events ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE audit_events FORCE ROW LEVEL SECURITY",
            "CREATE POLICY audit_events_tenant ON audit_events USING ((project_id IS NOT NULL AND continuara_can_project(project_id)) OR continuara_can_org(organization_id)) WITH CHECK ((project_id IS NOT NULL AND continuara_can_project(project_id)) OR continuara_can_org(organization_id))",
            "ALTER TABLE task_events ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE task_events FORCE ROW LEVEL SECURITY",
            "CREATE POLICY task_events_tenant ON task_events USING (EXISTS(SELECT 1 FROM tasks t WHERE t.id=task_id AND continuara_can_project(t.project_id))) WITH CHECK (EXISTS(SELECT 1 FROM tasks t WHERE t.id=task_id AND continuara_can_project(t.project_id)))",
            "ALTER TABLE context_retrieval_items ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE context_retrieval_items FORCE ROW LEVEL SECURITY",
            "CREATE POLICY context_retrieval_items_tenant ON context_retrieval_items USING (EXISTS(SELECT 1 FROM context_retrievals r WHERE r.id=retrieval_id AND continuara_can_project(r.project_id))) WITH CHECK (EXISTS(SELECT 1 FROM context_retrievals r WHERE r.id=retrieval_id AND continuara_can_project(r.project_id)))",
        ),
    ),
    (
        17,
        "device-pairing-and-rotation",
        (
            """CREATE TABLE IF NOT EXISTS device_pairings (
                 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                 project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 code_hash TEXT NOT NULL, name TEXT NOT NULL, harness TEXT NOT NULL, subject_ref TEXT NOT NULL,
                 scopes TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT, created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS device_pairings_expiry ON device_pairings(expires_at,used_at)",
            """CREATE TABLE IF NOT EXISTS agent_devices (
                 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                 project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 access_token_id TEXT REFERENCES api_tokens(id) ON DELETE SET NULL,
                 name TEXT NOT NULL, harness TEXT NOT NULL, subject_ref TEXT NOT NULL, scopes TEXT NOT NULL,
                 refresh_hash TEXT NOT NULL, refresh_expires_at TEXT NOT NULL, last_seen_at TEXT,
                 rotated_at TEXT, revoked_at TEXT, created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS agent_devices_project ON agent_devices(project_id,revoked_at,created_at DESC)",
            "CREATE UNIQUE INDEX IF NOT EXISTS agent_devices_access_token ON agent_devices(access_token_id) WHERE access_token_id IS NOT NULL",
        ),
    ),
    (
        18,
        "device-pairing-audit-organization",
        (
            "ALTER TABLE device_pairings ADD COLUMN IF NOT EXISTS organization_id TEXT REFERENCES organizations(id) ON DELETE CASCADE",
            "UPDATE device_pairings d SET organization_id=p.organization_id FROM projects p WHERE p.id=d.project_id AND d.organization_id IS NULL",
            "ALTER TABLE device_pairings ALTER COLUMN organization_id SET NOT NULL",
            "CREATE INDEX IF NOT EXISTS device_pairings_organization ON device_pairings(organization_id,created_at DESC)",
        ),
    ),
    (
        19,
        "append-only-knowledge-and-resource-revisions",
        (
            """CREATE TABLE IF NOT EXISTS memory_revisions (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
                 kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
                 confidence DOUBLE PRECISION NOT NULL, source_ref TEXT, tags TEXT NOT NULL,
                 changed_by TEXT NOT NULL, change_type TEXT NOT NULL,
                 source_resource_id TEXT REFERENCES resources(id) ON DELETE SET NULL,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 UNIQUE(memory_id,revision))""",
            "CREATE INDEX IF NOT EXISTS memory_revisions_project_time ON memory_revisions(project_id,created_at DESC)",
            """INSERT INTO memory_revisions(id,project_id,memory_id,revision,kind,title,body,status,confidence,source_ref,tags,changed_by,change_type,created_at)
                 SELECT 'memory-revision-' || id || '-' || version,project_id,id,version,kind,title,body,status,confidence,source_ref,tags,created_by,'migration_snapshot',updated_at
                 FROM memories ON CONFLICT(memory_id,revision) DO NOTHING""",
            """CREATE TABLE IF NOT EXISTS resource_revisions (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 resource_id TEXT NOT NULL REFERENCES resources(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
                 kind TEXT NOT NULL, title TEXT NOT NULL, locator TEXT NOT NULL, l0_abstract TEXT NOT NULL,
                 l1_overview TEXT NOT NULL, status TEXT NOT NULL, fingerprint TEXT, metadata TEXT NOT NULL,
                 changed_by TEXT NOT NULL, change_type TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 UNIQUE(resource_id,revision))""",
            "CREATE INDEX IF NOT EXISTS resource_revisions_project_time ON resource_revisions(project_id,created_at DESC)",
            """INSERT INTO resource_revisions(id,project_id,resource_id,revision,kind,title,locator,l0_abstract,l1_overview,status,fingerprint,metadata,changed_by,change_type,created_at)
                 SELECT 'resource-revision-' || id || '-' || version,project_id,id,version,kind,title,locator,l0_abstract,l1_overview,status,fingerprint,metadata,created_by,'migration_snapshot',updated_at
                 FROM resources ON CONFLICT(resource_id,revision) DO NOTHING""",
            "ALTER TABLE memory_revisions ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE memory_revisions FORCE ROW LEVEL SECURITY",
            "CREATE POLICY memory_revisions_tenant ON memory_revisions USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE resource_revisions ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE resource_revisions FORCE ROW LEVEL SECURITY",
            "CREATE POLICY resource_revisions_tenant ON resource_revisions USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
        ),
    ),
    (
        20,
        "work-item-project-revisions-and-milestones",
        (
            """CREATE TABLE IF NOT EXISTS work_item_revisions (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 work_item_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
                 snapshot TEXT NOT NULL, changed_by TEXT NOT NULL, change_type TEXT NOT NULL,
                 change_reason TEXT NOT NULL DEFAULT '',
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 UNIQUE(work_item_id,revision))""",
            "CREATE INDEX IF NOT EXISTS work_item_revisions_project_time ON work_item_revisions(project_id,created_at DESC)",
            "ALTER TABLE tasks NO FORCE ROW LEVEL SECURITY",
            """INSERT INTO work_item_revisions(id,project_id,work_item_id,revision,snapshot,changed_by,change_type,created_at)
                 SELECT 'work-item-revision-' || id || '-' || version,project_id,id,version,
                 jsonb_build_object('title',title,'description',description,'status',status,'priority',priority,'position',position,
                   'progress_summary',progress_summary,'next_step',next_step,'result_summary',result_summary,'type',type,
                   'parent_id',parent_id,'acceptance_criteria',acceptance_criteria::jsonb,'dependencies',dependencies::jsonb,
                   'assignee_ref',assignee_ref,'watchers',watchers::jsonb,'due_at',due_at,'started_at',started_at,
                   'completed_at',completed_at,'deleted_at',deleted_at,'deletion_reason',deletion_reason)::text,
                 created_by,'migration_snapshot',updated_at FROM tasks ON CONFLICT(work_item_id,revision) DO NOTHING""",
            """CREATE TABLE IF NOT EXISTS project_revisions (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
                 snapshot TEXT NOT NULL, changed_by TEXT NOT NULL, change_type TEXT NOT NULL,
                 change_reason TEXT NOT NULL DEFAULT '',
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 UNIQUE(project_id,revision))""",
            "CREATE INDEX IF NOT EXISTS project_revisions_project_time ON project_revisions(project_id,created_at DESC)",
            "ALTER TABLE projects NO FORCE ROW LEVEL SECURITY",
            """INSERT INTO project_revisions(id,project_id,revision,snapshot,changed_by,change_type,created_at)
                 SELECT 'project-revision-' || id || '-' || version,id,version,
                 jsonb_build_object('name',name,'slug',slug,'instructions',instructions)::text,
                 owner_id,'migration_snapshot',updated_at FROM projects ON CONFLICT(project_id,revision) DO NOTHING""",
            "ALTER TABLE tasks FORCE ROW LEVEL SECURITY",
            "ALTER TABLE projects FORCE ROW LEVEL SECURITY",
            """CREATE TABLE IF NOT EXISTS project_milestones (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', manifest TEXT NOT NULL,
                 created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS project_milestones_project_time ON project_milestones(project_id,created_at DESC)",
            "ALTER TABLE work_item_revisions ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE work_item_revisions FORCE ROW LEVEL SECURITY",
            "CREATE POLICY work_item_revisions_tenant ON work_item_revisions USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE project_revisions ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE project_revisions FORCE ROW LEVEL SECURITY",
            "CREATE POLICY project_revisions_tenant ON project_revisions USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE project_milestones ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE project_milestones FORCE ROW LEVEL SECURITY",
            "CREATE POLICY project_milestones_tenant ON project_milestones USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
        ),
    ),
    (
        21,
        "shared-auth-rate-limits",
        (
            """CREATE TABLE IF NOT EXISTS auth_rate_limits (
                 key_digest TEXT PRIMARY KEY, window_started TEXT NOT NULL,
                 attempts INTEGER NOT NULL CHECK(attempts > 0), expires_at TEXT NOT NULL)""",
            "CREATE INDEX IF NOT EXISTS auth_rate_limits_expiry ON auth_rate_limits(expires_at)",
        ),
    ),
    (
        22,
        "operator-assisted-password-recovery",
        (
            """CREATE TABLE IF NOT EXISTS password_reset_tokens (
                 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                 secret_hash TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT,
                 created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS password_reset_tokens_expiry ON password_reset_tokens(user_id,used_at,expires_at)",
        ),
    ),
    (
        23,
        "repository-aware-device-pairing",
        (
            "ALTER TABLE device_pairings ADD COLUMN IF NOT EXISTS auto_discover BOOLEAN NOT NULL DEFAULT FALSE",
        ),
    ),
    (
        24,
        "device-pairing-human-session-provenance",
        (
            "ALTER TABLE device_pairings ADD COLUMN IF NOT EXISTS session_id TEXT REFERENCES web_sessions(id) ON DELETE SET NULL",
        ),
    ),
    (
        25,
        "project-invitation-links",
        (
            """CREATE TABLE IF NOT EXISTS project_invites (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 project_role TEXT NOT NULL CHECK(project_role IN ('project_admin','editor','reviewer','viewer','auditor')),
                 organization_role TEXT NOT NULL DEFAULT 'member' CHECK(organization_role='member'),
                 secret_hash TEXT NOT NULL, max_uses INTEGER NOT NULL DEFAULT 1 CHECK(max_uses=1),
                 uses INTEGER NOT NULL DEFAULT 0, expires_at TEXT NOT NULL, revoked_at TEXT, revoked_by TEXT REFERENCES users(id) ON DELETE SET NULL,
                 last_accepted_at TEXT, created_by TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS project_invites_project_status ON project_invites(project_id,revoked_at,expires_at)",
            "ALTER TABLE project_invites ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE project_invites FORCE ROW LEVEL SECURITY",
            "CREATE POLICY project_invites_tenant ON project_invites USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            """CREATE OR REPLACE FUNCTION continuara_project_invite_preview(candidate_id TEXT,candidate_hash TEXT)
               RETURNS TABLE(invite_id TEXT,workspace_name TEXT,project_name TEXT,project_role TEXT,expires_at TEXT,inviter_name TEXT)
               LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               SELECT i.id,o.name,p.name,i.project_role,i.expires_at,u.name FROM project_invites i
               JOIN projects p ON p.id=i.project_id JOIN organizations o ON o.id=i.organization_id JOIN users u ON u.id=i.created_by
               WHERE i.id=candidate_id AND i.secret_hash=candidate_hash AND i.revoked_at IS NULL AND i.uses<i.max_uses
                 AND i.expires_at>to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') $$""",
            """CREATE OR REPLACE FUNCTION continuara_project_invite_accept(candidate_id TEXT,candidate_hash TEXT,candidate_user TEXT)
               RETURNS TABLE(project_id TEXT,project_slug TEXT,project_name TEXT,workspace_name TEXT,project_role TEXT)
               LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               DECLARE invitation RECORD; existing_role TEXT;
               BEGIN
                 IF NOT continuara_valid_human() OR continuara_current_user_id()<>candidate_user THEN RETURN; END IF;
                 SELECT * INTO invitation FROM project_invites i WHERE i.id=candidate_id AND i.secret_hash=candidate_hash
                   AND i.revoked_at IS NULL AND i.uses<i.max_uses AND i.expires_at>to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') FOR UPDATE;
                 IF invitation.id IS NULL THEN RETURN; END IF;
                 INSERT INTO organization_memberships(organization_id,user_id,role) VALUES(invitation.organization_id,candidate_user,'member') ON CONFLICT DO NOTHING;
                 INSERT INTO project_grants(id,project_id,user_id,role,created_by) VALUES(gen_random_uuid()::text,invitation.project_id,candidate_user,invitation.project_role,invitation.created_by) ON CONFLICT(project_id,user_id) DO NOTHING;
                 UPDATE project_invites SET uses=uses+1,last_accepted_at=to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') WHERE id=invitation.id;
                 SELECT g.role INTO existing_role FROM project_grants g WHERE g.project_id=invitation.project_id AND g.user_id=candidate_user;
                 INSERT INTO audit_events(id,organization_id,project_id,actor_id,action,target_type,target_id,summary)
                   VALUES(gen_random_uuid()::text,invitation.organization_id,invitation.project_id,candidate_user,'project.invite_accepted','project_invite',invitation.id,
                          json_build_object('project_role',existing_role)::text);
                 RETURN QUERY SELECT p.id,p.slug,p.name,o.name,existing_role FROM projects p JOIN organizations o ON o.id=p.organization_id WHERE p.id=invitation.project_id;
               END $$""",
        ),
    ),
    (
        26,
        "rls-safe-human-registration",
        (
            """CREATE OR REPLACE FUNCTION continuara_register_human(
                 candidate_user TEXT,candidate_name TEXT,candidate_username TEXT,candidate_password_hash TEXT,candidate_now TEXT,
                 candidate_org TEXT,candidate_org_slug TEXT,candidate_org_name TEXT,candidate_project TEXT,candidate_project_name TEXT,
                 candidate_grant TEXT,candidate_revision TEXT,candidate_session TEXT,candidate_session_hash TEXT,candidate_csrf_hash TEXT,
                 candidate_user_agent TEXT,candidate_expires_at TEXT,candidate_audit TEXT)
               RETURNS BOOLEAN LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $func$
               BEGIN
                 IF EXISTS(SELECT 1 FROM users WHERE username=candidate_username) THEN RETURN FALSE; END IF;
                 INSERT INTO users(id,name,username,password_hash,password_updated_at) VALUES(candidate_user,candidate_name,candidate_username,candidate_password_hash,candidate_now);
                 INSERT INTO organizations(id,slug,name,owner_id) VALUES(candidate_org,candidate_org_slug,candidate_org_name,candidate_user);
                 INSERT INTO organization_memberships(organization_id,user_id,role) VALUES(candidate_org,candidate_user,'owner');
                 INSERT INTO projects(id,owner_id,organization_id,slug,name) VALUES(candidate_project,candidate_user,candidate_org,'default',candidate_project_name);
                 INSERT INTO project_grants(id,project_id,user_id,role,created_by) VALUES(candidate_grant,candidate_project,candidate_user,'project_admin',candidate_user);
                 INSERT INTO project_revisions(id,project_id,revision,snapshot,changed_by,change_type,created_at)
                   VALUES(candidate_revision,candidate_project,1,json_build_object('name',candidate_project_name,'slug','default','instructions','')::text,candidate_user,'created',candidate_now);
                 INSERT INTO web_sessions(id,user_id,secret_hash,csrf_hash,user_agent,expires_at)
                   VALUES(candidate_session,candidate_user,candidate_session_hash,candidate_csrf_hash,candidate_user_agent,candidate_expires_at);
                 INSERT INTO audit_events(id,organization_id,project_id,actor_id,action,target_type,target_id,summary)
                   VALUES(candidate_audit,candidate_org,candidate_project,candidate_user,'account.registered','user',candidate_user,json_build_object('username',candidate_username)::text);
                 RETURN TRUE;
               END $func$""",
        ),
    ),
    (
        27,
        "unambiguous-project-invite-acceptance",
        (
            """CREATE OR REPLACE FUNCTION continuara_project_invite_accept(candidate_id TEXT,candidate_hash TEXT,candidate_user TEXT)
               RETURNS TABLE(project_id TEXT,project_slug TEXT,project_name TEXT,workspace_name TEXT,project_role TEXT)
               LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               DECLARE invitation RECORD; existing_role TEXT;
               BEGIN
                 IF NOT continuara_valid_human() OR continuara_current_user_id()<>candidate_user THEN RETURN; END IF;
                 SELECT * INTO invitation FROM project_invites i WHERE i.id=candidate_id AND i.secret_hash=candidate_hash
                   AND i.revoked_at IS NULL AND i.uses<i.max_uses AND i.expires_at>to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') FOR UPDATE;
                 IF invitation.id IS NULL THEN RETURN; END IF;
                 INSERT INTO organization_memberships(organization_id,user_id,role) VALUES(invitation.organization_id,candidate_user,'member') ON CONFLICT DO NOTHING;
                 IF NOT EXISTS(SELECT 1 FROM project_grants g WHERE g.project_id=invitation.project_id AND g.user_id=candidate_user) THEN
                   INSERT INTO project_grants(id,project_id,user_id,role,created_by) VALUES(gen_random_uuid()::text,invitation.project_id,candidate_user,invitation.project_role,invitation.created_by);
                 END IF;
                 UPDATE project_invites SET uses=uses+1,last_accepted_at=to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') WHERE id=invitation.id;
                 SELECT g.role INTO existing_role FROM project_grants g WHERE g.project_id=invitation.project_id AND g.user_id=candidate_user;
                 INSERT INTO audit_events(id,organization_id,project_id,actor_id,action,target_type,target_id,summary)
                   VALUES(gen_random_uuid()::text,invitation.organization_id,invitation.project_id,candidate_user,'project.invite_accepted','project_invite',invitation.id,
                          json_build_object('project_role',existing_role)::text);
                 RETURN QUERY SELECT p.id,p.slug,p.name,o.name,existing_role FROM projects p JOIN organizations o ON o.id=p.organization_id WHERE p.id=invitation.project_id;
               END $$""",
        ),
    ),
    (
        28,
        "flow-review-and-plan-proposals",
        (
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS work_kind TEXT CHECK(work_kind IS NULL OR work_kind IN ('research','specification','implementation','verification','operations','defect'))",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS domains TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS defect TEXT",
            "ALTER TABLE coordination_requests ADD COLUMN IF NOT EXISTS domain TEXT NOT NULL DEFAULT 'general' CHECK(domain IN ('general','product','design','security','architecture','infrastructure','quality','business','legal','other'))",
            "ALTER TABLE coordination_requests ADD COLUMN IF NOT EXISTS blocking BOOLEAN NOT NULL DEFAULT TRUE",
            "ALTER TABLE coordination_requests ADD COLUMN IF NOT EXISTS decision TEXT CHECK(decision IS NULL OR decision IN ('approved','changes_requested','rejected','answered'))",
            "ALTER TABLE coordination_requests ADD COLUMN IF NOT EXISTS decided_by TEXT",
            "ALTER TABLE coordination_requests ADD COLUMN IF NOT EXISTS decided_at TEXT",
            """CREATE TABLE IF NOT EXISTS plan_proposals (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 title TEXT NOT NULL, goal TEXT NOT NULL, horizon_start TEXT, horizon_end TEXT,
                 assumptions TEXT NOT NULL DEFAULT '[]', changes TEXT NOT NULL,
                 status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','applied','partially_applied','rejected','conflicted')),
                 selected_change_ids TEXT NOT NULL DEFAULT '[]', result TEXT NOT NULL DEFAULT '{}',
                 created_by TEXT NOT NULL, decided_by TEXT, version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'), decided_at TEXT,
                 updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS plan_proposals_project_status ON plan_proposals(project_id,status,updated_at DESC)",
            "ALTER TABLE plan_proposals ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE plan_proposals FORCE ROW LEVEL SECURITY",
            "CREATE POLICY plan_proposals_tenant ON plan_proposals USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
        ),
    ),
    (
        29,
        "run-leases-and-heartbeats",
        (
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS heartbeat_at TEXT",
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS lease_expires_at TEXT",
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS release_reason TEXT NOT NULL DEFAULT ''",
            "UPDATE runs SET heartbeat_at=COALESCE(heartbeat_at,started_at),lease_expires_at=COALESCE(lease_expires_at,finished_at,started_at) WHERE heartbeat_at IS NULL OR lease_expires_at IS NULL",
            "CREATE INDEX IF NOT EXISTS runs_task_lease ON runs(project_id,task_id,status,lease_expires_at)",
        ),
    ),
    (
        30,
        "platform-product-feedback",
        (
            """CREATE TABLE IF NOT EXISTS product_feedback (
                 id TEXT PRIMARY KEY, feedback_number BIGSERIAL UNIQUE, sender_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                 sender_principal_id TEXT NOT NULL, category TEXT NOT NULL CHECK(category IN ('bug','improvement','idea','documentation')),
                 component TEXT NOT NULL CHECK(component IN ('mcp','api','web','storage','auth','deployment','documentation','other')),
                 severity TEXT NOT NULL CHECK(severity IN ('low','medium','high','critical')), summary TEXT NOT NULL, details TEXT NOT NULL,
                 reproduction_steps TEXT NOT NULL DEFAULT '[]', expected_behavior TEXT NOT NULL DEFAULT '', client_version TEXT NOT NULL DEFAULT '', source_ref TEXT,
                 status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','acknowledged','planned','resolved','declined')),
                 operator_note TEXT NOT NULL DEFAULT '', idempotency_key TEXT, request_hash TEXT, version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 UNIQUE(sender_principal_id,idempotency_key))""",
            "CREATE INDEX IF NOT EXISTS product_feedback_status ON product_feedback(status,severity,created_at DESC)",
            """CREATE TABLE IF NOT EXISTS product_feedback_events (
                 id TEXT PRIMARY KEY, feedback_id TEXT NOT NULL REFERENCES product_feedback(id) ON DELETE CASCADE,
                 event_type TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}', actor_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS product_feedback_events_time ON product_feedback_events(feedback_id,created_at DESC)",
            "ALTER TABLE product_feedback ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE product_feedback FORCE ROW LEVEL SECURITY",
            "CREATE POLICY product_feedback_read ON product_feedback FOR SELECT USING (continuara_valid_operator() OR (sender_user_id=current_setting('continuara.user_id',true) AND sender_principal_id=COALESCE(NULLIF(current_setting('continuara.token_id',true),''),NULLIF(current_setting('continuara.session_id',true),''),current_setting('continuara.user_id',true))))",
            "CREATE POLICY product_feedback_insert ON product_feedback FOR INSERT WITH CHECK (continuara_valid_operator() OR (sender_user_id=current_setting('continuara.user_id',true) AND sender_principal_id=COALESCE(NULLIF(current_setting('continuara.token_id',true),''),NULLIF(current_setting('continuara.session_id',true),''),current_setting('continuara.user_id',true))))",
            "CREATE POLICY product_feedback_update ON product_feedback FOR UPDATE USING (continuara_valid_operator()) WITH CHECK (continuara_valid_operator())",
            "ALTER TABLE product_feedback_events ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE product_feedback_events FORCE ROW LEVEL SECURITY",
            "CREATE POLICY product_feedback_events_read ON product_feedback_events FOR SELECT USING (continuara_valid_operator() OR EXISTS(SELECT 1 FROM product_feedback f WHERE f.id=feedback_id))",
            "CREATE POLICY product_feedback_events_insert ON product_feedback_events FOR INSERT WITH CHECK (continuara_valid_operator() OR EXISTS(SELECT 1 FROM product_feedback f WHERE f.id=feedback_id AND f.sender_user_id=current_setting('continuara.user_id',true)))",
        ),
    ),
    (
        31,
        "project-document-workspace",
        (
            """CREATE TABLE IF NOT EXISTS document_nodes (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 kind TEXT NOT NULL CHECK(kind IN ('folder','page')), title TEXT NOT NULL,
                 parent_id TEXT REFERENCES document_nodes(id) ON DELETE RESTRICT, content TEXT NOT NULL DEFAULT '',
                 summary TEXT NOT NULL DEFAULT '', position DOUBLE PRECISION NOT NULL DEFAULT 1000,
                 work_item_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
                 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
                 created_by TEXT NOT NULL, updated_by TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS document_nodes_tree ON document_nodes(project_id,parent_id,status,position,title)",
            "CREATE INDEX IF NOT EXISTS document_nodes_search ON document_nodes USING GIN (to_tsvector('simple'::regconfig,coalesce(title,'') || ' ' || coalesce(summary,'') || ' ' || coalesce(content,'')))",
            """CREATE TABLE IF NOT EXISTS document_node_revisions (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 node_id TEXT NOT NULL REFERENCES document_nodes(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
                 snapshot TEXT NOT NULL, changed_by TEXT NOT NULL, change_reason TEXT NOT NULL DEFAULT '',
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 UNIQUE(node_id,revision))""",
            "CREATE INDEX IF NOT EXISTS document_revisions_node ON document_node_revisions(project_id,node_id,revision DESC)",
            "ALTER TABLE document_nodes ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE document_nodes FORCE ROW LEVEL SECURITY",
            "CREATE POLICY document_nodes_tenant ON document_nodes USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
            "ALTER TABLE document_node_revisions ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE document_node_revisions FORCE ROW LEVEL SECURITY",
            "CREATE POLICY document_node_revisions_tenant ON document_node_revisions USING (continuara_can_project(project_id)) WITH CHECK (continuara_can_project(project_id))",
        ),
    ),
    (
        33,
        "project-archive-lifecycle",
        (
            "ALTER TABLE projects ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived'))",
            "CREATE INDEX IF NOT EXISTS projects_organization_status ON projects(organization_id,status,updated_at DESC)",
        ),
    ),
    (
        34,
        "passwordless-email-auth",
        (
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified_at TEXT",
            "CREATE UNIQUE INDEX IF NOT EXISTS users_email_unique ON users(lower(email)) WHERE email IS NOT NULL",
            """CREATE TABLE IF NOT EXISTS email_login_challenges (
                 id TEXT PRIMARY KEY, email TEXT NOT NULL, user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
                 code_hash TEXT NOT NULL, expires_at TEXT NOT NULL, consumed_at TEXT,
                 attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE INDEX IF NOT EXISTS email_login_challenges_lookup ON email_login_challenges(email,consumed_at,expires_at)",
        ),
    ),
    (
        35,
        "human-card-labels-checklist",
        (
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS labels TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS checklist TEXT NOT NULL DEFAULT '[]'",
        ),
    ),
    (
        36,
        "project-invite-recipient-email",
        ("ALTER TABLE project_invites ADD COLUMN IF NOT EXISTS recipient_email TEXT",),
    ),
    (
        37,
        "notion-like-card-relations",
        (
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS properties TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS related_tasks TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS duplicate_of_id TEXT REFERENCES tasks(id) ON DELETE SET NULL",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS resource_ids TEXT NOT NULL DEFAULT '[]'",
        ),
    ),
    (
        38,
        "recipient-bound-invite-delivery",
        (
            "ALTER TABLE project_invites ADD COLUMN IF NOT EXISTS delivery_status TEXT NOT NULL DEFAULT 'not_requested' CHECK(delivery_status IN ('not_requested','pending','sent','failed'))",
            "ALTER TABLE project_invites ADD COLUMN IF NOT EXISTS delivery_attempts INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE project_invites ADD COLUMN IF NOT EXISTS last_delivery_at TEXT",
            "ALTER TABLE project_invites ADD COLUMN IF NOT EXISTS last_delivery_error TEXT",
            """CREATE OR REPLACE FUNCTION continuara_project_invite_recipient_matches(candidate_id TEXT,candidate_hash TEXT,candidate_user TEXT)
               RETURNS BOOLEAN LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               SELECT EXISTS(SELECT 1 FROM project_invites i JOIN users u ON u.id=candidate_user
                 WHERE i.id=candidate_id AND i.secret_hash=candidate_hash AND i.revoked_at IS NULL AND i.uses<i.max_uses
                   AND i.expires_at>to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.MS"Z"')
                   AND (i.recipient_email IS NULL OR (u.email_verified_at IS NOT NULL AND lower(u.email)=lower(i.recipient_email)))) $$""",
        ),
    ),
    (
        39,
        "linked-markdown-workspace",
        (
            "ALTER TABLE document_nodes ADD COLUMN IF NOT EXISTS aliases TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE document_nodes ADD COLUMN IF NOT EXISTS properties TEXT NOT NULL DEFAULT '{}'",
            "ALTER TABLE document_nodes ADD COLUMN IF NOT EXISTS source_path TEXT",
            "ALTER TABLE document_nodes ADD COLUMN IF NOT EXISTS source_fingerprint TEXT",
            "CREATE UNIQUE INDEX IF NOT EXISTS document_nodes_source_path ON document_nodes(project_id,source_path) WHERE source_path IS NOT NULL",
        ),
    ),
    (
        40,
        "governed-knowledge-subject-identity",
        (
            "ALTER TABLE memories ADD COLUMN IF NOT EXISTS subject_key TEXT",
            "ALTER TABLE memory_revisions ADD COLUMN IF NOT EXISTS subject_key TEXT",
            "CREATE UNIQUE INDEX IF NOT EXISTS memories_current_subject ON memories(project_id,subject_key) WHERE subject_key IS NOT NULL AND status IN ('active','confirmed') AND deleted_at IS NULL",
        ),
    ),
    (
        41,
        "portable-agent-workspaces",
        (
            """CREATE TABLE IF NOT EXISTS agent_profiles (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, agent_ref TEXT NOT NULL,
                 name TEXT NOT NULL, role TEXT NOT NULL DEFAULT '', capabilities TEXT NOT NULL DEFAULT '[]',
                 working_contract TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','paused','archived')),
                 version INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL, updated_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 updated_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 UNIQUE(organization_id,agent_ref))""",
            """CREATE TABLE IF NOT EXISTS agent_project_bindings (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 agent_profile_id TEXT NOT NULL REFERENCES agent_profiles(id) ON DELETE CASCADE,
                 project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, scopes TEXT NOT NULL DEFAULT '[]',
                 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','revoked')),
                 created_by TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'),
                 revoked_at TEXT, UNIQUE(agent_profile_id,project_id))""",
            """CREATE TABLE IF NOT EXISTS repository_bindings (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 remote_fingerprint TEXT, remote_locator TEXT, root_alias TEXT, status TEXT NOT NULL DEFAULT 'active',
                 created_by TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))""",
            "CREATE UNIQUE INDEX IF NOT EXISTS repository_bindings_remote ON repository_bindings(organization_id,remote_fingerprint) WHERE remote_fingerprint IS NOT NULL AND status='active'",
            "CREATE INDEX IF NOT EXISTS agent_project_bindings_project ON agent_project_bindings(project_id,status)",
            "ALTER TABLE agent_project_bindings ADD COLUMN IF NOT EXISTS project_slug TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE agent_project_bindings ADD COLUMN IF NOT EXISTS project_name TEXT NOT NULL DEFAULT ''",
            """CREATE TABLE IF NOT EXISTS workspace_policies (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 policy_key TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 100,
                 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','superseded','archived')),
                 supersedes_id TEXT REFERENCES workspace_policies(id) ON DELETE SET NULL, version INTEGER NOT NULL DEFAULT 1,
                 created_by TEXT NOT NULL, updated_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                 UNIQUE(organization_id,policy_key,version))""",
            """CREATE TABLE IF NOT EXISTS agent_relationships (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 from_agent_ref TEXT NOT NULL, to_agent_ref TEXT NOT NULL,
                 relationship_type TEXT NOT NULL CHECK(relationship_type IN ('collaborates','delegates_to','reviews','depends_on')),
                 working_agreement TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
                 created_by TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(organization_id,from_agent_ref,to_agent_ref,relationship_type))""",
            """CREATE TABLE IF NOT EXISTS cross_project_handoffs (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 source_project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
                 target_project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
                 from_agent_ref TEXT NOT NULL, to_agent_ref TEXT NOT NULL, subject TEXT NOT NULL,
                 context TEXT NOT NULL DEFAULT '', expected_output TEXT NOT NULL DEFAULT '', response TEXT NOT NULL DEFAULT '',
                 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','acknowledged','completed','declined','cancelled','expired')),
                 due_at TEXT, expires_at TEXT, created_by TEXT NOT NULL, updated_by TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
            "CREATE INDEX IF NOT EXISTS cross_project_handoffs_inbox ON cross_project_handoffs(organization_id,to_agent_ref,status,updated_at DESC)",
            """CREATE TABLE IF NOT EXISTS agent_messages (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 from_agent_ref TEXT NOT NULL, to_agent_ref TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'note' CHECK(kind IN ('note','update','question','reply')),
                 subject TEXT NOT NULL DEFAULT '', body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'unread' CHECK(status IN ('unread','read','archived')),
                 expires_at TEXT, created_by TEXT NOT NULL, created_at TEXT NOT NULL)""",
            "CREATE INDEX IF NOT EXISTS agent_messages_inbox ON agent_messages(organization_id,to_agent_ref,status,created_at DESC)",
            """CREATE OR REPLACE FUNCTION continuara_can_agent_workspace(candidate TEXT) RETURNS BOOLEAN
               LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               SELECT continuara_can_org(candidate) OR EXISTS(
                 SELECT 1 FROM api_tokens t JOIN agent_profiles a ON a.organization_id=candidate AND a.agent_ref=t.subject_ref AND a.owner_id=t.user_id
                 JOIN agent_project_bindings b ON b.agent_profile_id=a.id AND b.project_id=t.project_id AND b.status='active'
                 WHERE t.id=NULLIF(current_setting('continuara.token_id',true),'') AND t.revoked_at IS NULL
                 AND (t.expires_at IS NULL OR t.expires_at>to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))
               ) $$""",
            """CREATE OR REPLACE FUNCTION continuara_current_agent_ref() RETURNS TEXT
               LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               SELECT t.subject_ref FROM api_tokens t WHERE t.id=NULLIF(current_setting('continuara.token_id',true),'')
               AND t.revoked_at IS NULL LIMIT 1 $$""",
            """CREATE OR REPLACE FUNCTION continuara_workspace_todos(max_rows INTEGER DEFAULT 100)
               RETURNS TABLE(id TEXT,project_id TEXT,project_slug TEXT,project_name TEXT,task_number INTEGER,title TEXT,status TEXT,priority INTEGER,progress_summary TEXT,next_step TEXT,due_at TEXT,updated_at TEXT)
               LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
               SELECT t.id,b.project_id,b.project_slug,b.project_name,t.task_number,t.title,t.status,t.priority,t.progress_summary,t.next_step,t.due_at,t.updated_at
               FROM api_tokens tok JOIN agent_profiles a ON a.agent_ref=tok.subject_ref AND a.owner_id=tok.user_id AND a.status='active'
               JOIN agent_project_bindings b ON b.agent_profile_id=a.id AND b.status='active' AND b.scopes::jsonb @> '[\"tasks:read\"]'::jsonb
               JOIN tasks t ON t.project_id=b.project_id AND t.deleted_at IS NULL
               WHERE tok.id=NULLIF(current_setting('continuara.token_id',true),'') AND tok.revoked_at IS NULL
                 AND (t.assignee_ref=a.agent_ref OR a.agent_ref=ANY(ARRAY(SELECT jsonb_array_elements_text(t.watchers::jsonb))))
                 AND t.status NOT IN ('done','cancelled') ORDER BY t.priority DESC,t.updated_at DESC LIMIT LEAST(GREATEST(max_rows,1),200) $$""",
            "ALTER TABLE agent_profiles ENABLE ROW LEVEL SECURITY", "ALTER TABLE agent_profiles FORCE ROW LEVEL SECURITY",
            "ALTER TABLE agent_project_bindings ENABLE ROW LEVEL SECURITY", "ALTER TABLE agent_project_bindings FORCE ROW LEVEL SECURITY",
            "ALTER TABLE repository_bindings ENABLE ROW LEVEL SECURITY", "ALTER TABLE repository_bindings FORCE ROW LEVEL SECURITY",
            "CREATE POLICY agent_profiles_tenant ON agent_profiles USING (continuara_can_agent_workspace(organization_id)) WITH CHECK (continuara_can_org(organization_id))",
            "CREATE POLICY agent_project_bindings_tenant ON agent_project_bindings USING (continuara_can_agent_workspace(organization_id)) WITH CHECK (continuara_can_org(organization_id))",
            "CREATE POLICY repository_bindings_tenant ON repository_bindings USING (continuara_can_org(organization_id) OR continuara_can_project(project_id)) WITH CHECK (continuara_can_org(organization_id) OR continuara_can_project(project_id))",
            "ALTER TABLE workspace_policies ENABLE ROW LEVEL SECURITY", "ALTER TABLE workspace_policies FORCE ROW LEVEL SECURITY",
            "CREATE POLICY workspace_policies_tenant ON workspace_policies USING (continuara_can_agent_workspace(organization_id)) WITH CHECK (continuara_can_org(organization_id))",
            "ALTER TABLE agent_relationships ENABLE ROW LEVEL SECURITY", "ALTER TABLE agent_relationships FORCE ROW LEVEL SECURITY",
            "CREATE POLICY agent_relationships_tenant ON agent_relationships USING (continuara_can_agent_workspace(organization_id)) WITH CHECK (continuara_can_org(organization_id))",
            "ALTER TABLE cross_project_handoffs ENABLE ROW LEVEL SECURITY", "ALTER TABLE cross_project_handoffs FORCE ROW LEVEL SECURITY",
            "CREATE POLICY cross_project_handoffs_select ON cross_project_handoffs FOR SELECT USING (continuara_can_org(organization_id) OR (continuara_can_agent_workspace(organization_id) AND continuara_current_agent_ref() IN (from_agent_ref,to_agent_ref)))",
            "CREATE POLICY cross_project_handoffs_insert ON cross_project_handoffs FOR INSERT WITH CHECK (continuara_can_org(organization_id) OR (continuara_can_agent_workspace(organization_id) AND continuara_current_agent_ref()=from_agent_ref))",
            "CREATE POLICY cross_project_handoffs_update ON cross_project_handoffs FOR UPDATE USING (continuara_can_org(organization_id) OR (continuara_can_agent_workspace(organization_id) AND continuara_current_agent_ref() IN (from_agent_ref,to_agent_ref))) WITH CHECK (continuara_can_org(organization_id) OR (continuara_can_agent_workspace(organization_id) AND continuara_current_agent_ref() IN (from_agent_ref,to_agent_ref)))",
            "ALTER TABLE agent_messages ENABLE ROW LEVEL SECURITY", "ALTER TABLE agent_messages FORCE ROW LEVEL SECURITY",
            "CREATE POLICY agent_messages_select ON agent_messages FOR SELECT USING (continuara_can_org(organization_id) OR (continuara_can_agent_workspace(organization_id) AND continuara_current_agent_ref() IN (from_agent_ref,to_agent_ref)))",
            "CREATE POLICY agent_messages_insert ON agent_messages FOR INSERT WITH CHECK (continuara_can_org(organization_id) OR (continuara_can_agent_workspace(organization_id) AND continuara_current_agent_ref()=from_agent_ref))",
            "CREATE POLICY agent_messages_update ON agent_messages FOR UPDATE USING (continuara_can_org(organization_id) OR (continuara_can_agent_workspace(organization_id) AND continuara_current_agent_ref()=to_agent_ref)) WITH CHECK (continuara_can_org(organization_id) OR (continuara_can_agent_workspace(organization_id) AND continuara_current_agent_ref()=to_agent_ref))",
        ),
    ),
    (
        42,
        "backfill-portable-agent-profiles",
        (
            """INSERT INTO agent_profiles(id,organization_id,owner_id,agent_ref,name,role,capabilities,working_contract,status,version,created_by,updated_by,created_at,updated_at)
               SELECT md5(random()::text || clock_timestamp()::text || seed.organization_id || seed.subject_ref),seed.organization_id,seed.user_id,seed.subject_ref,
                      COALESCE(NULLIF(seed.name,''),seed.subject_ref),'','[]','','active',1,seed.user_id,seed.user_id,seed.created_at,seed.created_at
               FROM (SELECT DISTINCT ON (p.organization_id,t.subject_ref) p.organization_id,t.user_id,t.subject_ref,t.name,t.created_at
                     FROM api_tokens t JOIN projects p ON p.id=t.project_id
                     WHERE t.project_id IS NOT NULL AND t.subject_ref IS NOT NULL AND t.revoked_at IS NULL
                     ORDER BY p.organization_id,t.subject_ref,t.created_at,t.id) seed
               WHERE NOT EXISTS(SELECT 1 FROM agent_profiles a WHERE a.organization_id=seed.organization_id AND a.agent_ref=seed.subject_ref)
               ON CONFLICT(organization_id,agent_ref) DO NOTHING""",
            """INSERT INTO agent_project_bindings(id,organization_id,agent_profile_id,project_id,scopes,status,created_by,created_at,project_slug,project_name)
               SELECT md5(random()::text || clock_timestamp()::text || a.id || p.id),p.organization_id,a.id,p.id,MAX(t.scopes),'active',t.user_id,MIN(t.created_at),p.slug,p.name
               FROM api_tokens t JOIN projects p ON p.id=t.project_id
               JOIN agent_profiles a ON a.organization_id=p.organization_id AND a.agent_ref=t.subject_ref AND a.owner_id=t.user_id
               WHERE t.project_id IS NOT NULL AND t.subject_ref IS NOT NULL AND t.revoked_at IS NULL
               GROUP BY p.organization_id,a.id,p.id,t.user_id,p.slug,p.name
               ON CONFLICT(agent_profile_id,project_id) DO NOTHING""",
        ),
    ),
)


from .shared_knowledge import POSTGRES as _KNOWLEDGE_POSTGRES

POSTGRES_FORWARD_MIGRATIONS += ((43, "explicit-knowledge-publication", _KNOWLEDGE_POSTGRES + (
    "DROP INDEX repository_bindings_remote",
    "CREATE UNIQUE INDEX repository_bindings_remote ON repository_bindings(organization_id,project_id,remote_fingerprint) WHERE remote_fingerprint IS NOT NULL AND status='active'",
    "ALTER TABLE agent_devices ADD COLUMN pairing_id TEXT REFERENCES device_pairings(id)",
    "ALTER TABLE cross_project_handoffs ADD COLUMN target_task_id TEXT REFERENCES tasks(id)",
    "ALTER TABLE agent_messages ADD COLUMN reply_to TEXT REFERENCES agent_messages(id)",
)),)


from .billing import POSTGRES as _BILLING_POSTGRES

POSTGRES_FORWARD_MIGRATIONS += ((44, "yookassa-test-billing", _BILLING_POSTGRES),)

from .memory_maintenance import MIGRATION as _MEMORY_MAINTENANCE
POSTGRES_FORWARD_MIGRATIONS += ((45, "governed-memory-maintenance", _MEMORY_MAINTENANCE),)


def _migration_checksum(name: str, statements: tuple[str, ...]) -> str:
    payload = name + "\n" + "\n-- statement --\n".join(statement.strip() for statement in statements)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class DatabaseIntegrityError(Exception):
    pass


class Connection(Protocol):
    def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any: ...


class PostgresConnection:
    def __init__(self, raw: Any):
        self.raw = raw

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        return self.raw.execute(query.replace("?", "%s"), params)


class Database:
    backend = "sqlite"

    def __init__(self, path: Path):
        self.path = path

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.executescript(SCHEMA)
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(api_tokens)")}
            if "project_id" not in columns:
                connection.execute("ALTER TABLE api_tokens ADD COLUMN project_id TEXT REFERENCES projects(id) ON DELETE RESTRICT")
            if "subject_ref" not in columns:
                connection.execute("ALTER TABLE api_tokens ADD COLUMN subject_ref TEXT")
            connection.execute("CREATE INDEX IF NOT EXISTS api_tokens_project ON api_tokens(project_id, revoked_at)")
            connection.execute("CREATE INDEX IF NOT EXISTS api_tokens_subject ON api_tokens(subject_ref, revoked_at)")
            connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(2)")
            self._initialize_team_schema(connection)
            self._initialize_auth_schema(connection)

    def validate_schema(self) -> None:
        if not self.path.exists():
            raise DatabaseIntegrityError("database schema is not initialized")
        with self.connect() as connection:
            row = connection.execute("SELECT max(version) AS version FROM schema_version").fetchone()
        if not row or int(row["version"] or 0) < SQLITE_SCHEMA_VERSION:
            raise DatabaseIntegrityError("database schema is older than this application")

    @contextmanager
    def principal_context(self, principal: dict[str, Any]) -> Iterator[None]:
        token = _request_identity.set(_principal_settings(principal))
        try:
            yield
        finally:
            _request_identity.reset(token)

    @contextmanager
    def authentication_context(self, credential_id: str, kind: str) -> Iterator[None]:
        token = _request_identity.set({"user_id": "", "principal_kind": "authentication", "bound_project_id": "", "is_operator": "false", "token_id": credential_id if kind == "token" else "", "session_id": credential_id if kind == "session" else ""})
        try:
            yield
        finally:
            _request_identity.reset(token)

    def _initialize_team_schema(self, connection: sqlite3.Connection) -> None:
        connection.executescript(SQLITE_TEAM_SCHEMA)
        project_columns = {row["name"] for row in connection.execute("PRAGMA table_info(projects)")}
        if "organization_id" not in project_columns:
            connection.execute("ALTER TABLE projects ADD COLUMN organization_id TEXT REFERENCES organizations(id) ON DELETE RESTRICT")
        if "version" not in project_columns:
            connection.execute("ALTER TABLE projects ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        memory_columns = {row["name"] for row in connection.execute("PRAGMA table_info(memories)")}
        if "version" not in memory_columns:
            connection.execute("ALTER TABLE memories ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        task_columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
        if "version" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        connection.execute(
            """INSERT OR IGNORE INTO organizations(id,slug,name,owner_id)
               SELECT 'org-' || id,'legacy-' || replace(substr(id,1,12),'-',''),name || ' organization',id FROM users"""
        )
        connection.execute(
            """INSERT OR IGNORE INTO organization_memberships(organization_id,user_id,role)
               SELECT 'org-' || id,id,'owner' FROM users"""
        )
        connection.execute("UPDATE projects SET organization_id='org-' || owner_id WHERE organization_id IS NULL")
        connection.execute(
            """INSERT OR IGNORE INTO project_grants(id,project_id,user_id,role,created_by)
               SELECT 'grant-' || id || '-' || owner_id,id,owner_id,'project_admin',owner_id FROM projects"""
        )
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS projects_organization_slug ON projects(organization_id,slug)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(3)")

    def _initialize_auth_schema(self, connection: sqlite3.Connection) -> None:
        user_columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)")}
        if "username" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN username TEXT")
        if "password_hash" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN password_hash TEXT")
        if "password_updated_at" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN password_updated_at TEXT")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_username_unique ON users(username) WHERE username IS NOT NULL")
        connection.executescript(SQLITE_AUTH_SCHEMA)
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(4)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(5)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(6)")
        connection.executescript(SQLITE_CONTEXT_SCHEMA)
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(7)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(8)")
        task_columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
        if "type" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN type TEXT NOT NULL DEFAULT 'task'")
        if "parent_id" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN parent_id TEXT REFERENCES tasks(id) ON DELETE SET NULL")
        if "acceptance_criteria" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN acceptance_criteria TEXT NOT NULL DEFAULT '[]'")
        if "dependencies" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN dependencies TEXT NOT NULL DEFAULT '[]'")
        if "assignee_ref" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN assignee_ref TEXT")
        if "watchers" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN watchers TEXT NOT NULL DEFAULT '[]'")
        if "due_at" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN due_at TEXT")
        if "started_at" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN started_at TEXT")
        if "completed_at" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN completed_at TEXT")
        connection.execute("CREATE INDEX IF NOT EXISTS tasks_parent ON tasks(project_id,parent_id,position)")
        connection.executescript(SQLITE_WORK_SCHEMA)
        version_9_applied = connection.execute("SELECT 1 FROM schema_version WHERE version=9").fetchone()
        if not version_9_applied:
            connection.execute(
                """INSERT OR IGNORE INTO activities(id,project_id,object_type,object_id,event_type,payload,created_by,created_at)
                   SELECT e.id,t.project_id,'work_item',e.task_id,'task.' || e.event_type,e.payload,e.created_by,e.created_at
                   FROM task_events e JOIN tasks t ON t.id=e.task_id"""
            )
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(9)")
        connection.execute("CREATE INDEX IF NOT EXISTS tasks_assignee ON tasks(project_id,assignee_ref,status,updated_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS tasks_due ON tasks(project_id,due_at)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(10)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(11)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(12)")
        for table in ("tasks", "memories", "resources"):
            columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
            if "deleted_at" not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN deleted_at TEXT")
            if "deleted_by" not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN deleted_by TEXT")
            if "deletion_reason" not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN deletion_reason TEXT NOT NULL DEFAULT ''")
        connection.execute("CREATE INDEX IF NOT EXISTS tasks_trash ON tasks(project_id,deleted_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS memories_trash ON memories(project_id,deleted_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS resources_trash ON resources(project_id,deleted_at)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(13)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS idempotency_records (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 principal_id TEXT NOT NULL, operation TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                 request_hash TEXT NOT NULL, response_json TEXT, created_at TEXT NOT NULL,
                 completed_at TEXT, UNIQUE(project_id,principal_id,operation,idempotency_key))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idempotency_records_project_time ON idempotency_records(project_id,created_at DESC)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(14)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS coordination_requests (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 work_item_id TEXT REFERENCES tasks(id) ON DELETE RESTRICT,
                 request_type TEXT NOT NULL CHECK(request_type IN ('question','action','approval','review')),
                 from_principal TEXT NOT NULL, on_behalf_of TEXT, to_principal TEXT NOT NULL,
                 subject TEXT NOT NULL, context TEXT NOT NULL DEFAULT '', expected_response TEXT NOT NULL DEFAULT '',
                 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','acknowledged','answered','resolved','cancelled','expired')),
                 response TEXT NOT NULL DEFAULT '', due_at TEXT, expires_at TEXT,
                 acknowledged_at TEXT, answered_at TEXT, resolved_at TEXT, cancelled_at TEXT,
                 created_by TEXT NOT NULL, updated_by TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS coordination_requests_inbox ON coordination_requests(project_id,to_principal,status,updated_at DESC)")
        connection.execute("CREATE INDEX IF NOT EXISTS coordination_requests_task ON coordination_requests(project_id,work_item_id,status,updated_at DESC)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(15)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS device_pairings (
                 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                 project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 code_hash TEXT NOT NULL, name TEXT NOT NULL, harness TEXT NOT NULL, subject_ref TEXT NOT NULL,
                 scopes TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT, created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS device_pairings_expiry ON device_pairings(expires_at,used_at)")
        pairing_columns = {row["name"] for row in connection.execute("PRAGMA table_info(device_pairings)")}
        if "organization_id" not in pairing_columns:
            connection.execute("ALTER TABLE device_pairings ADD COLUMN organization_id TEXT REFERENCES organizations(id) ON DELETE CASCADE")
        if "auto_discover" not in pairing_columns:
            connection.execute("ALTER TABLE device_pairings ADD COLUMN auto_discover INTEGER NOT NULL DEFAULT 0")
        if "session_id" not in pairing_columns:
            connection.execute("ALTER TABLE device_pairings ADD COLUMN session_id TEXT REFERENCES web_sessions(id) ON DELETE SET NULL")
        connection.execute("UPDATE device_pairings SET organization_id=(SELECT organization_id FROM projects WHERE projects.id=device_pairings.project_id) WHERE organization_id IS NULL")
        connection.execute("CREATE INDEX IF NOT EXISTS device_pairings_organization ON device_pairings(organization_id,created_at DESC)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS agent_devices (
                 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                 project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 access_token_id TEXT REFERENCES api_tokens(id) ON DELETE SET NULL,
                 name TEXT NOT NULL, harness TEXT NOT NULL, subject_ref TEXT NOT NULL, scopes TEXT NOT NULL,
                 refresh_hash TEXT NOT NULL, refresh_expires_at TEXT NOT NULL, last_seen_at TEXT,
                 rotated_at TEXT, revoked_at TEXT, created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS agent_devices_project ON agent_devices(project_id,revoked_at,created_at DESC)")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS agent_devices_access_token ON agent_devices(access_token_id) WHERE access_token_id IS NOT NULL")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(16)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(17)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(18)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS memory_revisions (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
                 kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
                 confidence REAL NOT NULL, source_ref TEXT, tags TEXT NOT NULL,
                 changed_by TEXT NOT NULL, change_type TEXT NOT NULL,
                 source_resource_id TEXT REFERENCES resources(id) ON DELETE SET NULL,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 UNIQUE(memory_id,revision))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS memory_revisions_project_time ON memory_revisions(project_id,created_at DESC)")
        version_19_applied = connection.execute("SELECT 1 FROM schema_version WHERE version=19").fetchone()
        if not version_19_applied:
            connection.execute(
                """INSERT OR IGNORE INTO memory_revisions(id,project_id,memory_id,revision,kind,title,body,status,confidence,source_ref,tags,changed_by,change_type,created_at)
                     SELECT 'memory-revision-' || id || '-' || version,project_id,id,version,kind,title,body,status,confidence,source_ref,tags,created_by,'migration_snapshot',updated_at FROM memories"""
            )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS resource_revisions (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 resource_id TEXT NOT NULL REFERENCES resources(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
                 kind TEXT NOT NULL, title TEXT NOT NULL, locator TEXT NOT NULL, l0_abstract TEXT NOT NULL,
                 l1_overview TEXT NOT NULL, status TEXT NOT NULL, fingerprint TEXT, metadata TEXT NOT NULL,
                 changed_by TEXT NOT NULL, change_type TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 UNIQUE(resource_id,revision))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS resource_revisions_project_time ON resource_revisions(project_id,created_at DESC)")
        if not version_19_applied:
            connection.execute(
                """INSERT OR IGNORE INTO resource_revisions(id,project_id,resource_id,revision,kind,title,locator,l0_abstract,l1_overview,status,fingerprint,metadata,changed_by,change_type,created_at)
                     SELECT 'resource-revision-' || id || '-' || version,project_id,id,version,kind,title,locator,l0_abstract,l1_overview,status,fingerprint,metadata,created_by,'migration_snapshot',updated_at FROM resources"""
            )
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(19)")
        version_20_applied = connection.execute("SELECT 1 FROM schema_version WHERE version=20").fetchone()
        connection.execute(
            """CREATE TABLE IF NOT EXISTS work_item_revisions (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 work_item_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
                 snapshot TEXT NOT NULL, changed_by TEXT NOT NULL, change_type TEXT NOT NULL,
                 change_reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 UNIQUE(work_item_id,revision))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS work_item_revisions_project_time ON work_item_revisions(project_id,created_at DESC)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS project_revisions (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
                 snapshot TEXT NOT NULL, changed_by TEXT NOT NULL, change_type TEXT NOT NULL,
                 change_reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 UNIQUE(project_id,revision))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS project_revisions_project_time ON project_revisions(project_id,created_at DESC)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS project_milestones (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', manifest TEXT NOT NULL,
                 created_by TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS project_milestones_project_time ON project_milestones(project_id,created_at DESC)")
        if not version_20_applied:
            for row in connection.execute("SELECT * FROM tasks").fetchall():
                task = dict(row)
                snapshot = {key: task.get(key) for key in ('title','description','status','priority','position','progress_summary','next_step','result_summary','type','parent_id','assignee_ref','due_at','started_at','completed_at','deleted_at','deletion_reason')}
                for key in ('acceptance_criteria','dependencies','watchers'):
                    snapshot[key] = json.loads(task.get(key) or '[]')
                connection.execute("INSERT OR IGNORE INTO work_item_revisions(id,project_id,work_item_id,revision,snapshot,changed_by,change_type,created_at) VALUES(?,?,?,?,?,?,?,?)", (f"work-item-revision-{task['id']}-{task['version']}",task['project_id'],task['id'],task['version'],json.dumps(snapshot,ensure_ascii=False),task['created_by'],'migration_snapshot',task['updated_at']))
            for row in connection.execute("SELECT * FROM projects").fetchall():
                project = dict(row)
                snapshot = {key: project.get(key) for key in ('name','slug','instructions')}
                connection.execute("INSERT OR IGNORE INTO project_revisions(id,project_id,revision,snapshot,changed_by,change_type,created_at) VALUES(?,?,?,?,?,?,?)", (f"project-revision-{project['id']}-{project['version']}",project['id'],project['version'],json.dumps(snapshot,ensure_ascii=False),project['owner_id'],'migration_snapshot',project['updated_at']))
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(20)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS auth_rate_limits (
                 key_digest TEXT PRIMARY KEY, window_started TEXT NOT NULL,
                 attempts INTEGER NOT NULL CHECK(attempts > 0), expires_at TEXT NOT NULL)"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS auth_rate_limits_expiry ON auth_rate_limits(expires_at)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(21)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS password_reset_tokens (
                 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                 secret_hash TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT,
                 created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS password_reset_tokens_expiry ON password_reset_tokens(user_id,used_at,expires_at)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(22)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(23)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(24)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS project_invites (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 project_role TEXT NOT NULL CHECK(project_role IN ('project_admin','editor','reviewer','viewer','auditor')),
                 organization_role TEXT NOT NULL DEFAULT 'member' CHECK(organization_role='member'),
                 secret_hash TEXT NOT NULL, max_uses INTEGER NOT NULL DEFAULT 1 CHECK(max_uses=1), uses INTEGER NOT NULL DEFAULT 0,
                 expires_at TEXT NOT NULL, revoked_at TEXT, revoked_by TEXT REFERENCES users(id) ON DELETE SET NULL,
                 last_accepted_at TEXT, created_by TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS project_invites_project_status ON project_invites(project_id,revoked_at,expires_at)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(25)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(26)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(27)")
        task_columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
        if "work_kind" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN work_kind TEXT")
        if "domains" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN domains TEXT NOT NULL DEFAULT '[]'")
        if "defect" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN defect TEXT")
        request_columns = {row["name"] for row in connection.execute("PRAGMA table_info(coordination_requests)")}
        for column, ddl in (
            ("domain", "TEXT NOT NULL DEFAULT 'general'"),
            ("blocking", "INTEGER NOT NULL DEFAULT 1"),
            ("decision", "TEXT"),
            ("decided_by", "TEXT"),
            ("decided_at", "TEXT"),
        ):
            if column not in request_columns:
                connection.execute(f"ALTER TABLE coordination_requests ADD COLUMN {column} {ddl}")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS plan_proposals (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 title TEXT NOT NULL, goal TEXT NOT NULL, horizon_start TEXT, horizon_end TEXT,
                 assumptions TEXT NOT NULL DEFAULT '[]', changes TEXT NOT NULL,
                 status TEXT NOT NULL DEFAULT 'proposed', selected_change_ids TEXT NOT NULL DEFAULT '[]',
                 result TEXT NOT NULL DEFAULT '{}', created_by TEXT NOT NULL, decided_by TEXT,
                 version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 decided_at TEXT, updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS plan_proposals_project_status ON plan_proposals(project_id,status,updated_at DESC)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(28)")
        run_columns = {row["name"] for row in connection.execute("PRAGMA table_info(runs)")}
        for column, ddl in (("heartbeat_at", "TEXT"), ("lease_expires_at", "TEXT"), ("release_reason", "TEXT NOT NULL DEFAULT ''")):
            if column not in run_columns:
                connection.execute(f"ALTER TABLE runs ADD COLUMN {column} {ddl}")
        connection.execute("UPDATE runs SET heartbeat_at=COALESCE(heartbeat_at,started_at),lease_expires_at=COALESCE(lease_expires_at,finished_at,started_at) WHERE heartbeat_at IS NULL OR lease_expires_at IS NULL")
        connection.execute("CREATE INDEX IF NOT EXISTS runs_task_lease ON runs(project_id,task_id,status,lease_expires_at)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(29)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS product_feedback (
                 id TEXT PRIMARY KEY, feedback_number INTEGER NOT NULL UNIQUE, sender_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                 sender_principal_id TEXT NOT NULL, category TEXT NOT NULL, component TEXT NOT NULL, severity TEXT NOT NULL,
                 summary TEXT NOT NULL, details TEXT NOT NULL, reproduction_steps TEXT NOT NULL DEFAULT '[]', expected_behavior TEXT NOT NULL DEFAULT '',
                 client_version TEXT NOT NULL DEFAULT '', source_ref TEXT, status TEXT NOT NULL DEFAULT 'new', operator_note TEXT NOT NULL DEFAULT '',
                 idempotency_key TEXT, request_hash TEXT, version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 UNIQUE(sender_principal_id,idempotency_key))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS product_feedback_status ON product_feedback(status,severity,created_at DESC)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS product_feedback_events (
                 id TEXT PRIMARY KEY, feedback_id TEXT NOT NULL REFERENCES product_feedback(id) ON DELETE CASCADE,
                 event_type TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}', actor_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS product_feedback_events_time ON product_feedback_events(feedback_id,created_at DESC)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(30)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS document_nodes (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 kind TEXT NOT NULL CHECK(kind IN ('folder','page')), title TEXT NOT NULL,
                 parent_id TEXT REFERENCES document_nodes(id) ON DELETE RESTRICT, content TEXT NOT NULL DEFAULT '',
                 summary TEXT NOT NULL DEFAULT '', position REAL NOT NULL DEFAULT 1000,
                 work_item_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
                 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
                 created_by TEXT NOT NULL, updated_by TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS document_nodes_tree ON document_nodes(project_id,parent_id,status,position,title)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS document_node_revisions (
                 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 node_id TEXT NOT NULL REFERENCES document_nodes(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
                 snapshot TEXT NOT NULL, changed_by TEXT NOT NULL, change_reason TEXT NOT NULL DEFAULT '',
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 UNIQUE(node_id,revision))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS document_revisions_node ON document_node_revisions(project_id,node_id,revision DESC)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(31)")
        project_columns = {row["name"] for row in connection.execute("PRAGMA table_info(projects)")}
        if "status" not in project_columns:
            connection.execute("ALTER TABLE projects ADD COLUMN status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived'))")
        connection.execute("CREATE INDEX IF NOT EXISTS projects_organization_status ON projects(organization_id,status,updated_at DESC)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(33)")
        user_columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)")}
        if "email" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN email TEXT")
        if "email_verified_at" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN email_verified_at TEXT")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email_unique ON users(lower(email)) WHERE email IS NOT NULL")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS email_login_challenges (
                 id TEXT PRIMARY KEY, email TEXT NOT NULL, user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
                 code_hash TEXT NOT NULL, expires_at TEXT NOT NULL, consumed_at TEXT,
                 attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS email_login_challenges_lookup ON email_login_challenges(email,consumed_at,expires_at)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(34)")
        task_columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
        if "labels" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN labels TEXT NOT NULL DEFAULT '[]'")
        if "checklist" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN checklist TEXT NOT NULL DEFAULT '[]'")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(35)")
        invite_columns = {row["name"] for row in connection.execute("PRAGMA table_info(project_invites)")}
        if "recipient_email" not in invite_columns:
            connection.execute("ALTER TABLE project_invites ADD COLUMN recipient_email TEXT")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(36)")
        task_columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
        for column, ddl in (("properties", "TEXT NOT NULL DEFAULT '[]'"), ("related_tasks", "TEXT NOT NULL DEFAULT '[]'"), ("duplicate_of_id", "TEXT REFERENCES tasks(id) ON DELETE SET NULL"), ("resource_ids", "TEXT NOT NULL DEFAULT '[]'")):
            if column not in task_columns:
                connection.execute(f"ALTER TABLE tasks ADD COLUMN {column} {ddl}")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(37)")
        invite_columns = {row["name"] for row in connection.execute("PRAGMA table_info(project_invites)")}
        for column, ddl in (("delivery_status", "TEXT NOT NULL DEFAULT 'not_requested'"), ("delivery_attempts", "INTEGER NOT NULL DEFAULT 0"), ("last_delivery_at", "TEXT"), ("last_delivery_error", "TEXT")):
            if column not in invite_columns:
                connection.execute(f"ALTER TABLE project_invites ADD COLUMN {column} {ddl}")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(38)")
        document_columns = {row["name"] for row in connection.execute("PRAGMA table_info(document_nodes)")}
        for column, ddl in (("aliases", "TEXT NOT NULL DEFAULT '[]'"), ("properties", "TEXT NOT NULL DEFAULT '{}'") , ("source_path", "TEXT"), ("source_fingerprint", "TEXT")):
            if column not in document_columns:
                connection.execute(f"ALTER TABLE document_nodes ADD COLUMN {column} {ddl}")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS document_nodes_source_path ON document_nodes(project_id,source_path) WHERE source_path IS NOT NULL")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(39)")
        memory_columns = {row["name"] for row in connection.execute("PRAGMA table_info(memories)")}
        if "subject_key" not in memory_columns:
            connection.execute("ALTER TABLE memories ADD COLUMN subject_key TEXT")
        revision_columns = {row["name"] for row in connection.execute("PRAGMA table_info(memory_revisions)")}
        if "subject_key" not in revision_columns:
            connection.execute("ALTER TABLE memory_revisions ADD COLUMN subject_key TEXT")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS memories_current_subject ON memories(project_id,subject_key) WHERE subject_key IS NOT NULL AND status IN ('active','confirmed') AND deleted_at IS NULL")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(40)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS agent_profiles (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, agent_ref TEXT NOT NULL,
                 name TEXT NOT NULL, role TEXT NOT NULL DEFAULT '', capabilities TEXT NOT NULL DEFAULT '[]',
                 working_contract TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active', version INTEGER NOT NULL DEFAULT 1,
                 created_by TEXT NOT NULL, updated_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                 UNIQUE(organization_id,agent_ref))"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS agent_project_bindings (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 agent_profile_id TEXT NOT NULL REFERENCES agent_profiles(id) ON DELETE CASCADE,
                 project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, scopes TEXT NOT NULL DEFAULT '[]',
                 status TEXT NOT NULL DEFAULT 'active', created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), revoked_at TEXT,
                 UNIQUE(agent_profile_id,project_id))"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS agent_project_bindings_project ON agent_project_bindings(project_id,status)")
        binding_columns = {row["name"] for row in connection.execute("PRAGMA table_info(agent_project_bindings)")}
        for column in ("project_slug", "project_name"):
            if column not in binding_columns:
                connection.execute(f"ALTER TABLE agent_project_bindings ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS repository_bindings (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                 remote_fingerprint TEXT, remote_locator TEXT, root_alias TEXT, status TEXT NOT NULL DEFAULT 'active',
                 created_by TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
        )
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS repository_bindings_remote ON repository_bindings(organization_id,remote_fingerprint) WHERE remote_fingerprint IS NOT NULL AND status='active'")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS workspace_policies (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 policy_key TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 100,
                 status TEXT NOT NULL DEFAULT 'active', supersedes_id TEXT REFERENCES workspace_policies(id) ON DELETE SET NULL,
                 version INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL, updated_by TEXT NOT NULL,
                 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(organization_id,policy_key,version))"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS agent_relationships (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 from_agent_ref TEXT NOT NULL, to_agent_ref TEXT NOT NULL, relationship_type TEXT NOT NULL,
                 working_agreement TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
                 created_by TEXT NOT NULL, created_at TEXT NOT NULL,
                 UNIQUE(organization_id,from_agent_ref,to_agent_ref,relationship_type))"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS cross_project_handoffs (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 source_project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
                 target_project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
                 from_agent_ref TEXT NOT NULL, to_agent_ref TEXT NOT NULL, subject TEXT NOT NULL,
                 context TEXT NOT NULL DEFAULT '', expected_output TEXT NOT NULL DEFAULT '', response TEXT NOT NULL DEFAULT '',
                 status TEXT NOT NULL DEFAULT 'pending', due_at TEXT, expires_at TEXT,
                 created_by TEXT NOT NULL, updated_by TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS cross_project_handoffs_inbox ON cross_project_handoffs(organization_id,to_agent_ref,status,updated_at DESC)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS agent_messages (
                 id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
                 from_agent_ref TEXT NOT NULL, to_agent_ref TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'note',
                 subject TEXT NOT NULL DEFAULT '', body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'unread',
                 expires_at TEXT, created_by TEXT NOT NULL, created_at TEXT NOT NULL)"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS agent_messages_inbox ON agent_messages(organization_id,to_agent_ref,status,created_at DESC)")
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(41)")
        connection.execute(
            """INSERT OR IGNORE INTO agent_profiles(id,organization_id,owner_id,agent_ref,name,role,capabilities,working_contract,status,version,created_by,updated_by,created_at,updated_at)
               SELECT lower(hex(randomblob(16))),p.organization_id,t.user_id,t.subject_ref,COALESCE(NULLIF(MAX(t.name),''),t.subject_ref),'','[]','','active',1,
                      t.user_id,t.user_id,MIN(t.created_at),MAX(t.created_at)
               FROM api_tokens t JOIN projects p ON p.id=t.project_id
               WHERE t.project_id IS NOT NULL AND t.subject_ref IS NOT NULL AND t.revoked_at IS NULL
               GROUP BY p.organization_id,t.user_id,t.subject_ref"""
        )
        connection.execute(
            """INSERT OR IGNORE INTO agent_project_bindings(id,organization_id,agent_profile_id,project_id,scopes,status,created_by,created_at,project_slug,project_name)
               SELECT lower(hex(randomblob(16))),p.organization_id,a.id,p.id,MAX(t.scopes),'active',t.user_id,MIN(t.created_at),p.slug,p.name
               FROM api_tokens t JOIN projects p ON p.id=t.project_id
               JOIN agent_profiles a ON a.organization_id=p.organization_id AND a.agent_ref=t.subject_ref AND a.owner_id=t.user_id
               WHERE t.project_id IS NOT NULL AND t.subject_ref IS NOT NULL AND t.revoked_at IS NULL
               GROUP BY p.organization_id,a.id,p.id,t.user_id,p.slug,p.name"""
        )
        connection.execute("INSERT OR IGNORE INTO schema_version(version) VALUES(42)")
        if not connection.execute("SELECT 1 FROM schema_version WHERE version=43").fetchone():
            connection.execute("DROP INDEX repository_bindings_remote")
            connection.execute("CREATE UNIQUE INDEX repository_bindings_remote ON repository_bindings(organization_id,project_id,remote_fingerprint) WHERE remote_fingerprint IS NOT NULL AND status='active'")
            connection.execute("ALTER TABLE agent_devices ADD COLUMN pairing_id TEXT REFERENCES device_pairings(id)")
            from .shared_knowledge import TABLES, SQLITE_TRIGGERS
            for statement in TABLES + SQLITE_TRIGGERS:
                connection.execute(statement)
            connection.execute("ALTER TABLE cross_project_handoffs ADD COLUMN target_task_id TEXT REFERENCES tasks(id)")
            connection.execute("ALTER TABLE agent_messages ADD COLUMN reply_to TEXT REFERENCES agent_messages(id)")
            connection.execute("INSERT INTO schema_version(version) VALUES(43)")
        if not connection.execute("SELECT 1 FROM schema_version WHERE version=44").fetchone():
            from .billing import TABLES as BILLING_TABLES
            for statement in BILLING_TABLES:
                connection.execute(statement)
            connection.execute("INSERT INTO schema_version(version) VALUES(44)")
        if not connection.execute("SELECT 1 FROM schema_version WHERE version=45").fetchone():
            for statement in _MEMORY_MAINTENANCE:
                connection.execute(statement)
            connection.execute("INSERT INTO schema_version(version) VALUES(45)")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        try:
            yield connection
            connection.commit()
        except sqlite3.IntegrityError as exc:
            connection.rollback()
            raise DatabaseIntegrityError(str(exc)) from exc
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


class PostgresDatabase:
    backend = "postgres"

    def __init__(self, url: str):
        self.url = url

    def initialize(self) -> None:
        with self.connect() as connection:
            for statement in POSTGRES_STATEMENTS:
                connection.execute(statement)
            connection.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT")
            connection.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT")
            connection.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_updated_at TEXT")
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_username_unique ON users(username) WHERE username IS NOT NULL")
            connection.execute(
                """DO $$ BEGIN
                   IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='projects_organization_fk') THEN
                     ALTER TABLE projects ADD CONSTRAINT projects_organization_fk
                       FOREIGN KEY(organization_id) REFERENCES organizations(id) ON DELETE RESTRICT;
                   END IF;
                   END $$"""
            )
            connection.execute(
                """INSERT INTO organizations(id,slug,name,owner_id)
                   SELECT 'org-' || id,'legacy-' || replace(substr(id,1,12),'-',''),name || ' organization',id FROM users
                   ON CONFLICT(id) DO NOTHING"""
            )
            connection.execute(
                """INSERT INTO organization_memberships(organization_id,user_id,role)
                   SELECT 'org-' || id,id,'owner' FROM users ON CONFLICT(organization_id,user_id) DO NOTHING"""
            )
            connection.execute("UPDATE projects SET organization_id='org-' || owner_id WHERE organization_id IS NULL")
            connection.execute(
                """INSERT INTO project_grants(id,project_id,user_id,role,created_by)
                   SELECT 'grant-' || id || '-' || owner_id,id,owner_id,'project_admin',owner_id FROM projects
                   ON CONFLICT(project_id,user_id) DO NOTHING"""
            )
            for version in (1, 2, 3, 4, 5, 6):
                connection.execute("INSERT INTO schema_version(version) VALUES(?) ON CONFLICT(version) DO NOTHING", (version,))
            self._apply_forward_migrations(connection)

    def _apply_forward_migrations(self, connection: PostgresConnection) -> None:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS migration_history (
                 version INTEGER PRIMARY KEY,
                 name TEXT NOT NULL,
                 checksum TEXT NOT NULL,
                 applied_at TEXT NOT NULL DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"'))"""
        )
        for version, name, statements in POSTGRES_FORWARD_MIGRATIONS:
            checksum = _migration_checksum(name, statements)
            row = connection.execute("SELECT name,checksum FROM migration_history WHERE version=?", (version,)).fetchone()
            if row:
                if row["name"] != name or row["checksum"] != checksum:
                    raise DatabaseIntegrityError(f"PostgreSQL migration {version} checksum mismatch")
                continue
            for statement in statements:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO migration_history(version,name,checksum) VALUES(?,?,?)",
                (version, name, checksum),
            )
            connection.execute("INSERT INTO schema_version(version) VALUES(?) ON CONFLICT(version) DO NOTHING", (version,))

    def validate_schema(self) -> None:
        with self.connect() as connection:
            row = connection.execute("SELECT max(version) AS version FROM schema_version").fetchone()
            if not row or int(row["version"] or 0) < POSTGRES_FORWARD_MIGRATIONS[-1][0]:
                raise DatabaseIntegrityError("database schema is older than this application; run continuara migrate-schema with the owner credential")
            for version, name, statements in POSTGRES_FORWARD_MIGRATIONS:
                expected = _migration_checksum(name, statements)
                history = connection.execute("SELECT name,checksum FROM migration_history WHERE version=?", (version,)).fetchone()
                if not history or history["name"] != name or history["checksum"] != expected:
                    raise DatabaseIntegrityError(f"PostgreSQL migration {version} is missing or has checksum drift")

    def configure_app_role(self, password: str) -> None:
        if not password:
            raise ValueError("application database password is required")
        import psycopg
        from psycopg import sql
        with psycopg.connect(self.url, autocommit=True) as raw:
            database_name = raw.execute("SELECT current_database()").fetchone()[0]
            exists = raw.execute("SELECT 1 FROM pg_roles WHERE rolname='continuara_app'").fetchone()
            statement = sql.SQL("ALTER ROLE continuara_app PASSWORD {}") if exists else sql.SQL("CREATE ROLE continuara_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}")
            raw.execute(statement.format(sql.Literal(password)))
            raw.execute("ALTER ROLE continuara_app NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
            raw.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO continuara_app").format(
                    sql.Identifier(database_name)
                )
            )
            raw.execute("GRANT USAGE ON SCHEMA public TO continuara_app")
            raw.execute("GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO continuara_app")
            raw.execute("GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO continuara_app")
            raw.execute("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO continuara_app")
            raw.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO continuara_app")
            raw.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE,SELECT ON SEQUENCES TO continuara_app")
            raw.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO continuara_app")

    @contextmanager
    def principal_context(self, principal: dict[str, Any]) -> Iterator[None]:
        token = _request_identity.set(_principal_settings(principal))
        try:
            yield
        finally:
            _request_identity.reset(token)

    @contextmanager
    def authentication_context(self, credential_id: str, kind: str) -> Iterator[None]:
        token = _request_identity.set({"user_id": "", "principal_kind": "authentication", "bound_project_id": "", "is_operator": "false", "token_id": credential_id if kind == "token" else "", "session_id": credential_id if kind == "session" else ""})
        try:
            yield
        finally:
            _request_identity.reset(token)

    @contextmanager
    def connect(self) -> Iterator[PostgresConnection]:
        import psycopg
        from psycopg.rows import dict_row

        raw = psycopg.connect(self.url, row_factory=dict_row)
        try:
            connection = PostgresConnection(raw)
            identity = _request_identity.get()
            if identity:
                for key, value in identity.items():
                    connection.execute("SELECT set_config(?, ?, true)", (f"continuara.{key}", value))
            yield connection
            raw.commit()
        except psycopg.IntegrityError as exc:
            raw.rollback()
            raise DatabaseIntegrityError(str(exc)) from exc
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.close()


def create_database(path: Path, url: str | None = None) -> Database | PostgresDatabase:
    return PostgresDatabase(url) if url else Database(path)


def _principal_settings(principal: dict[str, Any]) -> dict[str, str]:
    auth_type = str(principal.get("auth_type") or "token")
    project_id = str(principal.get("project_id") or "")
    scopes = set(principal.get("scopes") or [])
    kind = "human" if auth_type == "session" else ("agent" if project_id else "service")
    return {
        "user_id": str(principal.get("user_id") or ""),
        "principal_kind": kind,
        "bound_project_id": project_id,
        "is_operator": "true" if "admin" in scopes and not project_id else "false",
        "token_id": str(principal.get("id") or "") if auth_type != "session" else "",
        "session_id": str(principal.get("id") or "") if auth_type == "session" else "",
    }
