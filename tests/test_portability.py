from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from codex_memory_hub.db import Database
from codex_memory_hub.portability import TABLES, export_project, import_project, read_export, write_export
from codex_memory_hub.store import Store


def _store(path: Path) -> tuple[Database, Store, dict]:
    database = Database(path)
    database.initialize()
    store = Store(database, "portability-test-pepper")
    identity = store.bootstrap("Owner", "Project", "project")
    return database, store, identity


def _project_state(path: Path) -> tuple[Database, dict, dict[str, int]]:
    database, store, identity = _store(path)
    project_id, actor = identity["project_id"], identity["user_id"]
    with database.connect() as connection:
        connection.execute("UPDATE projects SET instructions=? WHERE id=?", ("Use bounded project context.", project_id))
        connection.execute(
            "INSERT INTO audit_events(id,organization_id,project_id,actor_id,action,target_type,target_id,summary) VALUES(?,?,?,?,?,?,?,?)",
            ("excluded-audit", identity["organization_id"], project_id, actor, "test", "test", "test", '{"secret":"EXCLUDED_SECRET"}'),
        )

    epic = store.create_task(project_id, actor, {
        "title": "Portable epic", "description": "Preserve hierarchy", "status": "ready", "priority": 1,
        "type": "epic", "acceptance_criteria": ["round trip"], "next_step": "Import it",
    })
    task = store.create_task(project_id, actor, {
        "title": "Portable task", "description": "Preserve history", "status": "ready", "priority": 2,
        "type": "task", "parent": epic["id"], "acceptance_criteria": ["history retained"],
        "next_step": "Create checkpoint",
    })
    resource = store.create_resource(project_id, actor, {
        "kind": "document", "title": "Architecture", "locator": "docs/architecture.md",
        "l0_abstract": "Architecture summary", "l1_overview": "Complete overview", "fingerprint": "sha256:first",
    })
    store.update_resource(project_id, resource["id"], actor, {"fingerprint": "sha256:second"})
    first = store.create_memory(project_id, actor, {
        "kind": "decision", "title": "Canonical database", "body": "PostgreSQL is canonical.",
        "status": "confirmed", "confidence": 1.0, "source_ref": "docs/architecture.md", "tags": ["database"],
    })
    second = store.create_memory(project_id, actor, {
        "kind": "lesson", "title": "Bound context", "body": "Return bounded packets.",
        "status": "active", "confidence": 0.9, "tags": ["context"],
    })
    store.update_memory(project_id, first["id"], actor, {"body": "PostgreSQL remains canonical."})
    store.create_edge(project_id, actor, {"from_memory_id": first["id"], "to_memory_id": second["id"], "relation": "related_to"})
    run = store.start_run(project_id, "agent:portable", actor, "codex", task["id"], {"purpose": "portability"})
    store.create_checkpoint(project_id, "agent:portable", actor, {
        "run_id": run["id"], "task": task["id"], "sequence": 1, "trigger": "handoff",
        "current_goal": "Move project state", "next_action": "Verify import", "current_work": "Export prepared",
    })
    store.create_coordination_request(project_id, "agent:portable", actor, {
        "task": task["id"], "request_type": "review", "to_principal": actor,
        "subject": "Review portable state", "context": "Check the imported task", "expected_response": "approval",
        "on_behalf_of": actor,
    })
    store.context_packet(project_id, "agent:portable", "portable state", task["id"], run["id"], 5, 5, 5)
    payload = export_project(database, project_id)
    return database, payload, {table: len(payload["records"][table]) for table in TABLES}


def test_project_export_import_is_credential_free_and_preserves_closed_graph(tmp_path: Path):
    _, payload, source_counts = _project_state(tmp_path / "source.db")
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "EXCLUDED_SECRET" not in serialized
    assert set(payload["records"]) == set(TABLES)
    assert source_counts["tasks"] == 2
    assert source_counts["task_events"] >= 2
    assert source_counts["memory_revisions"] >= 3
    assert source_counts["resource_revisions"] == 2
    assert source_counts["coordination_requests"] == 1

    artifact = tmp_path / "exports" / "project.json"
    write_export(artifact, payload)
    assert os.stat(artifact).st_mode & 0o777 == 0o600
    assert read_export(artifact) == payload
    with pytest.raises(FileExistsError):
        write_export(artifact, payload)

    target_database, _, target_identity = _store(tmp_path / "target.db")
    result = import_project(target_database, target_identity["project_id"], read_export(artifact))
    assert result["counts"] == source_counts
    # Application startup is allowed to re-run additive DDL, but must not replay
    # old data backfills into an already current imported database.
    target_database.initialize()
    imported = export_project(target_database, target_identity["project_id"])
    assert {table: len(imported["records"][table]) for table in TABLES} == source_counts
    assert imported["project"]["instructions"] == "Use bounded project context."
    tasks = {row["title"]: row for row in imported["records"]["tasks"]}
    assert tasks["Portable task"]["parent_id"] == tasks["Portable epic"]["id"]
    assert imported["records"]["checkpoints"][0]["run_id"] == imported["records"]["runs"][0]["id"]
    with pytest.raises(ValueError, match="empty"):
        import_project(target_database, target_identity["project_id"], payload)


@pytest.mark.parametrize(
    ("table", "field", "value"),
    (
        ("tasks", "parent_id", "foreign-task"),
        ("task_events", "task_id", "foreign-task"),
        ("checkpoints", "run_id", "foreign-run"),
        ("memory_edges", "to_memory_id", "foreign-memory"),
        ("memory_revisions", "source_resource_id", "foreign-resource"),
        ("coordination_requests", "work_item_id", "foreign-task"),
    ),
)
def test_project_import_rejects_open_graph_references(tmp_path: Path, table: str, field: str, value: str):
    _, payload, _ = _project_state(tmp_path / f"source-{table}.db")
    malformed = copy.deepcopy(payload)
    malformed["records"][table][0][field] = value
    target_database, _, target_identity = _store(tmp_path / f"target-{table}.db")
    with pytest.raises(ValueError, match="outside the export"):
        import_project(target_database, target_identity["project_id"], malformed)
    rolled_back = export_project(target_database, target_identity["project_id"])["records"]
    assert all(not rolled_back[name] for name in TABLES if name != "project_revisions")
    assert len(rolled_back["project_revisions"]) == 1


def test_project_import_rejects_cross_project_rows_and_ambiguous_slug(tmp_path: Path):
    _, payload, _ = _project_state(tmp_path / "source.db")
    malformed = copy.deepcopy(payload)
    malformed["records"]["tasks"][0]["project_id"] = "foreign-project"
    target_database, _, target_identity = _store(tmp_path / "target.db")
    with pytest.raises(ValueError, match="another project"):
        import_project(target_database, target_identity["project_id"], malformed)

    with target_database.connect() as connection:
        owner = connection.execute("SELECT id FROM users LIMIT 1").fetchone()["id"]
        organization = connection.execute("SELECT id FROM organizations LIMIT 1").fetchone()["id"]
        connection.execute("INSERT INTO users(id,name) VALUES('second-owner','Second')")
        connection.execute("INSERT INTO organizations(id,slug,name,owner_id) VALUES('second-org','second','Second','second-owner')")
        connection.execute("INSERT INTO projects(id,owner_id,organization_id,slug,name) VALUES('second-project','second-owner','second-org','project','Second')")
    with pytest.raises(ValueError, match="ambiguous"):
        export_project(target_database, "project")
