from __future__ import annotations

from fastapi.testclient import TestClient
import json
import logging
import pytest


def rpc(client: TestClient, headers: dict[str, str], method: str, params: dict | None = None, request_id: int = 1):
    return client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})


def test_mcp_initialize_lists_tools_and_runs_workflow(client: TestClient, admin):
    _, headers = admin
    initialized = rpc(client, headers, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
    assert initialized.status_code == 200
    assert initialized.json()["result"]["serverInfo"]["name"] == "continuara"
    assert initialized.json()["result"]["serverInfo"]["version"] == "2.9.0rc54"
    instructions = initialized.json()["result"]["instructions"]
    for required in ("context_packet_get", "memory_recall", "Checkpoints", "work_item_closeout", "project-bound"):
        assert required in instructions
    assert "project_instructions and context_packet_get" not in instructions
    assert "Never copy research reports" in instructions
    assert "resource_save" in instructions

    tools = rpc(client, headers, "tools/list", request_id=2).json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert {"document_tree", "document_get", "document_search", "document_create", "document_update", "document_revision_list", "document_links", "document_template_list", "document_export"} <= names
    assert "attention_inbox_get" in names
    assert {"document_import_preview", "document_import"}.isdisjoint(names)
    disabled_import = rpc(client, headers, "tools/call", {"name": "document_import", "arguments": {
        "project": "default", "root": "docs", "files": [{"path": "research.md", "content": "full report"}],
    }}, 25).json()
    assert "Markdown import is disabled" in disabled_import["error"]["message"]
    assert {'memory_get','memory_maintenance_get','memory_maintenance_apply'} <= names
    assert len(names) == 76
    inbox = rpc(client, headers, "tools/call", {"name": "attention_inbox_get", "arguments": {"project": "default", "limit": 10}}, 24).json()["result"]["structuredContent"]
    assert set(inbox["sections"]) == {"incoming_requests", "responses_received", "quick_notes", "assigned_tasks", "overdue_tasks", "knowledge_review", "freshness_due"}
    assert "memory_supersede" in names
    assert "feedback_cycle_list" in names
    document_create = next(tool for tool in tools if tool["name"] == "document_create")
    assert document_create["inputSchema"]["properties"]["content"]["maxLength"] == 12_000
    assert "verified work" in document_create["description"]
    feedback = rpc(client, headers, "tools/call", {"name": "product_feedback_submit", "arguments": {"category": "improvement", "component": "mcp", "summary": "Explain empty recall", "details": "Return a bounded reason when no matching evidence exists.", "idempotency_key": "mcp-feedback-001"}}, 22)
    assert feedback.json()["result"]["structuredContent"]["feedback_number"] == 1
    mine = rpc(client, headers, "tools/call", {"name": "product_feedback_list_mine", "arguments": {}}, 23)
    assert mine.json()["result"]["structuredContent"][0]["summary"] == "Explain empty recall"
    cycle = rpc(client, headers, "tools/call", {"name": "feedback_cycle_list", "arguments": {"project": "default"}}, 24)
    assert cycle.json()["result"]["structuredContent"]["counts"]["platform_feedback"] == 1
    configured = rpc(client, headers, "tools/call", {"name": "project_config_update", "arguments": {"instructions": "Use repository evidence.", "change_reason": "Agent initialized project policy"}}, 21)
    assert configured.status_code == 200
    assert configured.json()["result"]["structuredContent"]["instructions"] == "Use repository evidence."

    saved = rpc(client, headers, "tools/call", {"name": "memory_save", "arguments": {"title": "Test decision", "body": "Keep MCP stateless", "kind": "decision"}}, 3)
    assert saved.status_code == 200
    assert saved.json()["result"]["structuredContent"]["kind"] == "decision"
    resource = rpc(client, headers, "tools/call", {"name": "resource_save", "arguments": {"title": "Architecture", "locator": "repo:docs/architecture.md", "l0_abstract": "Architecture and stateless MCP contract", "l1_overview": "PostgreSQL keeps durable project state."}}, 31)
    assert resource.json()["result"]["structuredContent"]["locator"] == "repo:docs/architecture.md"

    task = rpc(client, headers, "tools/call", {"name": "task_create", "arguments": {"title": "Verify MCP", "description": "Exercise the managed workflow", "acceptance_criteria": ["Packet can be retrieved"], "next_step": "Start the run", "status": "ready"}}, 4)
    assert task.json()["result"]["structuredContent"]["key"] == "TASK-1"

    recalled = rpc(client, headers, "tools/call", {"name": "memory_recall", "arguments": {"query": "stateless MCP"}}, 5)
    result = recalled.json()["result"]["structuredContent"]
    assert result["memories"][0]["title"] == "Test decision"
    assert result["tasks"][0]["title"] == "Verify MCP"

    run = rpc(client, headers, "tools/call", {"name": "run_start", "arguments": {"harness": "codex", "task": "TASK-1"}}, 6).json()["result"]["structuredContent"]
    checkpoint = rpc(client, headers, "tools/call", {"name": "checkpoint_create", "arguments": {"run_id": run["id"], "task": "TASK-1", "sequence": 1, "trigger": "context_threshold", "current_goal": "Verify context packets", "next_action": "Retrieve the packet", "constraints": ["bounded"]}}, 7)
    assert checkpoint.json()["result"]["structuredContent"]["constraints"] == ["bounded"]
    packet = rpc(client, headers, "tools/call", {"name": "context_packet_get", "arguments": {"query": "stateless MCP", "focus_task": "TASK-1", "run_id": run["id"]}}, 8).json()["result"]["structuredContent"]
    assert packet["active_work"]["focus"]["key"] == "TASK-1"
    assert packet["latest_checkpoint"]["current_goal"] == "Verify context packets"
    assert packet["lineage"]["captured_context_is_independent_evidence"] is False
    assert packet["retrieval_reasons"]
    assert packet["relevant_resources"][0]["title"] == "Architecture"
    assert packet["budget"]["actual_chars"] <= packet["budget"]["max_chars"]
    automatic = rpc(client, headers, "tools/call", {"name": "context_packet_get", "arguments": {"query": "what should I work on next", "max_chars": 4000}}, 82).json()["result"]["structuredContent"]
    assert automatic["active_work"]["focus"]["key"] == "TASK-1"
    assert "score" in automatic["active_work"]["focus_reason"]
    assert automatic["budget"]["actual_chars"] <= 4000
    assert any(reason["source_type"] == "task" for reason in automatic["retrieval_reasons"])
    assert automatic["documentation"]["bootstrap_required"] is False
    assert automatic["documentation"]["can_write"] is True
    bootstrap_document = rpc(client, headers, "tools/call", {"name": "document_create", "arguments": {
        "kind": "page", "title": "Project overview", "content": "# Verified project overview",
        "summary": "Initial verified project context", "work_item": "TASK-1", "bootstrap": True,
    }}, 83).json()["result"]["structuredContent"]
    assert bootstrap_document["title"] == "Project overview"
    already_initialized = rpc(client, headers, "tools/call", {"name": "document_create", "arguments": {
        "kind": "page", "title": "Duplicate overview", "content": "duplicate", "bootstrap": True,
    }}, 84).json()
    assert "already initialized" in already_initialized["error"]["message"]
    ready_packet = rpc(client, headers, "tools/call", {"name": "context_packet_get", "arguments": {"max_chars": 4000}}, 85).json()["result"]["structuredContent"]
    assert ready_packet["documentation"]["status"] == "ready"
    assert ready_packet["documentation"]["bootstrap_required"] is False
    workflow = rpc(client, headers, "tools/call", {"name": "task_workflow_get", "arguments": {"task": "TASK-1"}}, 81).json()["result"]["structuredContent"]
    assert workflow["stage"] == "executing"
    assert workflow["quality"]["ready"] is True
    assert workflow["work_item"]["status"] == "in_progress"
    assert workflow["work_item"]["progress_summary"] == "Verify context packets"
    assert workflow["work_item"]["next_step"] == "Retrieve the packet"
    activity = rpc(client, headers, "tools/call", {"name": "activity_append", "arguments": {"object_type": "work_item", "object_ref": "TASK-1", "event_type": "progress", "body": "MCP activity works"}}, 9).json()["result"]["structuredContent"]
    listed = rpc(client, headers, "tools/call", {"name": "activity_list", "arguments": {"object_type": "work_item", "object_ref": "TASK-1"}}, 10).json()["result"]["structuredContent"]
    assert listed[0]["id"] == activity["id"]


def test_mcp_rejects_unsupported_protocol_version(client: TestClient, admin):
    _, headers = admin
    response = rpc(client, headers, "initialize", {"protocolVersion": "2099-01-01", "capabilities": {}, "clientInfo": {"name": "future", "version": "1"}})
    assert response.status_code == 200
    error = response.json()["error"]
    assert error["code"] == -32602
    assert error["data"]["supported"] == ["2025-06-18"]


def test_mcp_requires_bearer_token(client: TestClient):
    response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 401


@pytest.mark.parametrize("arguments, expected", [
    ({"work_item": "TASK-162", "goal": "private-goal"}, "missing required argument(s): harness"),
    ({"harness": "codex", "work_item": "TASK-162", "goal": "private-goal"}, "Invalid tool arguments"),
    ({"harness": "", "lease_seconds": 299}, "Invalid tool arguments"),
    ({"harness": None}, "Invalid tool arguments"),
    ({"harness": "codex", "metadata": "private-goal"}, "Invalid tool arguments"),
    ([], "arguments must be an object"),
])
def test_mcp_run_start_invalid_arguments_do_not_create_runs(client, admin, caplog, arguments, expected):
    _, headers = admin
    def run_count():
        with client.app.state.store.db.connect() as connection:
            return connection.execute("SELECT count(*) AS n FROM runs").fetchone()["n"]
    before = run_count()
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        response = rpc(client, headers, "tools/call", {"name": "run_start", "arguments": arguments}).json()
    assert response["error"]["code"] == -32602
    assert expected in response["error"]["message"]
    assert "private-goal" not in json.dumps(response)
    events = [json.loads(record.message) for record in caplog.records if '"event":"mcp.error"' in record.message]
    assert events[-1]["tool"] == "run_start"
    assert "private-goal" not in caplog.text and "TASK-162" not in caplog.text
    assert run_count() == before


def test_run_start_rest_mcp_validation_and_task_attribution(client, admin):
    _, headers = admin
    rpc(client, headers, "tools/call", {"name": "task_create", "arguments": {"title": "Run validation"}})
    for args in ({"harness": "codex", "work_item": "TASK-1"}, {"harness": "codex", "lease_seconds": 86401}):
        assert client.post("/api/v1/projects/default/runs", headers=headers, json=args).status_code == 422
        assert rpc(client, headers, "tools/call", {"name": "run_start", "arguments": args}).json()["error"]["code"] == -32602
    run = rpc(client, headers, "tools/call", {"name": "run_start", "arguments": {
        "harness": "codex", "task": "TASK-1", "metadata": {"goal": "Verified run"},
    }}).json()["result"]["structuredContent"]
    assert run["task_id"] and run["metadata"]["goal"] == "Verified run"


def test_mcp_required_fields_and_internal_errors_are_safe(client, admin, monkeypatch, caplog):
    _, headers = admin
    error = rpc(client, headers, "tools/call", {"name": "checkpoint_create", "arguments": {}}).json()["error"]
    assert "run_id" in error["message"] and "current_goal" in error["message"]
    def fail(*args, **kwargs):
        raise RuntimeError("private database detail")
    monkeypatch.setattr("codex_memory_hub.api._mcp_call", fail)
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        error = rpc(client, headers, "tools/call", {"name": "run_start", "arguments": {"harness": "codex"}}).json()["error"]
    assert error["code"] == -32000
    assert "private database detail" not in json.dumps(error) + caplog.text
    event = next(json.loads(record.message) for record in caplog.records
                 if '"category":"internal"' in record.message)
    assert event["error_id"] == error["data"]["error_id"]
    assert event["exception_type"] == "RuntimeError"


def test_mcp_supersede_retires_old_decision_from_recall(client: TestClient, admin):
    _, headers = admin
    old = rpc(client, headers, "tools/call", {"name": "memory_save", "arguments": {
        "title": "Store topology", "body": "Deploy one container per store",
        "kind": "decision", "status": "confirmed", "confidence": 1,
        "subject_key": "architecture.store_topology",
    }}, 101).json()["result"]["structuredContent"]
    duplicate = rpc(client, headers, "tools/call", {"name": "memory_save", "arguments": {
        "title": "Conflicting topology", "body": "Use shared services",
        "kind": "decision", "status": "confirmed", "confidence": 1,
        "subject_key": "architecture.store_topology",
    }}, 104)
    assert "memory_supersede" in duplicate.json()["error"]["message"]
    replacement = rpc(client, headers, "tools/call", {"name": "memory_supersede", "arguments": {
        "memory_id": old["id"], "expected_version": old["version"],
        "title": "Shared store topology", "body": "Use one shared structure for all stores",
        "kind": "decision", "status": "confirmed", "confidence": 1,
        "reason": "Architecture was consolidated",
        "idempotency_key": "supersede-topology-001",
    }}, 102)
    assert replacement.status_code == 200
    current = replacement.json()["result"]["structuredContent"]
    assert current["body"] == "Use one shared structure for all stores"
    assert current["subject_key"] == "architecture.store_topology"
    recalled = rpc(client, headers, "tools/call", {"name": "memory_recall", "arguments": {
        "query": "store topology container shared",
    }}, 103).json()["result"]["structuredContent"]["memories"]
    assert [item["id"] for item in recalled] == [current["id"]]


def test_mcp_task_create_is_idempotent(client: TestClient, admin):
    _, headers = admin
    arguments = {"title": "One MCP task", "idempotency_key": "mcp-task-retry-01"}
    results = [rpc(client, headers, "tools/call", {"name": "task_create", "arguments": arguments}, index).json()["result"]["structuredContent"] for index in range(1, 21)]
    assert len({item["id"] for item in results}) == 1
    listed = rpc(client, headers, "tools/call", {"name": "task_list", "arguments": {}}, 30).json()["result"]["structuredContent"]
    assert [item["title"] for item in listed].count("One MCP task") == 1
    conflict = rpc(client, headers, "tools/call", {"name": "task_create", "arguments": {"title": "Changed", "idempotency_key": "mcp-task-retry-01"}}, 31)
    assert "different payload" in conflict.json()["error"]["message"]

    task = results[0]
    activity_args = {
        "object_type": "work_item", "object_ref": task["key"], "event_type": "progress",
        "body": "One MCP progress event", "idempotency_key": "mcp-activity-retry-01",
    }
    activities = [
        rpc(client, headers, "tools/call", {"name": "activity_append", "arguments": activity_args}, 40 + index).json()["result"]["structuredContent"]
        for index in range(20)
    ]
    assert len({item["id"] for item in activities}) == 1

    closeout_args = {
        "task": task["key"], "intent": "Verify MCP safe retry", "result": "MCP closeout committed once",
        "proposed_lessons": ["MCP mutations use stable idempotency keys"],
        "expected_version": task["version"], "idempotency_key": "mcp-closeout-retry-01",
    }
    closeouts = [
        rpc(client, headers, "tools/call", {"name": "work_item_closeout", "arguments": closeout_args}, 70 + index).json()["result"]["structuredContent"]
        for index in range(20)
    ]
    assert all(item == closeouts[0] for item in closeouts)
    stream = rpc(
        client, headers, "tools/call",
        {"name": "activity_list", "arguments": {"object_type": "work_item", "object_ref": task["key"]}}, 100,
    ).json()["result"]["structuredContent"]
    assert sum(item["payload"].get("body") == "One MCP progress event" for item in stream) == 1
    assert sum(item["event_type"] == "work_item.closeout" for item in stream) == 1


def test_mcp_typed_request_lifecycle(client: TestClient, admin):
    bootstrap, headers = admin
    issued = client.post(
        "/api/v1/auth/tokens", headers=headers,
        json={"user_id": bootstrap["user_id"], "project": "default", "name": "request-agent", "subject_ref": "agent:mcp-request", "scopes": ["tasks:read", "tasks:write"]},
    ).json()
    bound = {"Authorization": f"Bearer {issued['token']}"}
    task = rpc(client, bound, "tools/call", {"name":"task_create", "arguments":{"title":"MCP request task","status":"in_progress"}}, 201).json()["result"]["structuredContent"]
    request = rpc(client, bound, "tools/call", {"name":"request_create", "arguments":{
        "request_type":"approval", "to_principal":"agent:mcp-request", "task":task["key"],
        "subject":"Approve the result", "idempotency_key":"mcp-request-create-01",
    }}, 202).json()["result"]["structuredContent"]
    inbox = rpc(client, bound, "tools/call", {"name":"request_list", "arguments":{"status":"pending"}}, 203).json()["result"]["structuredContent"]
    assert [item["id"] for item in inbox] == [request["id"]]
    answered = rpc(client, bound, "tools/call", {"name":"request_transition", "arguments":{
        "request_id":request["id"], "action":"answer", "response":"Approved",
        "expected_version":request["version"], "idempotency_key":"mcp-request-answer-01",
    }}, 204).json()["result"]["structuredContent"]
    assert answered["status"] == "answered"
    thread = rpc(client, bound, "tools/call", {"name":"request_thread", "arguments":{"request_id":request["id"]}}, 205).json()["result"]["structuredContent"]
    assert [event["event_type"] for event in thread["events"]] == ["request.resumed", "request.answered", "request.waiting", "request.created"]


def test_mcp_agent_directory_and_cross_agent_delegation(client: TestClient, admin):
    bootstrap, headers = admin
    agents = {}
    for suffix in ("planner", "builder"):
        issued = client.post(
            "/api/v1/auth/tokens", headers=headers,
            json={
                "user_id": bootstrap["user_id"], "project": "default",
                "name": f"{suffix}-agent", "subject_ref": f"agent:{suffix}",
                "scopes": ["tasks:read", "tasks:write", "memory:read"],
            },
        ).json()
        agents[suffix] = {"Authorization": f"Bearer {issued['token']}"}

    directory = rpc(client, agents["planner"], "tools/call", {"name": "agent_directory", "arguments": {}}, 301).json()["result"]["structuredContent"]
    assert {item["subject_ref"] for item in directory} == {"agent:planner", "agent:builder"}
    assert all("token" not in item and "user_id" not in item for item in directory)

    task = rpc(client, agents["planner"], "tools/call", {"name": "task_create", "arguments": {
        "title": "Implement delegated slice", "status": "ready", "assignee_ref": "agent:builder",
        "next_step": "Builder accepts the work",
    }}, 302).json()["result"]["structuredContent"]
    request = rpc(client, agents["planner"], "tools/call", {"name": "request_create", "arguments": {
        "request_type": "action", "to_principal": "agent:builder", "task": task["key"],
        "subject": "Take the delegated slice", "expected_response": "Acknowledge ownership",
        "idempotency_key": "cross-agent-request-01",
    }}, 303).json()["result"]["structuredContent"]

    builder_inbox = rpc(client, agents["builder"], "tools/call", {"name": "attention_inbox_get", "arguments": {}}, 304).json()["result"]["structuredContent"]
    assert [item["id"] for item in builder_inbox["sections"]["incoming_requests"]] == [request["id"]]
    assert [item["key"] for item in builder_inbox["sections"]["assigned_tasks"]] == [task["key"]]
    planner_inbox = rpc(client, agents["planner"], "tools/call", {"name": "attention_inbox_get", "arguments": {}}, 305).json()["result"]["structuredContent"]
    assert planner_inbox["sections"]["incoming_requests"] == []

    answered = rpc(client, agents["builder"], "tools/call", {"name": "request_transition", "arguments": {
        "request_id": request["id"], "action": "answer", "response": "Accepted",
        "expected_version": request["version"], "idempotency_key": "cross-agent-answer-01",
    }}, 306).json()["result"]["structuredContent"]
    assert answered["status"] == "answered"
    planner_after = rpc(client, agents["planner"], "tools/call", {"name": "attention_inbox_get", "arguments": {}}, 307).json()["result"]["structuredContent"]
    assert [item["id"] for item in planner_after["sections"]["responses_received"]] == [request["id"]]


def test_mcp_bound_token_rejects_project_override(client: TestClient, admin):
    _, headers = admin
    client.post("/api/v1/projects", headers=headers, json={"slug": "other", "name": "Other"})
    issued = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"name": "node", "scopes": ["memory:read"], "project": "default"},
    ).json()
    bound = {"Authorization": f"Bearer {issued['token']}"}
    response = rpc(client, bound, "tools/call", {"name": "memory_recall", "arguments": {"query": "x", "project": "other"}})
    assert response.json()["error"]["message"] == "project not found"
    resource = rpc(client, bound, "tools/call", {"name": "resource_list", "arguments": {"project": "other"}}, 2)
    assert resource.json()["error"]["message"] == "project not found"


def test_mcp_tool_discovery_is_filtered_by_project_token_scopes(client: TestClient, admin):
    bootstrap, headers = admin
    issued = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"user_id": bootstrap["user_id"], "project": "default", "name": "memory-reader", "scopes": ["memory:read"]},
    ).json()
    bound = {"Authorization": f"Bearer {issued['token']}"}
    names = {tool["name"] for tool in rpc(client, bound, "tools/list").json()["result"]["tools"]}
    assert names == {"memory_get", "memory_maintenance_get", "documentation_maintenance_get", "memory_recall", "memory_subject_suggest", "resource_list", "resource_access_check", "resource_freshness_due", "document_tree", "document_get", "document_search", "document_revision_list", "document_links", "document_template_list", "document_export", "lesson_proposal_list", "project_instructions", "context_packet_get", "knowledge_shared_get", "knowledge_changes_get", "publication_rules_get"}
    assert "task_create" not in names
    assert "memory_save" not in names
    packet = rpc(client, bound, "tools/call", {"name": "context_packet_get", "arguments": {"max_chars": 4000}}, 17).json()["result"]["structuredContent"]
    assert packet["documentation"]["bootstrap_required"] is False
    assert packet["documentation"]["can_write"] is False

    # Discovery filtering reduces model-visible schemas; authorization still fails
    # closed independently when a hidden tool name is called directly.
    denied = rpc(client, bound, "tools/call", {"name": "task_list", "arguments": {}}, 2)
    assert denied.json()["error"]["message"] == "missing scope: tasks:read"
