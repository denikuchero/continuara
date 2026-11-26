from test_mcp import rpc


def enroll(client, admin, project="default"):
    owner, headers = admin
    pairing = client.post("/api/v1/auth/device-pairings", headers=headers, json={
        "user_id": owner["user_id"], "project": project, "name": "Run fixture", "harness": "codex",
        "subject_ref": "agent:shared-label", "scopes": ["memory:read", "tasks:read", "tasks:write"],
    })
    assert pairing.status_code == 201
    response = client.post("/api/v1/auth/device-pairings/exchange", json={"code": pairing.json()["code"]})
    assert response.status_code == 200
    return response.json()


def auth(device):
    return {"Authorization": "Bearer " + device["access_token"]}


def tool(client, device, name, **arguments):
    return rpc(client, auth(device), "tools/call", {"name": name, "arguments": arguments}).json()


def test_run_survives_device_rotation_but_not_another_device(client, admin):
    device = enroll(client, admin)
    other = enroll(client, admin)
    task = tool(client, device, "task_create", title="Rotate during work")["result"]["structuredContent"]
    run = tool(client, device, "run_start", harness="codex", task=task["key"])["result"]["structuredContent"]
    assert run["principal_id"] == "device:" + device["device_id"]
    checkpoint = dict(run_id=run["id"], sequence=1, current_goal="Verified fixture", next_action="Continue")
    for name, args in (("checkpoint_create", checkpoint), ("run_heartbeat", {"run_id": run["id"]}), ("run_finish", {"run_id": run["id"]})):
        error = tool(client, other, name, **args)["error"]
        assert error["code"] == -32003 and "different writer" in error["message"]
    assert client.post("/api/v1/projects/default/checkpoints", headers=auth(other), json=checkpoint).status_code == 403
    rotated = client.post("/api/v1/auth/devices/refresh", json={"refresh_token": device["refresh_token"]}).json()
    assert rpc(client, auth(device), "tools/list").status_code == 401
    saved = tool(client, rotated, "checkpoint_create", **checkpoint)["result"]["structuredContent"]
    assert saved["trigger"] == "manual"  # MCP applies the same defaults as REST.
    error = tool(client, rotated, "checkpoint_create", **checkpoint)["error"]
    assert error["code"] == -32602 and "sequence already exists" in error["message"]
    heartbeat = tool(client, rotated, "run_heartbeat", run_id=run["id"])["result"]["structuredContent"]
    assert heartbeat["principal_id"] == run["principal_id"]
    finished = tool(client, rotated, "run_finish", run_id=run["id"])["result"]["structuredContent"]
    assert finished["status"] == "completed"


def test_legacy_token_run_is_not_silently_transferred_and_expiry_is_preserved(client, admin):
    device = enroll(client, admin)
    task = tool(client, device, "task_create", title="Legacy run")["result"]["structuredContent"]
    run = tool(client, device, "run_start", harness="codex", task=task["key"])["result"]["structuredContent"]
    old_principal = client.app.state.store.authenticate(device["access_token"])["id"]
    with client.app.state.store.db.connect() as c:
        c.execute("UPDATE runs SET principal_id=? WHERE id=?", (old_principal, run["id"]))
    args = dict(run_id=run["id"], sequence=1, current_goal="Legacy", next_action="Continue")
    assert "result" in tool(client, device, "checkpoint_create", **args)
    rotated = client.post("/api/v1/auth/devices/refresh", json={"refresh_token": device["refresh_token"]}).json()
    assert tool(client, rotated, "checkpoint_create", **dict(args, sequence=2))["error"]["code"] == -32003
    with client.app.state.store.db.connect() as c:
        assert c.execute("SELECT principal_id FROM runs WHERE id=?", (run["id"],)).fetchone()["principal_id"] == old_principal
        c.execute("UPDATE runs SET lease_expires_at='2000-01-01T00:00:00Z' WHERE id=?", (run["id"],))
    new = tool(client, rotated, "run_start", harness="codex", task=task["key"])["result"]["structuredContent"]
    assert new["principal_id"] == "device:" + device["device_id"]
    with client.app.state.store.db.connect() as c:
        c.execute("UPDATE runs SET lease_expires_at='2000-01-01T00:00:00Z' WHERE id=?", (new["id"],))
    error = tool(client, rotated, "checkpoint_create", **dict(args, run_id=new["id"]))["error"]
    assert error["code"] == -32602 and "lease has expired" in error["message"]


def test_checkpoint_device_project_and_revocation_boundaries(client, admin):
    device = enroll(client, admin)
    run = tool(client, device, "run_start", harness="codex")["result"]["structuredContent"]
    _, headers = admin
    client.post("/api/v1/projects", headers=headers, json={"slug": "other", "name": "Other"})
    other = enroll(client, admin, "other")
    args = dict(run_id=run["id"], sequence=1, current_goal="Scoped fixture", next_action="Continue")
    assert "run not found" in tool(client, other, "checkpoint_create", **args)["error"]["message"]
    client.delete("/api/v1/projects/default/devices/" + device["device_id"], headers=headers)
    assert rpc(client, auth(device), "tools/call", {"name": "checkpoint_create", "arguments": args}).status_code == 401
