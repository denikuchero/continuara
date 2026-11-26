"""Checkpoint resource shorthand stays compatible across both transports."""
import pytest

from test_mcp import rpc


@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("resources", [
    [],
    ["llm_lab/query_private_experiment.py", "llm_lab/query_private_probe.py",
     "llm_lab/query_private_predict.py", "llm_lab/audit_private_transfer.py", "llm_lab/xbridge4b.sh"],
    [{"path": "src/app.py", "change": "updated", "lines": [1, 2]}],
    ["src/app.py", {"locator": "repo:docs/usage.md", "change": "reviewed"}],
])
def test_resource_shapes_round_trip(client, admin, transport, resources):
    _, headers = admin
    run = client.post("/api/v1/projects/default/runs", headers=headers,
                      json={"harness": "checkpoint-test"}).json()
    body = {"run_id": run["id"], "sequence": 1, "current_goal": "Resource compatibility",
            "next_action": "Read checkpoint", "touched_resources": resources}
    if transport == "rest":
        response = client.post("/api/v1/projects/default/checkpoints", headers=headers, json=body)
        assert response.status_code == 201
        checkpoint = response.json()
    else:
        checkpoint = rpc(client, headers, "tools/call", {
            "name": "checkpoint_create", "arguments": body,
        }).json()["result"]["structuredContent"]
    expected = [{"path": value} if isinstance(value, str) else value for value in resources]
    assert checkpoint["touched_resources"] == expected
    latest = rpc(client, headers, "tools/call", {
        "name": "checkpoint_latest", "arguments": {"run_id": run["id"]},
    }).json()["result"]["structuredContent"]
    assert latest["touched_resources"] == expected


@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("resources", [[123], [True], [None], [["src/app.py"]],
                                       "src/app.py", {"path": "src/app.py"}, ["a"] * 201])
def test_invalid_resource_shapes_do_not_publish(client, admin, transport, resources):
    _, headers = admin
    run = client.post("/api/v1/projects/default/runs", headers=headers,
                      json={"harness": "checkpoint-test"}).json()
    body = {"run_id": run["id"], "sequence": 1, "current_goal": "Invalid resource",
            "next_action": "Reject", "touched_resources": resources}
    if transport == "rest":
        assert client.post("/api/v1/projects/default/checkpoints", headers=headers,
                           json=body).status_code == 422
    else:
        error = rpc(client, headers, "tools/call", {
            "name": "checkpoint_create", "arguments": body,
        }).json()["error"]
        assert error["code"] == -32602
        assert all(e["field"].startswith("touched_resources") for e in error["data"]["errors"])
    # Rejected input consumes neither the sequence nor an append-only checkpoint.
    body["touched_resources"] = ["src/app.py"]
    assert client.post("/api/v1/projects/default/checkpoints", headers=headers, json=body).status_code == 201


def test_resource_input_schema_matches_openapi(client, admin):
    _, headers = admin
    tools = rpc(client, headers, "tools/list").json()["result"]["tools"]
    schema = next(t for t in tools if t["name"] == "checkpoint_create")["inputSchema"]["properties"]["touched_resources"]
    rest = client.get("/openapi.json").json()["components"]["schemas"]["CheckpointCreate"]["properties"]["touched_resources"]
    assert schema == rest
    assert {item["type"] for item in schema["items"]["anyOf"]} == {"string", "object"}
    assert schema["maxItems"] == 200
    assert schema["examples"]
