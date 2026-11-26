from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from .db import Database, PostgresDatabase


TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("users", ("id", "name", "username", "password_hash", "password_updated_at", "created_at")),
    ("web_sessions", ("id", "user_id", "secret_hash", "csrf_hash", "user_agent", "last_used_at", "expires_at", "revoked_at", "created_at")),
    ("organizations", ("id", "slug", "name", "owner_id", "created_at", "updated_at")),
    ("organization_memberships", ("organization_id", "user_id", "role", "created_at")),
    ("organization_invites", ("id", "organization_id", "role", "secret_hash", "max_uses", "uses", "expires_at", "revoked_at", "created_by", "created_at")),
    ("teams", ("id", "organization_id", "slug", "name", "created_by", "created_at", "updated_at")),
    ("team_memberships", ("team_id", "user_id", "role", "created_at")),
    ("projects", ("id", "owner_id", "slug", "name", "instructions", "created_at", "updated_at", "organization_id", "version")),
    ("project_grants", ("id", "project_id", "user_id", "team_id", "role", "created_by", "created_at")),
    ("project_invites", ("id", "project_id", "organization_id", "project_role", "organization_role", "secret_hash", "max_uses", "uses", "expires_at", "revoked_at", "revoked_by", "last_accepted_at", "created_by", "created_at", "recipient_email")),
    ("api_tokens", ("id", "user_id", "project_id", "subject_ref", "name", "secret_hash", "scopes", "last_used_at", "expires_at", "revoked_at", "created_at")),
    ("memories", ("id", "project_id", "kind", "title", "body", "status", "confidence", "source_ref", "tags", "created_by", "created_at", "updated_at", "version")),
    ("memory_edges", ("id", "project_id", "from_memory_id", "to_memory_id", "relation", "created_at")),
    ("tasks", ("id", "project_id", "task_number", "title", "description", "status", "priority", "position", "progress_summary", "next_step", "result_summary", "labels", "checklist", "properties", "related_tasks", "duplicate_of_id", "resource_ids", "created_by", "created_at", "updated_at", "version")),
    ("document_nodes", ("id", "project_id", "kind", "title", "parent_id", "content", "summary", "position", "work_item_id", "status", "created_by", "updated_by", "version", "created_at", "updated_at")),
    ("document_node_revisions", ("id", "project_id", "node_id", "revision", "snapshot", "changed_by", "change_reason", "created_at")),
    ("task_events", ("id", "task_id", "event_type", "payload", "created_by", "created_at")),
    ("audit_events", ("id", "organization_id", "project_id", "actor_id", "action", "target_type", "target_id", "summary", "created_at")),
)


def backup_sqlite(source: Path, backup: Path) -> None:
    source = source.resolve()
    backup = backup.resolve()
    if not source.is_file():
        raise ValueError(f"SQLite source does not exist: {source}")
    if backup.exists():
        raise ValueError(f"backup target already exists: {backup}")
    backup.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source) as source_connection, sqlite3.connect(backup) as backup_connection:
        source_connection.backup(backup_connection)
        result = backup_connection.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise ValueError("SQLite backup integrity_check failed")


def _rows(database: Database | PostgresDatabase, table: str, columns: tuple[str, ...]) -> list[dict[str, Any]]:
    with database.connect() as connection:
        return _rows_from_connection(connection, table, columns)


def _rows_from_connection(connection: Any, table: str, columns: tuple[str, ...]) -> list[dict[str, Any]]:
    column_sql = ",".join(columns)
    order_sql = ",".join(columns[:2])
    rows = connection.execute(f"SELECT {column_sql} FROM {table} ORDER BY {order_sql}").fetchall()
    return [dict(row) for row in rows]


def _fingerprint(rows: list[dict[str, Any]]) -> str:
    payload = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def verify_databases(source: Database, target: PostgresDatabase) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table, columns in TABLES:
        source_rows = _rows(source, table, columns)
        target_rows = _rows(target, table, columns)
        if len(source_rows) != len(target_rows) or _fingerprint(source_rows) != _fingerprint(target_rows):
            raise ValueError(f"migration verification failed for table {table}")
        counts[table] = len(source_rows)
    return counts


def migrate_sqlite_to_postgres(source_path: Path, target_url: str, backup_path: Path, verify_only: bool = False) -> dict[str, Any]:
    if not verify_only:
        backup_sqlite(source_path, backup_path)
    source = Database(source_path)
    target = PostgresDatabase(target_url)
    if not verify_only:
        source.initialize()
    target.initialize()
    if verify_only:
        return {"verified": True, "counts": verify_databases(source, target)}
    source_rows_by_table = {table: _rows(source, table, columns) for table, columns in TABLES}
    with target.connect() as target_connection:
        existing = target_connection.execute("SELECT COUNT(*) AS value FROM users").fetchone()["value"]
        if existing:
            raise ValueError("PostgreSQL target is not empty")
        for table, columns in TABLES:
            rows = source_rows_by_table[table]
            if not rows:
                continue
            placeholders = ",".join("?" for _ in columns)
            column_sql = ",".join(columns)
            for row in rows:
                target_connection.execute(
                    f"INSERT INTO {table}({column_sql}) VALUES({placeholders})",
                    tuple(row[column] for column in columns),
                )
        for table, columns in TABLES:
            source_rows = source_rows_by_table[table]
            target_rows = _rows_from_connection(target_connection, table, columns)
            if len(source_rows) != len(target_rows) or _fingerprint(source_rows) != _fingerprint(target_rows):
                raise ValueError(f"migration verification failed for table {table}; PostgreSQL transaction rolled back")
    counts = {table: len(source_rows_by_table[table]) for table, _ in TABLES}
    return {"verified": True, "backup": str(backup_path.resolve()), "counts": counts}
