from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any

from .db import Database, PostgresDatabase


FORMAT = "continuara.project-state"
FORMAT_VERSION = 4
TABLES = (
    "memories", "resources", "tasks", "runs", "task_events", "activities",
    "checkpoints", "context_retrievals", "context_retrieval_items", "memory_edges",
    "lesson_proposals", "memory_revisions", "resource_revisions", "coordination_requests",
    "work_item_revisions", "project_revisions", "project_milestones", "plan_proposals",
    "document_nodes", "document_node_revisions",
)
LEGACY_V3_TABLES = tuple(table for table in TABLES if table not in {"document_nodes", "document_node_revisions"})
LEGACY_V2_TABLES = tuple(table for table in LEGACY_V3_TABLES if table != "plan_proposals")
PROJECT_TABLES = set(TABLES) - {"task_events", "context_retrieval_items"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _project(connection: Any, reference: str) -> dict[str, Any] | None:
    row = connection.execute("SELECT id,slug,name,instructions,version FROM projects WHERE id=?", (reference,)).fetchone()
    if row:
        return dict(row)
    rows = connection.execute("SELECT id,slug,name,instructions,version FROM projects WHERE slug=? ORDER BY id", (reference,)).fetchall()
    if len(rows) > 1:
        raise ValueError("project slug is ambiguous; use the project id")
    return dict(rows[0]) if rows else None


def _rows(connection: Any, table: str, project_id: str) -> list[dict[str, Any]]:
    if table == "task_events":
        selected = connection.execute("SELECT e.* FROM task_events e JOIN tasks t ON t.id=e.task_id WHERE t.project_id=?", (project_id,)).fetchall()
    elif table == "context_retrieval_items":
        selected = connection.execute("SELECT i.* FROM context_retrieval_items i JOIN context_retrievals r ON r.id=i.retrieval_id WHERE r.project_id=?", (project_id,)).fetchall()
    else:
        selected = connection.execute(f"SELECT * FROM {table} WHERE project_id=?", (project_id,)).fetchall()
    values = [dict(row) for row in selected]
    return sorted(values, key=lambda value: json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))


def export_project(database: Database | PostgresDatabase, reference: str) -> dict[str, Any]:
    with database.connect() as connection:
        project = _project(connection, reference)
        if not project:
            raise ValueError("project not found")
        schema = connection.execute("SELECT max(version) AS version FROM schema_version").fetchone()
        records = {table: _rows(connection, table, project["id"]) for table in TABLES}
    payload = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "schema_version": int(schema["version"]),
        "exported_at": _now(),
        "project": project,
        "records": records,
    }
    _validate_closed_graph(payload, records)
    return payload


def write_export(path: Path, payload: dict[str, Any]) -> None:
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
    except Exception:
        path.unlink(missing_ok=True)
        raise


def read_export(path: Path, maximum_bytes: int = 100 * 1024 * 1024) -> dict[str, Any]:
    path = path.expanduser().resolve()
    if path.stat().st_size > maximum_bytes:
        raise ValueError("project export exceeds the 100 MiB metadata limit")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("invalid project export") from exc
    if not isinstance(value, dict) or value.get("format") != FORMAT or value.get("format_version") not in (2, 3, FORMAT_VERSION):
        raise ValueError("unsupported project export format")
    expected = set(LEGACY_V2_TABLES if value.get("format_version") == 2 else LEGACY_V3_TABLES if value.get("format_version") == 3 else TABLES)
    if not isinstance(value.get("records"), dict) or set(value["records"]) != expected:
        raise ValueError("project export table set is incomplete or unsupported")
    if value.get("format_version") == 2:
        value["records"]["plan_proposals"] = []
    if value.get("format_version") in (2, 3):
        value["records"]["document_nodes"] = []
        value["records"]["document_node_revisions"] = []
        value["format_version"] = FORMAT_VERSION
    return value


def _ids(records: dict[str, list[dict[str, Any]]], table: str, key: str = "id") -> set[str]:
    result: set[str] = set()
    for row in records[table]:
        value = row.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"every {table} record requires a non-empty {key}")
        if value in result:
            raise ValueError(f"duplicate {table} {key}: {value}")
        result.add(value)
    return result


def _require_reference(table: str, row: dict[str, Any], field: str, allowed: set[str], nullable: bool = False) -> None:
    value = row.get(field)
    if nullable and value is None:
        return
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{table}.{field} references a record outside the export")


def _validate_closed_graph(payload: dict[str, Any], records: dict[str, list[dict[str, Any]]]) -> str:
    project = payload.get("project")
    if not isinstance(project, dict) or not isinstance(project.get("id"), str) or not project["id"]:
        raise ValueError("project export metadata is invalid")
    source_project_id = project["id"]
    for table in PROJECT_TABLES:
        for row in records[table]:
            if not isinstance(row, dict) or row.get("project_id") != source_project_id:
                raise ValueError(f"{table} contains a record from another project")

    tasks = _ids(records, "tasks")
    runs = _ids(records, "runs")
    activities = _ids(records, "activities")
    retrievals = _ids(records, "context_retrievals")
    memories = _ids(records, "memories")
    resources = _ids(records, "resources")
    documents = _ids(records, "document_nodes")
    checkpoints = _ids(records, "checkpoints")
    requests = _ids(records, "coordination_requests")
    _ids(records, "task_events")
    _ids(records, "memory_edges")
    _ids(records, "lesson_proposals")
    _ids(records, "memory_revisions")
    _ids(records, "resource_revisions")
    _ids(records, "work_item_revisions")
    _ids(records, "project_revisions")
    _ids(records, "project_milestones")
    _ids(records, "plan_proposals")
    _ids(records, "document_node_revisions")

    # These are the relational edges enforced by the database schema. Requiring
    # every target to be present makes the artifact a closed project graph and
    # prevents an untrusted import from attaching rows to state already in the
    # destination database.
    for row in records["tasks"]:
        _require_reference("tasks", row, "parent_id", tasks, nullable=True)
        _require_reference("tasks", row, "duplicate_of_id", tasks, nullable=True)
        try:
            dependencies = json.loads(row.get("dependencies") or "[]")
            related_tasks = json.loads(row.get("related_tasks") or "[]")
            resource_ids = json.loads(row.get("resource_ids") or "[]")
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("task relation fields must be JSON lists") from exc
        if not isinstance(dependencies, list) or any(not isinstance(item, str) or item not in tasks for item in dependencies):
            raise ValueError("tasks.dependencies references a record outside the export")
        if not isinstance(related_tasks, list) or any(not isinstance(item, str) or item not in tasks for item in related_tasks):
            raise ValueError("tasks.related_tasks references a record outside the export")
        if not isinstance(resource_ids, list) or any(not isinstance(item, str) or item not in resources for item in resource_ids):
            raise ValueError("tasks.resource_ids references a record outside the export")
    for row in records["runs"]:
        _require_reference("runs", row, "task_id", tasks, nullable=True)
    for row in records["task_events"]:
        _require_reference("task_events", row, "task_id", tasks)
    for row in records["checkpoints"]:
        _require_reference("checkpoints", row, "run_id", runs)
        _require_reference("checkpoints", row, "task_id", tasks, nullable=True)
    for row in records["context_retrievals"]:
        _require_reference("context_retrievals", row, "run_id", runs, nullable=True)
        _require_reference("context_retrievals", row, "focus_task_id", tasks, nullable=True)
    for row in records["context_retrieval_items"]:
        _require_reference("context_retrieval_items", row, "retrieval_id", retrievals)
        source_sets = {"task": tasks, "memory": memories, "resource": resources, "document": documents, "checkpoint": checkpoints, "request": requests}
        source_type = row.get("source_type")
        if source_type not in source_sets or row.get("source_id") not in source_sets[source_type]:
            raise ValueError("context_retrieval_items.source_id references a record outside the export")
    for row in records["memory_edges"]:
        _require_reference("memory_edges", row, "from_memory_id", memories)
        _require_reference("memory_edges", row, "to_memory_id", memories)
    for row in records["lesson_proposals"]:
        _require_reference("lesson_proposals", row, "work_item_id", tasks)
        _require_reference("lesson_proposals", row, "source_activity_id", activities)
        _require_reference("lesson_proposals", row, "published_memory_id", memories, nullable=True)
    for row in records["memory_revisions"]:
        _require_reference("memory_revisions", row, "memory_id", memories)
        _require_reference("memory_revisions", row, "source_resource_id", resources, nullable=True)
    for row in records["resource_revisions"]:
        _require_reference("resource_revisions", row, "resource_id", resources)
    for row in records["document_nodes"]:
        _require_reference("document_nodes", row, "parent_id", documents, nullable=True)
        _require_reference("document_nodes", row, "work_item_id", tasks, nullable=True)
    for row in records["document_node_revisions"]:
        _require_reference("document_node_revisions", row, "node_id", documents)
    for row in records["work_item_revisions"]:
        _require_reference("work_item_revisions", row, "work_item_id", tasks)
    for row in records["coordination_requests"]:
        _require_reference("coordination_requests", row, "work_item_id", tasks, nullable=True)
    for row in records["plan_proposals"]:
        try:
            changes = json.loads(row.get("changes") or "[]")
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("plan_proposals.changes must be a JSON list") from exc
        if not isinstance(changes, list):
            raise ValueError("plan_proposals.changes must be a JSON list")
        for change in changes:
            if not isinstance(change, dict) or (change.get("operation") == "update" and change.get("task_id") not in tasks):
                raise ValueError("plan_proposals.changes references a record outside the export")
    activity_sets = {
        "project": {source_project_id}, "work_item": tasks, "run": runs,
        "checkpoint": checkpoints, "decision": memories, "resource": resources,
    }
    for row in records["activities"]:
        object_type = row.get("object_type")
        if object_type not in activity_sets or row.get("object_id") not in activity_sets[object_type]:
            raise ValueError("activities.object_id references a record outside the export")
    return source_project_id


def _columns(connection: Any, backend: str, table: str) -> set[str]:
    if backend == "postgres":
        rows = connection.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=?", (table,)).fetchall()
        return {row["column_name"] for row in rows}
    return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}


def import_project(database: Database | PostgresDatabase, target_reference: str, payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("format") != FORMAT or payload.get("format_version") not in (2, 3, FORMAT_VERSION):
        raise ValueError("unsupported project export format")
    records = payload.get("records")
    expected = set(LEGACY_V2_TABLES if payload.get("format_version") == 2 else LEGACY_V3_TABLES if payload.get("format_version") == 3 else TABLES)
    if not isinstance(records, dict) or set(records) != expected:
        raise ValueError("project export table set is incomplete or unsupported")
    if payload.get("format_version") == 2:
        records = {**records, "plan_proposals": []}
    if payload.get("format_version") in (2, 3):
        records = {**records, "document_nodes": [], "document_node_revisions": []}
    if any(not isinstance(records[table], list) for table in TABLES):
        raise ValueError("project export records must be lists")
    _validate_closed_graph(payload, records)
    with database.connect() as connection:
        target = _project(connection, target_reference)
        if not target:
            raise ValueError("target project not found")
        current_schema = int(connection.execute("SELECT max(version) AS version FROM schema_version").fetchone()["version"])
        if int(payload.get("schema_version") or 0) > current_schema:
            raise ValueError("project export requires a newer database schema")
        for table in PROJECT_TABLES - {"project_revisions", "project_milestones"}:
            if connection.execute(f"SELECT 1 FROM {table} WHERE project_id=? LIMIT 1", (target["id"],)).fetchone():
                raise ValueError("target project must be empty of project-state records")
        if connection.execute("SELECT 1 FROM project_milestones WHERE project_id=? LIMIT 1", (target["id"],)).fetchone():
            raise ValueError("target project must be empty of project-state records")
        connection.execute("DELETE FROM project_revisions WHERE project_id=?", (target["id"],))

        deferred_parents: list[tuple[str, str, str]] = []
        counts: dict[str, int] = {}
        for table in TABLES:
            allowed = _columns(connection, database.backend, table)
            for source in records[table]:
                if not isinstance(source, dict) or not source or any(not re.fullmatch(r"[a-z][a-z0-9_]*", str(key)) for key in source):
                    raise ValueError(f"invalid {table} record")
                row = dict(source)
                if set(row) - allowed:
                    raise ValueError(f"unsupported columns in {table}")
                if table in PROJECT_TABLES:
                    row["project_id"] = target["id"]
                if table == "activities" and row.get("object_type") == "project":
                    row["object_id"] = target["id"]
                if table == "tasks" and row.get("parent_id"):
                    deferred_parents.append(("tasks", row["id"], row["parent_id"]))
                    row["parent_id"] = None
                if table == "document_nodes" and row.get("parent_id"):
                    deferred_parents.append(("document_nodes", row["id"], row["parent_id"]))
                    row["parent_id"] = None
                columns = tuple(row)
                placeholders = ",".join("?" for _ in columns)
                connection.execute(f"INSERT INTO {table}({','.join(columns)}) VALUES({placeholders})", tuple(row[column] for column in columns))
            counts[table] = len(records[table])
        for table, item_id, parent_id in deferred_parents:
            connection.execute(f"UPDATE {table} SET parent_id=? WHERE id=? AND project_id=?", (parent_id, item_id, target["id"]))
        instructions = str((payload.get("project") or {}).get("instructions") or "")
        connection.execute("UPDATE projects SET instructions=?,version=version+1,updated_at=? WHERE id=?", (instructions, _now(), target["id"]))
    return {"status": "imported", "format_version": FORMAT_VERSION, "target_project_id": target["id"], "counts": counts}
