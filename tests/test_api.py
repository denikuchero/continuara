from __future__ import annotations

from pathlib import Path
import json
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import pytest
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from codex_memory_hub.api import create_app
from codex_memory_hub.observability import backup_signal
from codex_memory_hub.db import DatabaseIntegrityError, create_database
from codex_memory_hub.config import Settings


def test_product_feedback_is_platform_scoped_private_and_triaged_by_operator(client: TestClient, admin):
    owner, admin_headers = admin
    issued = client.post("/api/v1/auth/tokens", headers=admin_headers, json={
        "name": "feedback-agent", "project": "default", "subject_ref": "agent:feedback",
        "scopes": ["feedback:write", "tasks:read"],
    })
    assert issued.status_code == 201
    agent_headers = {"Authorization": f"Bearer {issued.json()['token']}"}
    payload = {
        "category": "bug", "component": "mcp", "severity": "high",
        "summary": "Recall omitted a verified decision", "details": "A bounded recall returned no matching decision.",
        "reproduction_steps": ["Save a decision", "Recall its exact title"],
        "expected_behavior": "The decision is returned.", "client_version": "2.9.0rc9",
        "source_ref": "repo:tests/test_mcp.py",
    }
    created = client.post("/api/v1/product-feedback", headers={**agent_headers, "Idempotency-Key": "feedback-case-001"}, json=payload)
    assert created.status_code == 201
    report = created.json()
    assert report["feedback_number"] == 1 and report["status"] == "new"
    replay = client.post("/api/v1/product-feedback", headers={**agent_headers, "Idempotency-Key": "feedback-case-001"}, json=payload)
    assert replay.status_code == 201 and replay.json()["id"] == report["id"]
    changed = {**payload, "details": "Different details"}
    assert client.post("/api/v1/product-feedback", headers={**agent_headers, "Idempotency-Key": "feedback-case-001"}, json=changed).status_code == 409
    assert [item["id"] for item in client.get("/api/v1/product-feedback/mine", headers=agent_headers).json()] == [report["id"]]
    assert client.get("/api/v1/admin/product-feedback", headers=agent_headers).status_code == 403
    inbox = client.get("/api/v1/admin/product-feedback?status=new", headers=admin_headers)
    assert inbox.status_code == 200 and inbox.json()[0]["id"] == report["id"]
    triaged = client.patch(f"/api/v1/admin/product-feedback/{report['id']}", headers=admin_headers, json={"status": "planned", "operator_note": "Covered by the next maintenance release.", "expected_version": 1})
    assert triaged.status_code == 200 and triaged.json()["version"] == 2
    assert client.patch(f"/api/v1/admin/product-feedback/{report['id']}", headers=admin_headers, json={"status": "resolved", "expected_version": 1}).status_code == 409
    own = client.get("/api/v1/product-feedback/mine", headers=agent_headers).json()[0]
    assert own["status"] == "planned" and "project_id" not in own

    without_scope = client.post("/api/v1/auth/tokens", headers=admin_headers, json={"name": "reader", "project": "default", "scopes": ["tasks:read"]}).json()
    denied = {"Authorization": f"Bearer {without_scope['token']}"}
    assert client.post("/api/v1/product-feedback", headers=denied, json=payload).status_code == 403
    assert client.post("/api/v1/product-feedback", headers=agent_headers, json={**payload, "source_ref": "file:///tmp/log"}).status_code == 422
    defect = client.post("/api/v1/projects/default/tasks", headers=admin_headers, json={"title": "Visible project defect", "work_kind": "defect", "defect": {"severity": "high", "observed_behavior": "Broken", "expected_behavior": "Works", "reproduction_steps": ["Open"]}})
    assert defect.status_code == 201
    cycle = client.get("/api/v1/projects/default/feedback-cycle", headers=agent_headers)
    assert cycle.status_code == 200
    assert cycle.json()["counts"] == {"project_defects": 1, "platform_feedback": 1}
    assert {item["scope"] for item in cycle.json()["items"]} == {"project", "platform"}


def test_project_documentation_is_project_scoped_versioned_markdown_tree(client: TestClient, admin):
    _, headers = admin
    empty_packet = client.post("/api/v1/projects/default/context-packet", headers=headers, json={"max_chars": 4000}).json()
    assert empty_packet["documentation"] == {
        "status": "empty", "bootstrap_required": False, "can_write": True,
        "node_count": 0, "page_count": 0, "folder_count": 0,
        "last_updated_at": None, "recommended_action": "after every task assess user-project documentation; create only evidence-backed relevant pages when authorized",
    }
    task = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Document this work"}).json()
    folder = client.post("/api/v1/projects/default/documentation", headers=headers, json={"kind": "folder", "title": "Any structure"}).json()
    page = client.post("/api/v1/projects/default/documentation", headers=headers, json={"kind": "page", "title": "Store architecture", "parent_id": folder["id"], "content": "# Architecture\nPostgreSQL", "summary": "Current design", "work_item": task["key"]}).json()
    assert page["work_item_id"] == task["id"]
    listing = client.get("/api/v1/projects/default/documentation", headers=headers).json()["items"]
    assert {item["id"] for item in listing} == {folder["id"], page["id"]}
    assert next(item for item in listing if item["id"] == page["id"])["content_chars"] > 0
    assert "content" not in next(item for item in listing if item["id"] == page["id"])
    updated = client.patch(f"/api/v1/projects/default/documentation/{page['id']}", headers=headers, json={"content": "# Architecture\nPostgreSQL and MCP", "expected_version": 1, "change_reason": "MCP added"})
    assert updated.status_code == 200 and updated.json()["version"] == 2
    assert client.patch(f"/api/v1/projects/default/documentation/{page['id']}", headers=headers, json={"title": "stale", "expected_version": 1}).status_code == 409
    assert client.get("/api/v1/projects/default/documentation/search?q=PostgreSQL", headers=headers).json()["items"][0]["id"] == page["id"]
    assert client.get("/api/v1/projects/default/documentation/search?q=architecture%20current", headers=headers).json()["items"][0]["id"] == page["id"]
    revisions = client.get(f"/api/v1/projects/default/documentation/{page['id']}/revisions", headers=headers).json()
    assert [item["revision"] for item in revisions] == [2, 1]
    packet = client.post("/api/v1/projects/default/context-packet", headers=headers, json={"focus_task": task["key"], "max_chars": 4000}).json()
    assert packet["relevant_documents"][0]["id"] == page["id"]
    assert packet["documentation"]["status"] == "ready"
    assert packet["documentation"]["bootstrap_required"] is False
    assert packet["documentation"]["node_count"] == 2

    oversized = client.post(
        "/api/v1/projects/default/documentation",
        headers=headers,
        json={"kind": "page", "title": "Research report", "content": "x" * 12_001},
    )
    assert oversized.status_code == 422
    assert any(reason["source_type"] == "document" for reason in packet["retrieval_reasons"])


def test_linked_markdown_workspace_templates_backlinks_and_safe_import_export(client: TestClient, admin):
    _, headers = admin
    templates = client.get("/api/v1/projects/default/documentation/templates", headers=headers)
    assert templates.status_code == 200
    assert {item["key"] for item in templates.json()["items"]} == {"overview", "rules", "decision"}

    target = client.post("/api/v1/projects/default/documentation", headers=headers, json={
        "kind": "page", "title": "Governed Continuity Plane", "aliases": ["GCP"],
        "properties": {"type": "concept", "status": "confirmed"}, "content": "# Definition\nProject-owned continuity.",
    }).json()
    source = client.post("/api/v1/projects/default/documentation", headers=headers, json={
        "kind": "page", "title": "Experiment", "content": "Compare [[GCP|the continuity plane]] and [[Missing page]].",
    }).json()
    links = client.get(f"/api/v1/projects/default/documentation/{source['id']}/links", headers=headers).json()
    assert links["outgoing"][0] == {"label": "GCP", "node_id": target["id"], "resolved": True}
    assert links["unresolved"][0]["label"] == "Missing page"
    target_links = client.get(f"/api/v1/projects/default/documentation/{target['id']}/links", headers=headers).json()
    assert target_links["backlinks"][0]["node_id"] == source["id"]

    body = {"root": "docs", "files": [{"path": "research/result.md", "content": "# Result\nMeasured."}]}
    preview = client.post("/api/v1/projects/default/documentation/import/preview", headers=headers, json=body)
    assert preview.status_code == 410
    imported = client.post("/api/v1/projects/default/documentation/import", headers=headers, json=body)
    assert imported.status_code == 410
    assert client.post("/api/v1/projects/default/documentation/import/preview", headers=headers, json={"root": "docs", "files": [{"path": "../secret.md", "content": "x"}]}).status_code == 410



def test_defect_flow_review_gate_and_safe_plan_proposal(client: TestClient, admin):
    owner, headers = admin
    defect = client.post("/api/v1/projects/default/tasks", headers=headers, json={
        "title": "Login fails after refresh", "work_kind": "defect", "domains": ["frontend", "qa"],
        "defect": {"severity": "high", "observed_behavior": "Session is lost", "expected_behavior": "Session remains active", "reproduction_steps": ["Log in", "Refresh"]},
    })
    assert defect.status_code == 201
    item = defect.json()
    assert item["work_kind"] == "defect" and item["defect"]["severity"] == "high"
    assert client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Incomplete defect", "work_kind": "defect"}).status_code == 422

    advisory = client.post("/api/v1/projects/default/requests", headers=headers, json={
        "request_type": "review", "domain": "security", "blocking": False,
        "to_principal": owner["user_id"], "task": item["key"], "subject": "Security review",
    }).json()
    assert advisory["blocking"] in (False, 0)
    assert client.get(f"/api/v1/projects/default/tasks/{item['key']}", headers=headers).json()["status"] == "backlog"

    proposal = client.post("/api/v1/projects/default/plan-proposals", headers=headers, json={
        "title": "Triage defect", "goal": "Make the next action explicit", "assumptions": ["Owner will confirm priority"],
        "changes": [{"change_id": "triage", "operation": "update", "task": item["key"], "base_version": item["version"], "fields": {"status": "ready", "next_step": "Reproduce in a clean browser"}, "rationale": "Ready for triage"}],
    })
    assert proposal.status_code == 201
    assert client.get(f"/api/v1/projects/default/tasks/{item['key']}", headers=headers).json()["status"] == "backlog"
    applied = client.post(f"/api/v1/projects/default/plan-proposals/{proposal.json()['id']}/decision", headers=headers, json={"action": "apply", "selected_change_ids": ["triage"]})
    assert applied.status_code == 200 and applied.json()["status"] == "applied"
    assert client.get(f"/api/v1/projects/default/tasks/{item['key']}", headers=headers).json()["next_step"] == "Reproduce in a clean browser"
    flow = client.get("/api/v1/projects/default/flow", headers=headers).json()
    projected = next(row for row in flow["items"] if row["work_item"]["id"] == item["id"])
    assert projected["state"] == "never_started"


def test_run_lease_prevents_duplicate_work_and_recovers_after_expiry(client: TestClient, admin):
    owner, headers = admin
    task = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Leased work", "status": "ready"}).json()
    first = client.post("/api/v1/projects/default/runs", headers=headers, json={"task": task["key"], "harness": "codex", "lease_seconds": 300})
    assert first.status_code == 201
    run = first.json()
    assert run["heartbeat_at"] and run["lease_expires_at"]
    duplicate = client.post("/api/v1/projects/default/runs", headers=headers, json={"task": task["key"], "harness": "codex"})
    assert duplicate.status_code == 409
    heartbeat = client.post(f"/api/v1/projects/default/runs/{run['id']}/heartbeat", headers=headers, json={"lease_seconds": 600})
    assert heartbeat.status_code == 200 and heartbeat.json()["lease_expires_at"] > run["lease_expires_at"]
    assert client.post("/api/v1/projects", headers=headers, json={"slug": "lease-other", "name": "Lease Other"}).status_code == 201
    assert client.post(f"/api/v1/projects/lease-other/runs/{run['id']}/heartbeat", headers=headers, json={}).status_code == 404

    with client.app.state.store.db.connect() as connection:
        connection.execute("UPDATE runs SET lease_expires_at='2000-01-01T00:00:00Z' WHERE id=?", (run["id"],))
    recovered = client.post("/api/v1/projects/default/runs", headers=headers, json={"task": task["key"], "harness": "codex"})
    assert recovered.status_code == 201
    with client.app.state.store.db.connect() as connection:
        stale = connection.execute("SELECT status,release_reason FROM runs WHERE id=?", (run["id"],)).fetchone()
    assert stale["status"] == "failed" and stale["release_reason"] == "lease_expired"
    flow = client.get("/api/v1/projects/default/flow", headers=headers).json()
    lane = next(item for item in flow["items"] if item["work_item"]["id"] == task["id"])
    assert any(segment["lease_state"] == "active" for segment in lane["runs"])


def test_health_and_one_time_bootstrap(client: TestClient):
    installer = client.get("/install.sh")
    assert installer.status_code == 200
    assert "device-pairings/exchange" in installer.text or "continuara-client.py" in installer.text
    assert "continuara:workflow:start" in installer.text
    assert "context_packet_get" in installer.text
    assert "work_item_closeout" in installer.text
    launcher = client.get("/static/continuara-launcher.sh")
    assert launcher.status_code == 200
    assert "continuara-client.py" in launcher.text
    assert "compile(" in launcher.text
    assert client.get("/health").json()["bootstrapped"] is False
    version = client.get("/version")
    assert version.status_code == 200
    assert version.headers["cache-control"] == "no-store"
    manifest = version.json()
    assert manifest["release_version"] == manifest["client_version"] == "2.9.0rc54"
    assert manifest["minimum_supported_client_version"] == "2.9.0rc2"
    assert manifest["minimum_supported_launcher_version"] == "2.9.0rc2"
    assert client.get("/static/continuara-mark.svg").status_code == 200
    assert client.get("/static/favicon.svg").headers["content-type"].startswith("image/svg+xml")
    assert client.get("/static/site.webmanifest").status_code == 200
    assert manifest["mcp_protocol_versions"] == ["2025-06-18"]
    assert len(manifest["artifacts"]["client"]["sha256"]) == 64
    assert len(manifest["artifacts"]["launcher"]["sha256"]) == 64
    assert len(manifest["artifacts"]["codex_workflow_skill"]["sha256"]) == 64
    first = client.post(
        "/api/v1/auth/bootstrap",
        headers={"X-Bootstrap-Secret": "test-bootstrap"},
        json={"name": "Owner", "project_name": "Demo", "project_slug": "default"},
    )
    assert first.status_code == 201
    assert first.json()["token"].startswith("cmh_")
    assert client.get("/health").json()["bootstrapped"] is True
    again = client.post(
        "/api/v1/auth/bootstrap",
        headers={"X-Bootstrap-Secret": "test-bootstrap"},
        json={"name": "Other", "project_name": "Other", "project_slug": "other"},
    )
    assert again.status_code == 409


def test_invalid_tokens_are_rejected(client: TestClient):
    assert client.get("/api/v1/projects").status_code == 401
    assert client.get("/api/v1/projects", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_github_login_is_optional_and_uses_canonical_callback(tmp_path: Path):
    disabled = create_app(Settings(database_path=tmp_path / "disabled.db", token_pepper="pepper", secure_cookies=False))
    with TestClient(disabled) as disabled_client:
        assert disabled_client.get("/api/v1/auth/registration").json()["github"] is False
        assert disabled_client.get("/api/v1/auth/github/start").status_code == 404

    enabled = create_app(Settings(database_path=tmp_path / "enabled.db", token_pepper="pepper", secure_cookies=False, public_url="https://continuara.example", github_client_id="client-id", github_client_secret="client-secret"))
    with TestClient(enabled) as enabled_client:
        response = enabled_client.get("/api/v1/auth/github/start", follow_redirects=False)
        query = parse_qs(urlparse(response.headers["location"]).query)
        assert response.status_code == 302
        assert query["redirect_uri"] == ["https://continuara.example/api/v1/auth/github/callback"]
        assert query["client_id"] == ["client-id"]
        assert "continuara_oauth_nonce=" in response.headers["set-cookie"]


def test_github_identity_creates_one_account_and_reuses_it(client: TestClient):
    first = client.app.state.store.login_github_human("12345", "octocat", "Octo Cat", 24, "test")
    second = client.app.state.store.login_github_human("12345", "octocat-renamed", "Octo Cat", 24, "test")
    assert first["user_id"] == second["user_id"]
    with client.app.state.store.db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) AS count FROM external_identities WHERE provider='github'").fetchone()["count"] == 1
        assert connection.execute("SELECT provider_username FROM external_identities WHERE provider='github'").fetchone()["provider_username"] == "octocat-renamed"
        assert connection.execute("SELECT COUNT(*) AS count FROM projects WHERE owner_id=?", (first["user_id"],)).fetchone()["count"] == 1
        assert connection.execute("SELECT name FROM organizations WHERE owner_id=?", (first["user_id"],)).fetchone()["name"] == "Моё пространство"


def test_human_registration_login_csrf_account_and_logout(client: TestClient):
    registered = client.post(
        "/api/v1/auth/register",
        json={"username": "alice", "password": "correct horse battery staple", "display_name": "Alice", "organization_name": "Alice Studio", "project_name": "Launch"},
    )
    assert registered.status_code == 201
    assert registered.json()["csrf_token"]
    assert "continuara_session=" in registered.headers["set-cookie"]
    assert "HttpOnly" in registered.headers["set-cookie"]
    csrf = registered.json()["csrf_token"]
    with client.app.state.store.db.connect() as connection:
        credential = connection.execute("SELECT password_hash FROM users WHERE username=?", ("alice",)).fetchone()
        session = connection.execute("SELECT secret_hash,csrf_hash FROM web_sessions WHERE user_id=?", (registered.json()["user_id"],)).fetchone()
    assert credential["password_hash"].startswith("$argon2id$")
    assert "correct horse" not in credential["password_hash"]
    assert session["csrf_hash"] != csrf
    me = client.get("/api/v1/auth/me")
    assert me.status_code == 200
    assert me.json()["username"] == "alice"
    assert me.json()["auth_type"] == "session"
    assert "admin" not in me.json()["scopes"]
    assert {"memory:read", "memory:write", "tasks:read", "tasks:write"} <= set(me.json()["scopes"])
    account = client.get("/api/v1/account")
    assert account.status_code == 200
    assert account.json()["name"] == "Alice"
    project = account.json()["projects"][0]
    archived = client.patch(
        f"/api/v1/projects/{project['slug']}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "archived", "change_reason": "cabinet archive test"},
    )
    assert archived.status_code == 200
    assert archived.json()["status"] == "archived"
    assert client.patch(
        f"/api/v1/projects/{project['slug']}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "active", "change_reason": "cabinet restore test"},
    ).json()["status"] == "active"
    assert len(account.json()["organizations"]) == 1
    assert len(account.json()["projects"]) == 1
    assert client.post("/api/v1/projects/default/tasks", json={"title": "No CSRF"}).status_code == 403
    old_csrf = csrf
    refreshed_csrf = client.get("/api/v1/auth/csrf")
    assert refreshed_csrf.status_code == 200
    csrf = refreshed_csrf.json()["csrf_token"]
    assert csrf != old_csrf
    assert client.post(
        "/api/v1/projects/default/tasks", headers={"X-CSRF-Token": old_csrf}, json={"title": "Expired CSRF"}
    ).status_code == 403
    created = client.post(
        "/api/v1/projects/default/tasks",
        headers={"X-CSRF-Token": csrf},
        json={"title": "Human task", "status": "in_progress", "next_step": "Verify the result"},
    )
    assert created.status_code == 201, created.text
    overview = client.get("/api/v1/account/workspaces")
    assert overview.status_code == 200
    assert overview.json()[0]["name"] == "Alice Studio"
    project_overview = overview.json()[0]["projects"][0]
    assert project_overview["name"] == "Launch"
    assert project_overview["counts"]["in_progress"] == 1
    assert project_overview["active_count"] == 1
    assert project_overview["focus"] == {
        "key": "TASK-1", "title": "Human task", "status": "in_progress", "next_step": "Verify the result"
    }
    duplicate = client.post(
        "/api/v1/auth/register",
        json={"username": "alice", "password": "another strong password", "display_name": "Other", "organization_name": "Other", "project_name": "Other"},
    )
    assert duplicate.status_code == 409
    assert client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 204
    assert client.get("/api/v1/account").status_code == 401
    bad = client.post("/api/v1/auth/login", json={"username": "alice", "password": "wrong"})
    assert bad.status_code == 401
    logged_in = client.post("/api/v1/auth/login", json={"username": "alice", "password": "correct horse battery staple"})
    assert logged_in.status_code == 200


def test_passwordless_email_code_is_digest_only_expiring_and_one_time(tmp_path: Path, monkeypatch):
    settings = Settings(
        database_path=tmp_path / "email.db", token_pepper="email-pepper", allow_registration=True,
        secure_cookies=False, email_smtp_user="login@continuara.ru", email_smtp_password="secret",
        email_from="login@continuara.ru",
    )
    with TestClient(create_app(settings)) as email_client:
        sent = []
        monkeypatch.setattr(email_client.app.state.email_delivery, "send_login_code", lambda recipient, code, ttl: sent.append((recipient, code, ttl)))
        registered = email_client.post("/api/v1/auth/register", json={
            "email": "Person@Example.COM", "username": "mail-user", "password": "correct horse battery",
            "display_name": "Mail User", "organization_name": "Mail Org", "project_name": "Mail Project",
        })
        assert registered.status_code == 201
        csrf = registered.json()["csrf_token"]
        assert email_client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 204

        requested = email_client.post("/api/v1/auth/email/request-code", json={"email": "PERSON@example.com"})
        assert requested.status_code == 202
        challenge_id = requested.json()["challenge_id"]
        assert sent and sent[0][0] == "person@example.com" and len(sent[0][1]) == 6
        code = sent[0][1]
        with email_client.app.state.store.db.connect() as connection:
            row = connection.execute("SELECT email,code_hash FROM email_login_challenges WHERE id=?", (challenge_id,)).fetchone()
        assert row["email"] == "person@example.com"
        assert row["code_hash"] != code
        assert code not in row["code_hash"]

        assert email_client.post("/api/v1/auth/email/verify-code", json={"email": "person@example.com", "challenge_id": challenge_id, "code": "000000"}).status_code == 401
        verified = email_client.post("/api/v1/auth/email/verify-code", json={"email": "person@example.com", "challenge_id": challenge_id, "code": code})
        assert verified.status_code == 200
        assert "continuara_session=" in verified.headers["set-cookie"]
        assert email_client.post("/api/v1/auth/email/verify-code", json={"email": "person@example.com", "challenge_id": challenge_id, "code": code}).status_code == 401


def test_passwordless_request_does_not_enumerate_accounts(tmp_path: Path, monkeypatch):
    settings = Settings(database_path=tmp_path / "enumeration.db", token_pepper="pepper", secure_cookies=False,
                        email_smtp_user="login@continuara.ru", email_smtp_password="secret", email_from="login@continuara.ru")
    with TestClient(create_app(settings)) as email_client:
        sent = []
        monkeypatch.setattr(email_client.app.state.email_delivery, "send_login_code", lambda *args: sent.append(args))
        response = email_client.post("/api/v1/auth/email/request-code", json={"email": "missing@example.com"})
        assert response.status_code == 202
        assert response.json()["message"] == "Если адрес привязан к аккаунту, код отправлен"
        assert sent == []


def test_request_ids_and_secret_safe_operator_metrics(client: TestClient, admin):
    _, headers = admin
    supplied = "release-smoke-1234"
    health = client.get("/health", headers={"X-Request-ID": supplied})
    assert health.status_code == 200
    assert health.headers["X-Request-ID"] == supplied

    generated = client.get("/missing", headers={"X-Request-ID": "bad id"})
    assert generated.status_code == 404
    assert generated.headers["X-Request-ID"] != "bad id"
    assert len(generated.headers["X-Request-ID"]) == 32

    denied = client.get("/api/v1/operations/status")
    assert denied.status_code == 401
    status = client.get("/api/v1/operations/status", headers=headers)
    assert status.status_code == 200
    payload = status.json()
    assert payload["backup"]["state"] == "not_configured"
    assert payload["alerts"] == []
    assert any(item["route"] == "/health" for item in payload["http"]["series"])
    serialized = status.text.lower()
    assert "authorization" not in serialized
    assert "bearer" not in serialized


def test_backup_signal_reports_fresh_overdue_and_unreadable(tmp_path: Path, monkeypatch):
    marker = tmp_path / "status.json"
    monkeypatch.setattr("codex_memory_hub.observability.time", lambda: 10_000)
    marker.write_text('{"completed_at":9900,"verified":true}\n', encoding="utf-8")
    assert backup_signal(marker, 1) == {"state": "ok", "age_seconds": 100, "verified": True}
    marker.write_text('{"completed_at":1,"verified":true}\n', encoding="utf-8")
    assert backup_signal(marker, 1)["alert"] == "backup_overdue"
    marker.write_text("not-json", encoding="utf-8")
    assert backup_signal(marker, 1) == {"state": "unhealthy", "alert": "backup_status_unreadable"}


def test_password_change_requires_csrf_and_updates_login(client: TestClient):
    registered = client.post(
        "/api/v1/auth/register",
        json={"username": "password-user", "password": "correct horse battery staple", "display_name": "Password User", "organization_name": "Password Org", "project_name": "Password Project"},
    )
    csrf = registered.json()["csrf_token"]
    assert client.post("/api/v1/account/password", json={"current_password": "correct horse battery staple", "new_password": "new correct horse battery staple"}).status_code == 403
    assert client.post("/api/v1/account/password", headers={"X-CSRF-Token": csrf}, json={"current_password": "wrong", "new_password": "new correct horse battery staple"}).status_code == 422
    assert client.post("/api/v1/account/password", headers={"X-CSRF-Token": csrf}, json={"current_password": "correct horse battery staple", "new_password": "new correct horse battery staple"}).status_code == 204
    assert client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 204
    assert client.post("/api/v1/auth/login", json={"username": "password-user", "password": "correct horse battery staple"}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"username": "password-user", "password": "new correct horse battery staple"}).status_code == 200


def test_local_password_minimum_is_eight_characters(client: TestClient):
    too_short = client.post(
        "/api/v1/auth/register",
        json={"username": "short-pass", "password": "1234567", "display_name": "Short", "organization_name": "Short Org", "project_name": "Short Project"},
    )
    assert too_short.status_code == 422
    accepted = client.post(
        "/api/v1/auth/register",
        json={"username": "eight-pass", "password": "12345678", "display_name": "Eight", "organization_name": "Eight Org", "project_name": "Eight Project"},
    )
    assert accepted.status_code == 201


def test_local_api_docs_do_not_require_external_cdn(client: TestClient):
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "/static/docs.js" in docs.text
    assert "cdn.jsdelivr" not in docs.text
    assert client.get("/static/docs.js").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    assert "[hidden]{display:none!important}" in client.get("/static/styles.css").text


def test_ui_waits_for_session_resolution_before_revealing_a_surface(client: TestClient):
    page = client.get("/").text
    script = client.get("/static/app.js").text
    styles = client.get("/static/styles.css").text
    assert 'class="app-booting"' in page
    assert 'id="boot-screen"' in page
    assert "await refresh();\n  showApp();" in script
    assert ".app-booting #boot-screen" in styles


def test_schema_validation_mode_never_initializes_missing_database(tmp_path):
    path = tmp_path / "missing.db"
    app = create_app(Settings(database_path=path, token_pepper="pepper", secure_cookies=False, auto_migrate=False))
    with pytest.raises(DatabaseIntegrityError, match="not initialized"):
        with TestClient(app):
            pass
    assert not path.exists()


def test_schema_validation_mode_accepts_explicitly_migrated_database(tmp_path):
    settings = Settings(database_path=tmp_path / "ready.db", token_pepper="pepper", secure_cookies=False, auto_migrate=False)
    create_database(settings.database_path).initialize()
    app = create_app(settings)
    with TestClient(app) as validated:
        assert validated.get("/health").status_code == 200


def test_human_ui_focuses_on_codex_connections_and_access(client: TestClient):
    page = client.get("/")
    script = client.get("/static/app.js")
    styles = client.get("/static/styles.css")
    assert page.status_code == script.status_code == styles.status_code == 200
    for marker in ('id="workspace-structure"', 'data-view="connect"', 'data-view="inbox"', 'id="attention-sections"', 'id="inbox-new-request"', 'data-view="board"', 'data-work-section="todo"', 'id="quick-note-form"', 'data-view="workspace"', 'id="agents"', 'id="tokens"', 'id="project-invites"', 'id="grants"'):
        assert marker in page.text
    primary_navigation = page.text.split('<nav class="tabs"', 1)[1].split('</nav>', 1)[0]
    for removed in ('data-view="overview"', 'data-view="memory"'):
        assert removed not in primary_navigation
    for contract in ("prepareConnectPage", "renderConnectStatus", "renderWorkspace", "renderTokens", "renderDevices"):
        assert contract in script.text
    for marker in ('id="agent-startup-status"', 'data-connect-harness="codex"', 'data-connect-harness="claude-code"', 'data-connect-harness="hermes"', 'Подключить Codex', 'id="verify-instant-connect"', 'id="connect-verification-result"'):
        assert marker in page.text
    assert 'id="connect-device-list"' not in page.text
    assert "path = '/app/connect'" in script.text
    assert "auto_discover: connectMode !== 'current'" in script.text
    assert 'data-connect-mode="current"' in page.text
    for contract in ("prepareConnectPage", "renderConnectStatus", "minimum_supported_client_version", "last_seen_at", "selectedConnectHarness", "--harness '${harness}'", "continuara_connect_attempt", "item.subject_ref === expectedSubject"):
        assert contract in script.text
    for product_label in ("Пространства и подключения", "Люди, ключи и подключения", "Ключи проекта"):
        assert product_label in page.text
    assert "workspace-bootstrap" not in script.text[script.text.index("async function refresh()") : script.text.index("function renderAll()")]
    assert "button:focus-visible" in styles.text
    assert "@media(max-width:720px)" in styles.text
    assert "renderEpicDetail" in script.text
    assert 'data-add-child' in script.text
    assert 'id="hierarchy-detail-mount"' in page.text
    assert 'id="board-detail-mount"' in page.text
    assert "placeWorkDetail" in script.text
    assert 'id="context-briefing"' in page.text
    for guide_contract in ("С чего начать", "Как устроен проект", "Что ещё нужно описать", "data-guide-document", "data-guide-task"):
        assert guide_contract in script.text
    assert 'id="context-task"' in page.text
    assert "loadContextPacket" in script.text
    assert "Рабочий контекст собран" in script.text
    assert ".context-briefing" in styles.text


def test_workspace_bootstrap_is_bounded_and_project_authorized(client: TestClient, admin):
    _, headers = admin
    created = client.post(
        "/api/v1/projects/default/tasks",
        headers=headers,
        json={"title": "Bootstrap focus", "status": "in_progress", "priority": 0, "next_step": "Continue"},
    ).json()
    client.post(
        "/api/v1/projects/default/memories",
        headers=headers,
        json={"kind": "decision", "title": "Bootstrap memory", "body": "PostgreSQL is canonical"},
    )
    response = client.get("/api/v1/projects/default/workspace-bootstrap", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["selected_task_id"] == created["id"]
    assert body["selected_workflow"]["work_item"]["id"] == created["id"]
    assert body["quality"]["method"] == "deterministic-v1"
    assert 0 <= body["quality"]["score"] <= 100
    assert sum(item["max_score"] for item in body["quality"]["components"]) == 100
    assert body["limits"] == {"tasks": 200, "memories": 100, "resources": 100, "lesson_proposals": 100, "requests": 100, "activities": 30}
    assert body["requests"] == []
    assert len(response.content) < 250_000
    assert client.get("/api/v1/projects/other/workspace-bootstrap", headers=headers).status_code == 404


def test_project_quality_is_explainable_and_authorized(client: TestClient, admin):
    _, headers = admin
    response = client.get("/api/v1/projects/default/quality", headers=headers)
    assert response.status_code == 200
    quality = response.json()
    assert quality["status"] in {"empty", "critical", "attention", "healthy"}
    assert all({"code", "severity", "title", "detail", "action", "view"} <= set(item) for item in quality["gaps"])
    assert client.get("/api/v1/projects/other/quality", headers=headers).status_code == 404


def test_recoverable_trash_hides_and_restores_project_state(client: TestClient, admin):
    _, headers = admin
    task = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Mistaken task", "status": "in_progress"}).json()
    memory = client.post("/api/v1/projects/default/memories", headers=headers, json={"title": "Mistaken fact", "body": "temporary"}).json()
    resource = client.post(
        "/api/v1/projects/default/resources",
        headers=headers,
        json={"title": "Mistaken doc", "locator": "repo:docs/mistake.md", "l0_abstract": "temporary"},
    ).json()
    removed = []
    for object_type, reference, item in (("work_item", task["key"], task), ("memory", memory["id"], memory), ("resource", resource["id"], resource)):
        response = client.post(
            f"/api/v1/projects/default/trash/{object_type}/{reference}",
            headers=headers,
            json={"reason": "Created by mistake", "expected_version": item["version"]},
        )
        assert response.status_code == 200
        assert response.json()["deleted_at"]
        removed.append(response.json())

    assert not any(item["id"] == task["id"] for item in client.get("/api/v1/projects/default/tasks", headers=headers).json())
    assert not any(item["id"] == memory["id"] for item in client.get("/api/v1/projects/default/memories", headers=headers).json())
    assert not any(item["id"] == resource["id"] for item in client.get("/api/v1/projects/default/resources", headers=headers).json())
    assert client.get(f"/api/v1/projects/default/tasks/{task['key']}", headers=headers).status_code == 404
    trash = client.get("/api/v1/projects/default/trash", headers=headers).json()
    assert {(item["object_type"], item["id"]) for item in trash} >= {("work_item", task["id"]), ("memory", memory["id"]), ("resource", resource["id"])}

    for object_type, item in zip(("work_item", "memory", "resource"), removed):
        response = client.post(
            f"/api/v1/projects/default/trash/{object_type}/{item['id']}/restore",
            headers=headers,
            json={"expected_version": item["version"]},
        )
        assert response.status_code == 200
        assert response.json()["deleted_at"] is None
    actions = {event["action"] for event in client.get("/api/v1/projects/default/audit", headers=headers).json()}
    assert {"work_item.trashed", "work_item.restored", "memory.trashed", "memory.restored", "resource.trashed", "resource.restored"} <= actions


def test_trash_rejects_work_item_with_live_children(client: TestClient, admin):
    _, headers = admin
    parent = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Parent", "type": "epic"}).json()
    client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Child", "parent": parent["key"]})
    response = client.post(
        f"/api/v1/projects/default/trash/work_item/{parent['key']}",
        headers=headers,
        json={"reason": "Wrong epic"},
    )
    assert response.status_code == 422
    assert "child" in response.json()["detail"]


def test_manual_invite_joins_registered_human_without_email(client: TestClient):
    alice = client.post(
        "/api/v1/auth/register",
        json={"username": "alice2", "password": "correct horse battery staple", "display_name": "Alice", "organization_name": "Shared Org", "project_name": "Shared"},
    )
    assert alice.status_code == 201
    csrf = alice.json()["csrf_token"]
    organization_id = alice.json()["organization_id"]
    invite = client.post(
        f"/api/v1/organizations/{organization_id}/invites",
        headers={"X-CSRF-Token": csrf},
        json={"role": "member", "ttl_days": 7, "max_uses": 1},
    )
    assert invite.status_code == 201
    assert invite.json()["code"].startswith("cvi_")
    with TestClient(client.app) as bob_client:
        bob = bob_client.post(
            "/api/v1/auth/register",
            json={"username": "bob2", "password": "another correct horse battery", "display_name": "Bob", "organization_name": "Bob Org", "project_name": "Bob Project"},
        )
        assert bob.status_code == 201
        accepted = bob_client.post(
            "/api/v1/invites/accept",
            headers={"X-CSRF-Token": bob.json()["csrf_token"]},
            json={"code": invite.json()["code"]},
        )
        assert accepted.status_code == 200
        assert accepted.json()["organization_id"] == organization_id
        assert len(bob_client.get("/api/v1/organizations").json()) == 2
        reused = bob_client.post(
            "/api/v1/invites/accept",
            headers={"X-CSRF-Token": bob.json()["csrf_token"]},
            json={"code": invite.json()["code"]},
        )
        assert reused.status_code == 422


def test_project_invitation_link_is_single_use_and_project_bound(client: TestClient, monkeypatch):
    owner = client.post(
        "/api/v1/auth/register",
        json={"username": "link-owner", "password": "correct horse battery staple", "display_name": "Owner", "organization_name": "Link Org", "project_name": "Shared Link Project"},
    ).json()
    owner_csrf = {"X-CSRF-Token": owner["csrf_token"]}
    organization_only = client.post(
        f"/api/v1/organizations/{owner['organization_id']}/users", headers=owner_csrf,
        json={"name": "Organization only", "role": "member"},
    ).json()
    sibling = client.post(
        "/api/v1/projects", headers=owner_csrf,
        json={"slug": "private-sibling", "name": "Private sibling", "organization": owner["organization_id"]},
    )
    assert sibling.status_code == 201
    delivered = []
    monkeypatch.setattr(client.app.state.email_delivery, "send_project_invitation", lambda *args: delivered.append(args))
    monkeypatch.setattr(client.app.state.email_delivery, "send_login_code", lambda *args: delivered.append(args))
    created = client.post(
        f"/api/v1/projects/{owner['project_id']}/invites", headers=owner_csrf,
        json={"email": " GUEST@example.com ", "project_role": "viewer", "ttl_days": 7},
    )
    assert created.status_code == 201, created.text
    invitation = created.json()
    assert invitation["recipient_email"] == "guest@example.com"
    assert delivered and delivered[0][0] == "guest@example.com" and delivered[0][4] == "viewer"
    assert invitation["invite_url"].startswith(f"/invite/{invitation['id']}#cpi_{invitation['id']}_")
    secret = invitation["invite_url"].split(f"#cpi_{invitation['id']}_", 1)[1]
    assert "secret" not in invitation
    listed = client.get(f"/api/v1/projects/{owner['project_id']}/invites").json()
    assert listed[0]["status"] == "pending"
    assert listed[0]["recipient_email"] == "guest@example.com"
    assert listed[0]["delivery_status"] == "sent" and listed[0]["delivery_attempts"] == 1
    assert secret not in json.dumps(listed)
    preview = client.post(f"/api/v1/invitations/{invitation['id']}/preview", json={"secret": secret})
    assert preview.status_code == 200
    assert preview.json()["project_name"] == "Shared Link Project"

    with TestClient(client.app) as guest_client:
        guest = guest_client.post(
            "/api/v1/auth/register",
            json={"email": "guest@example.com", "username": "link-guest", "password": "another correct horse battery", "display_name": "Guest", "organization_name": "Guest Org", "project_name": "Guest Project"},
        ).json()
        unverified = guest_client.post(
            f"/api/v1/invitations/{invitation['id']}/accept",
            headers={"X-CSRF-Token": guest["csrf_token"]}, json={"secret": secret},
        )
        assert unverified.status_code == 403
        with guest_client.app.state.store.db.connect() as connection:
            connection.execute("UPDATE users SET email_verified_at=? WHERE id=?", ("2026-09-04T00:00:00Z", guest["user_id"]))
        accepted = guest_client.post(
            f"/api/v1/invitations/{invitation['id']}/accept",
            headers={"X-CSRF-Token": guest["csrf_token"]}, json={"secret": secret},
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["project_id"] == owner["project_id"]
        assert accepted.json()["project_role"] == "viewer"
        assert guest_client.get(f"/api/v1/projects/{owner['project_id']}/tasks").status_code == 200
        assert guest_client.get("/api/v1/projects/private-sibling/tasks").status_code == 404
        participants = guest_client.get(f"/api/v1/projects/{owner['project_id']}/participants")
        assert participants.status_code == 200
        assert {item["id"] for item in participants.json()} == {owner["user_id"], guest["user_id"]}
        assert organization_only["id"] not in {item["id"] for item in participants.json()}
        assert guest_client.post(
            f"/api/v1/projects/{owner['project_id']}/invites",
            headers={"X-CSRF-Token": guest["csrf_token"]}, json={"project_role": "editor"},
        ).status_code == 404
        assert guest_client.post(
            f"/api/v1/invitations/{invitation['id']}/accept",
            headers={"X-CSRF-Token": guest["csrf_token"]}, json={"secret": secret},
        ).status_code == 404

    token = client.post(
        "/api/v1/auth/tokens", headers=owner_csrf,
        json={"name": "invite-agent", "project": owner["project_id"], "scopes": ["tasks:read"]},
    ).json()["token"]
    second = client.post(
        f"/api/v1/projects/{owner['project_id']}/invites", headers=owner_csrf,
        json={"project_role": "editor"},
    ).json()
    second_secret = second["invite_url"].split(f"#cpi_{second['id']}_", 1)[1]
    assert client.post(
        f"/api/v1/invitations/{second['id']}/accept",
        headers={"Authorization": f"Bearer {token}"}, json={"secret": second_secret},
    ).status_code == 403
    assert client.delete(f"/api/v1/projects/{owner['project_id']}/invites/{second['id']}", headers=owner_csrf).status_code == 204
    assert client.post(f"/api/v1/invitations/{second['id']}/preview", json={"secret": second_secret}).status_code == 404
    retry = client.post(f"/api/v1/projects/{owner['project_id']}/invites", headers=owner_csrf, json={"email": "retry@example.com", "project_role": "editor"}).json()
    resent = client.post(f"/api/v1/projects/{owner['project_id']}/invites/{retry['id']}/resend", headers=owner_csrf)
    assert resent.status_code == 201 and resent.json()["id"] != retry["id"]
    invite_states = {item["id"]: item for item in client.get(f"/api/v1/projects/{owner['project_id']}/invites", headers=owner_csrf).json()}
    assert invite_states[retry["id"]]["status"] == "revoked"
    assert invite_states[resent.json()["id"]]["delivery_status"] == "sent"


def test_browser_session_obeys_project_role_and_cannot_issue_privileged_agent(client: TestClient):
    owner = client.post(
        "/api/v1/auth/register",
        json={"username": "role-owner", "password": "correct horse battery staple", "display_name": "Owner", "organization_name": "Shared Role Org", "project_name": "Shared Role Project"},
    )
    owner_csrf = owner.json()["csrf_token"]
    project_id = owner.json()["project_id"]
    invite = client.post(
        f"/api/v1/organizations/{owner.json()['organization_id']}/invites",
        headers={"X-CSRF-Token": owner_csrf},
        json={"role": "member"},
    ).json()
    with TestClient(client.app) as viewer_client:
        viewer = viewer_client.post(
            "/api/v1/auth/register",
            json={"username": "role-viewer", "password": "another correct horse battery", "display_name": "Viewer", "organization_name": "Viewer Org", "project_name": "Viewer Project"},
        )
        viewer_csrf = viewer.json()["csrf_token"]
        assert viewer_client.post("/api/v1/invites/accept", headers={"X-CSRF-Token": viewer_csrf}, json={"code": invite["code"]}).status_code == 200
        grant = client.post(
            f"/api/v1/projects/{project_id}/grants",
            headers={"X-CSRF-Token": owner_csrf},
            json={"user_id": viewer.json()["user_id"], "role": "viewer"},
        )
        assert grant.status_code == 201
        assert viewer_client.get(f"/api/v1/projects/{project_id}/memories").status_code == 200
        assert viewer_client.post(f"/api/v1/projects/{project_id}/memories", headers={"X-CSRF-Token": viewer_csrf}, json={"title": "Denied", "body": "Denied"}).status_code == 404
        token = viewer_client.post(
            "/api/v1/auth/tokens",
            headers={"X-CSRF-Token": viewer_csrf},
            json={"name": "too-powerful", "project": project_id, "scopes": ["memory:write"]},
        )
        assert token.status_code == 422


def test_login_rate_limit(client: TestClient):
    for _ in range(5):
        assert client.post("/api/v1/auth/login", json={"username": "missing-user", "password": "wrong"}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"username": "missing-user", "password": "wrong"}).status_code == 429


def test_operator_assisted_password_reset_is_single_use_and_revokes_sessions(client: TestClient):
    registered = client.post(
        "/api/v1/auth/register",
        json={"username": "recover-me", "password": "correct horse battery", "display_name": "Recover", "organization_name": "Recover Org", "project_name": "Recover Project"},
    )
    assert registered.status_code == 201
    reset = client.app.state.store.issue_password_reset("recover-me", ttl_minutes=30)

    completed = client.post(
        "/api/v1/auth/password-reset/complete",
        json={"token": reset["token"], "new_password": "new correct horse battery"},
    )
    assert completed.status_code == 204
    assert client.get("/api/v1/auth/me").status_code == 401
    assert client.post(
        "/api/v1/auth/password-reset/complete",
        json={"token": reset["token"], "new_password": "another correct horse battery"},
    ).status_code == 400
    assert client.post("/api/v1/auth/login", json={"username": "recover-me", "password": "correct horse battery"}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"username": "recover-me", "password": "new correct horse battery"}).status_code == 200


def test_production_session_cookie_uses_host_prefix_and_secure_flag(tmp_path: Path):
    app = create_app(Settings(database_path=tmp_path / "secure.db", token_pepper="pepper", allow_registration=True, secure_cookies=True))
    with TestClient(app, base_url="https://continuara.test") as secure_client:
        registered = secure_client.post(
            "/api/v1/auth/register",
            json={"username": "secure-user", "password": "correct horse battery staple", "display_name": "Secure", "organization_name": "Secure Org", "project_name": "Secure Project"},
        )
    cookie = registered.headers["set-cookie"]
    assert cookie.startswith("__Host-continuara_session=")
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=lax" in cookie
    assert "Path=/" in cookie


def test_token_scopes_and_revocation(client: TestClient, admin):
    _, headers = admin
    created = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"name": "reader", "scopes": ["memory:read", "tasks:read"], "project": "default", "subject_ref": "node:test"},
    )
    assert created.status_code == 201
    token = created.json()
    reader = {"Authorization": f"Bearer {token['token']}"}
    assert client.get("/api/v1/projects", headers=reader).status_code == 200
    assert client.post("/api/v1/organizations", headers=reader, json={"slug": "agent-must-not-manage", "name": "Denied"}).status_code == 403
    assert client.get("/api/v1/auth/tokens", headers=reader).status_code == 403
    denied = client.post(
        "/api/v1/projects/default/memories",
        headers=reader,
        json={"title": "No", "body": "Cannot write"},
    )
    assert denied.status_code == 403
    assert client.delete(f"/api/v1/auth/tokens/{token['id']}", headers=headers).status_code == 204
    assert client.get("/api/v1/projects", headers=reader).status_code == 401


def test_organization_slug_is_generated_and_unique(client: TestClient, admin):
    _, headers = admin
    first = client.post("/api/v1/organizations", headers=headers, json={"name": "Ригинтел"})
    second = client.post("/api/v1/organizations", headers=headers, json={"name": "Ригинтел"})
    assert first.status_code == second.status_code == 201
    assert first.json()["slug"].startswith("workspace-")
    assert second.json()["slug"].startswith("workspace-")
    assert first.json()["slug"] != second.json()["slug"]


def test_token_expiry_and_admin_binding_are_validated(client: TestClient, admin):
    _, headers = admin
    past = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"name": "expired", "project": "default", "scopes": ["memory:read"], "expires_at": "2020-01-01T00:00:00Z"},
    )
    assert past.status_code == 422
    naive = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"name": "naive", "project": "default", "scopes": ["memory:read"], "expires_at": "2099-01-01T00:00:00"},
    )
    assert naive.status_code == 422
    project_admin = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"name": "confusing-admin", "project": "default", "scopes": ["admin"]},
    )
    assert project_admin.status_code == 422
    empty = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"name": "empty", "project": "default", "scopes": []},
    )
    assert empty.status_code == 422


def test_token_inventory_has_project_but_never_raw_secret(client: TestClient, admin):
    _, headers = admin
    issued = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"name": "inventory", "project": "default", "scopes": ["memory:read"]},
    )
    assert issued.status_code == 201
    rows = client.get("/api/v1/auth/tokens", headers=headers).json()
    row = next(item for item in rows if item["id"] == issued.json()["id"])
    assert row["project_slug"] == "default"
    assert row["user_name"] == "Owner"
    assert "token" not in row


def test_memory_search_edges_and_context(client: TestClient, admin):
    _, headers = admin
    first = client.post(
        "/api/v1/projects/default/memories",
        headers=headers,
        json={"kind": "decision", "title": "Выбрали SQLite", "body": "Для простого локального запуска", "status": "confirmed", "confidence": 0.9, "tags": ["architecture"]},
    )
    assert first.status_code == 201
    second = client.post(
        "/api/v1/projects/default/memories",
        headers=headers,
        json={"kind": "evidence", "title": "Один сервер", "body": "Ожидается один writer"},
    )
    assert second.status_code == 201
    edge = client.post(
        "/api/v1/projects/default/memory-edges",
        headers=headers,
        json={"from_memory_id": second.json()["id"], "to_memory_id": first.json()["id"], "relation": "supports"},
    )
    assert edge.status_code == 201
    found = client.get("/api/v1/projects/default/memories/search", headers=headers, params={"q": "SQLite"})
    assert found.status_code == 200
    assert found.json()[0]["title"] == "Выбрали SQLite"
    context = client.post("/api/v1/projects/default/context", headers=headers, json={"query": "локальный SQLite"})
    assert context.status_code == 200
    assert context.json()["memories"]


def test_dynamic_memory_precedence_excludes_unverified_and_superseded_from_context(client: TestClient, admin):
    _, headers = admin
    old = client.post("/api/v1/projects/default/memories", headers=headers, json={
        "kind": "decision", "title": "Shop deployment", "body": "One container per shop",
        "status": "confirmed", "confidence": 1, "tags": ["architecture", "shops"],
    }).json()
    doubtful = client.post("/api/v1/projects/default/memories", headers=headers, json={
        "kind": "decision", "title": "Unreviewed shop idea", "body": "Maybe restore separate containers",
        "status": "unverified", "confidence": 0.2, "tags": ["architecture", "shops"],
    }).json()
    replaced = client.post(
        f"/api/v1/projects/default/memories/{old['id']}/supersede", headers=headers,
        json={"kind": "decision", "title": "Shared shop architecture",
              "body": "All shops use the shared structure", "status": "confirmed", "confidence": 1,
              "tags": ["architecture", "shops"], "expected_version": old["version"],
              "reason": "Product concept changed"},
    )
    assert replaced.status_code == 201, replaced.text
    current = replaced.json()
    assert client.get(f"/api/v1/projects/default/memories/{old['id']}", headers=headers).json()["status"] == "superseded"
    management_search = client.get("/api/v1/projects/default/memories/search", headers=headers, params={"q": "shop"}).json()
    assert doubtful["id"] in {item["id"] for item in management_search}
    packet = client.post("/api/v1/projects/default/context-packet", headers=headers, json={"query": "shop architecture"}).json()
    ids = {item["id"] for item in packet["relevant_knowledge"]}
    assert current["id"] in ids
    assert old["id"] not in ids
    assert doubtful["id"] not in ids
    with client.app.state.store.db.connect() as connection:
        edge = connection.execute("SELECT * FROM memory_edges WHERE from_memory_id=? AND to_memory_id=? AND relation='supersedes'", (current["id"], old["id"])).fetchone()
    assert edge


def test_supersession_is_atomic_and_raw_edge_retires_target(client: TestClient, admin):
    _, headers = admin
    old = client.post("/api/v1/projects/default/memories", headers=headers, json={
        "kind": "decision", "title": "Old topology", "body": "Separate containers",
        "status": "confirmed", "confidence": 1,
    }).json()
    failed = client.post(f"/api/v1/projects/default/memories/{old['id']}/supersede", headers=headers, json={
        "kind": "decision", "title": "Ghost replacement", "body": "Must roll back",
        "status": "confirmed", "confidence": 1, "expected_version": old["version"] + 1,
        "reason": "stale writer",
    })
    assert failed.status_code == 409
    assert not any(item["title"] == "Ghost replacement" for item in client.get("/api/v1/projects/default/memories", headers=headers).json())

    replacement = client.post("/api/v1/projects/default/memories", headers=headers, json={
        "kind": "decision", "title": "Current topology", "body": "Shared structure",
        "status": "confirmed", "confidence": 1,
    }).json()
    edge = client.post("/api/v1/projects/default/memory-edges", headers=headers, json={
        "from_memory_id": replacement["id"], "to_memory_id": old["id"], "relation": "supersedes",
    })
    assert edge.status_code == 201
    assert client.get(f"/api/v1/projects/default/memories/{old['id']}", headers=headers).json()["status"] == "superseded"


def test_subject_key_separates_current_truth_from_hypotheses_and_history(client: TestClient, admin):
    _, headers = admin
    subject_key = "architecture.shop_topology"
    old = client.post("/api/v1/projects/default/memories", headers=headers, json={
        "kind": "decision", "title": "Dedicated shop containers", "body": "One container per shop.",
        "status": "confirmed", "confidence": 1, "subject_key": subject_key,
    }).json()

    duplicate = client.post("/api/v1/projects/default/memories", headers=headers, json={
        "kind": "decision", "title": "Shared topology", "body": "All shops use shared services.",
        "status": "confirmed", "confidence": 1, "subject_key": subject_key,
    })
    assert duplicate.status_code == 409
    assert "memory_supersede" in duplicate.json()["detail"]

    generic_rewrite = client.patch(f"/api/v1/projects/default/memories/{old['id']}", headers=headers, json={
        "body": "Silently rewrite the accepted architecture.", "expected_version": old["version"],
    })
    assert generic_rewrite.status_code == 409
    assert "memory_supersede" in generic_rewrite.json()["detail"]

    hypothesis = client.post("/api/v1/projects/default/memories", headers=headers, json={
        "kind": "note", "title": "Topology hypothesis", "body": "Evaluate a regional split.",
        "status": "unverified", "subject_key": subject_key,
    })
    assert hypothesis.status_code == 201

    replacement = client.post(f"/api/v1/projects/default/memories/{old['id']}/supersede", headers=headers, json={
        "kind": "decision", "title": "Shared shop topology", "body": "Shops use one shared structure.",
        "status": "confirmed", "confidence": 1, "reason": "Architecture was consolidated.",
        "expected_version": old["version"],
    })
    assert replacement.status_code == 201
    current = replacement.json()
    assert current["subject_key"] == subject_key
    assert client.get(f"/api/v1/projects/default/memories/{old['id']}", headers=headers).json()["status"] == "superseded"

    recalled = client.get("/api/v1/projects/default/memories/search?q=shop+topology", headers=headers).json()
    assert {item["id"] for item in recalled} == {current["id"], hypothesis.json()["id"]}

    revisions = client.get(f"/api/v1/projects/default/memories/{current['id']}/revisions", headers=headers).json()
    assert revisions[0]["subject_key"] == subject_key


def test_subject_suggestions_are_explainable_and_non_mutating(client: TestClient, admin):
    _, headers = admin
    current = client.post("/api/v1/projects/default/memories", headers=headers, json={
        "kind": "decision", "title": "Shared shop topology", "body": "All shops use shared services.",
        "status": "confirmed", "subject_key": "architecture.shop_topology",
    }).json()
    response = client.post("/api/v1/projects/default/memories/subject-suggestions?limit=3", headers=headers, json={
        "kind": "decision", "title": "Change shop topology", "body": "Update shared services for shops.",
        "tags": ["architecture"],
    })
    assert response.status_code == 200
    result = response.json()
    assert result["authoritative"] is False
    assert result["candidates"][0]["subject_key"] == "architecture.shop_topology"
    assert result["candidates"][0]["memory_id"] == current["id"]
    assert client.get(f"/api/v1/projects/default/memories/{current['id']}", headers=headers).json()["version"] == current["version"]


def test_resource_freshness_schedule_marks_linked_knowledge_unverified(client: TestClient, admin):
    _, headers = admin
    locator = "repo:docs/architecture.md"
    resource = client.post("/api/v1/projects/default/resources", headers=headers, json={
        "kind": "document", "title": "Architecture", "locator": locator,
        "l0_abstract": "Canonical architecture", "fingerprint": "a" * 64,
        "metadata": {"freshness_interval_hours": 24},
    }).json()
    memory = client.post("/api/v1/projects/default/memories", headers=headers, json={
        "kind": "decision", "title": "Topology", "body": "Shared topology", "status": "confirmed",
        "source_ref": locator, "subject_key": "architecture.topology",
    }).json()
    due = client.get("/api/v1/projects/default/resources/freshness/due", headers=headers).json()
    assert resource["id"] in {item["id"] for item in due}
    observed = client.post(f"/api/v1/projects/default/resources/{resource['id']}/freshness", headers=headers, json={
        "fingerprint": "b" * 64, "expected_version": resource["version"], "check_interval_hours": 24,
    })
    assert observed.status_code == 200
    changed = observed.json()
    assert changed["status"] == "stale"
    assert changed["metadata"]["freshness_next_check_at"]
    assert client.get(f"/api/v1/projects/default/memories/{memory['id']}", headers=headers).json()["status"] == "unverified"
    assert resource["id"] not in {item["id"] for item in client.get("/api/v1/projects/default/resources/freshness/due", headers=headers).json()}


def test_attention_inbox_projects_existing_state_without_duplication(client: TestClient, admin):
    bootstrap, headers = admin
    quick = client.post("/api/v1/projects/default/tasks", headers=headers, json={
        "title": "Разобрать завтра", "status": "backlog", "priority": 4, "labels": ["quick-note"],
    }).json()
    assigned = client.post("/api/v1/projects/default/tasks", headers=headers, json={
        "title": "Назначенная работа", "status": "in_progress", "assignee_ref": bootstrap["user_id"], "next_step": "Продолжить",
    }).json()
    unverified = client.post("/api/v1/projects/default/memories", headers=headers, json={
        "title": "Нужно проверить", "body": "Временное утверждение", "status": "unverified",
    }).json()
    request = client.post("/api/v1/projects/default/requests", headers=headers, json={
        "request_type": "question", "to_principal": bootstrap["user_id"], "subject": "Нужен ответ", "blocking": False,
    }).json()

    response = client.get("/api/v1/projects/default/attention?limit=20", headers=headers)
    assert response.status_code == 200
    inbox = response.json()
    assert quick["id"] in {item["id"] for item in inbox["sections"]["quick_notes"]}
    assert assigned["id"] in {item["id"] for item in inbox["sections"]["assigned_tasks"]}
    assert unverified["id"] in {item["id"] for item in inbox["sections"]["knowledge_review"]}
    assert request["id"] in {item["id"] for item in inbox["sections"]["incoming_requests"]}
    assert assigned["id"] in {item["id"] for item in inbox["work_log"]["doing"]}
    assert inbox["count"] == sum(len(items) for items in inbox["sections"].values())

    limited = client.post("/api/v1/auth/tokens", headers=headers, json={
        "project": "default", "name": "tasks-only", "scopes": ["tasks:read"],
    }).json()
    assert client.get("/api/v1/projects/default/attention", headers={"Authorization": f"Bearer {limited['token']}"}).status_code == 403
    assert client.get("/api/v1/projects/other/attention", headers=headers).status_code == 404


def test_task_lifecycle_and_append_only_events(client: TestClient, admin):
    _, headers = admin
    created = client.post(
        "/api/v1/projects/default/tasks",
        headers=headers,
        json={"title": "Собрать API", "status": "backlog", "priority": 4, "next_step": "Написать маршруты"},
    )
    assert created.status_code == 201
    task = created.json()
    assert task["key"] == "TASK-1"
    updated = client.patch(
        "/api/v1/projects/default/tasks/TASK-1",
        headers=headers,
        json={"status": "in_progress", "progress_summary": "Схема готова", "next_step": "Запустить тесты"},
    )
    assert updated.status_code == 200
    assert updated.json()["status"] == "in_progress"
    events = client.get(f"/api/v1/projects/default/tasks/{task['id']}/events", headers=headers)
    assert [event["event_type"] for event in events.json()] == ["created", "updated"]


def test_project_ownership_guard_returns_not_found(client: TestClient, admin):
    _, headers = admin
    assert client.get("/api/v1/projects/not-mine/tasks", headers=headers).status_code == 404


def test_human_card_labels_and_checklist_round_trip(client: TestClient, admin):
    _, headers = admin
    related = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Связанная карточка"}).json()
    duplicate = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Исходный дефект"}).json()
    resource = client.post("/api/v1/projects/default/resources", headers=headers, json={
        "kind": "artifact", "title": "Макет", "locator": "repo:docs/card-mockup.md", "l0_abstract": "Проверенный макет карточки",
    }).json()
    created = client.post(
        "/api/v1/projects/default/tasks",
        headers=headers,
        json={"title": "Управляемая карточка", "labels": ["frontend", "ux"], "checklist": [{"text": "Собрать путь"}, {"text": "Проверить", "done": True}],
              "properties": [{"name": "Клиент", "value": "Команда A"}, {"name": "Оценка", "value": 3}],
              "related_tasks": [related["key"]], "duplicate_of": duplicate["key"], "resource_ids": [resource["id"]]},
    )
    assert created.status_code == 201
    assert created.json()["labels"] == ["frontend", "ux"]
    assert created.json()["checklist"] == [{"text": "Собрать путь", "done": False}, {"text": "Проверить", "done": True}]
    assert created.json()["properties"] == [{"name": "Клиент", "value": "Команда A"}, {"name": "Оценка", "value": 3.0}]
    assert created.json()["related_items"][0]["key"] == related["key"]
    assert created.json()["duplicate_of"]["key"] == duplicate["key"]
    assert created.json()["attachments"][0]["locator"] == "repo:docs/card-mockup.md"
    updated = client.patch(
        f"/api/v1/projects/default/tasks/{created.json()['key']}",
        headers=headers,
        json={"labels": ["release"], "checklist": [{"text": "Собрать путь", "done": True}], "properties": [{"name": "Готово", "value": True}], "related_tasks": [], "duplicate_of": None, "resource_ids": [], "expected_version": created.json()["version"]},
    )
    assert updated.status_code == 200
    assert updated.json()["labels"] == ["release"]
    assert updated.json()["checklist"] == [{"text": "Собрать путь", "done": True}]
    assert updated.json()["properties"] == [{"name": "Готово", "value": True}]
    assert updated.json()["related_items"] == [] and updated.json()["duplicate_of"] is None and updated.json()["attachments"] == []


def test_work_item_hierarchy_and_append_only_activity(client: TestClient, admin):
    _, headers = admin
    epic = client.post(
        "/api/v1/projects/default/tasks", headers=headers,
        json={"title": "V1", "type": "epic", "acceptance_criteria": ["handoff works"]},
    )
    assert epic.status_code == 201
    task = client.post(
        "/api/v1/projects/default/tasks", headers=headers,
        json={"title": "Activity stream", "type": "task", "parent": epic.json()["key"], "dependencies": [], "status": "in_progress"},
    )
    assert task.status_code == 201
    assert task.json()["parent_id"] == epic.json()["id"]
    assert epic.json()["acceptance_criteria"] == ["handoff works"]
    activity = client.post(
        "/api/v1/projects/default/activities", headers=headers,
        json={"object_type": "work_item", "object_ref": task.json()["key"], "event_type": "progress", "body": "Schema implemented", "metadata": {"percent": 50}},
    )
    assert activity.status_code == 201
    assert activity.json()["payload"]["metadata"] == {"percent": 50}
    stream = client.get(
        "/api/v1/projects/default/activities", headers=headers,
        params={"object_type": "work_item", "object_ref": task.json()["key"]},
    )
    assert stream.status_code == 200
    assert [row["event_type"] for row in stream.json()][:2] == ["progress", "task.created"]
    assert client.patch(
        f"/api/v1/projects/default/tasks/{task.json()['key']}", headers=headers,
        json={"parent": task.json()["key"]},
    ).status_code == 422
    detached = client.patch(
        f"/api/v1/projects/default/tasks/{task.json()['key']}", headers=headers,
        json={"parent": None},
    )
    assert detached.status_code == 200
    assert detached.json()["parent_id"] is None


def test_work_item_assignment_dependency_projection_and_closeout(client: TestClient, admin):
    _, headers = admin
    direct_done = client.post(
        "/api/v1/projects/default/tasks", headers=headers,
        json={"title": "Missing artifact", "status": "done"},
    )
    assert direct_done.status_code == 422
    assert "closeout" in direct_done.json()["detail"]
    prerequisite = client.post(
        "/api/v1/projects/default/tasks", headers=headers,
        json={"title": "Prepare schema", "status": "in_progress"},
    ).json()
    item = client.post(
        "/api/v1/projects/default/tasks", headers=headers,
        json={
            "title": "Ship closeout", "status": "in_progress",
            "assignee_ref": "agent:codex-test", "watchers": ["user:owner", "user:owner"],
            "due_at": "2026-09-10T12:00:00+03:00", "dependencies": [prerequisite["key"]],
        },
    )
    assert item.status_code == 201
    body = item.json()
    assert body["started_at"]
    assert body["due_at"] == "2026-09-10T09:00:00Z"
    assert body["watchers"] == ["user:owner"]
    assert body["dependency_items"][0]["key"] == prerequisite["key"]
    assert body["blocked_by_dependencies"] is True
    bypass = client.patch(
        f"/api/v1/projects/default/tasks/{body['key']}", headers=headers,
        json={"status": "done", "result_summary": "unstructured"},
    )
    assert bypass.status_code == 422
    assert "closeout" in bypass.json()["detail"]
    assigned = client.get(
        "/api/v1/projects/default/tasks", headers=headers,
        params={"assignee_ref": "agent:codex-test"},
    )
    assert [row["id"] for row in assigned.json()] == [body["id"]]
    closed = client.post(
        f"/api/v1/projects/default/tasks/{body['key']}/closeout", headers=headers,
        json={
            "intent": "Provide durable task outcomes", "result": "Closeout API works",
            "went_well": ["The outcome is bounded and attributable"],
            "problems": ["Legacy task projection"],
            "decisions": [{"summary": "Keep TASK-N compatibility"}],
            "artifacts": [{"ref": "repo:docs/context-packet.md"}],
            "proposed_lessons": ["Closeout lessons require review"],
            "next_actions": ["Add review workflow"], "expected_version": body["version"],
        },
    )
    assert closed.status_code == 200
    assert closed.json()["work_item"]["status"] == "done"
    assert closed.json()["work_item"]["completed_at"]
    assert closed.json()["work_item"]["result_summary"] == "Closeout API works"
    assert closed.json()["work_item"]["next_step"] == ""
    assert closed.json()["closeout"]["went_well"] == ["The outcome is bounded and attributable"]
    assert closed.json()["lessons_published"] is False
    assert len(closed.json()["lesson_proposals"]) == 1
    proposal_id = closed.json()["lesson_proposals"][0]["id"]
    activity = client.get(
        "/api/v1/projects/default/activities", headers=headers,
        params={"object_type": "work_item", "object_ref": body["key"]},
    ).json()
    assert activity[0]["event_type"] == "work_item.closeout"
    assert activity[0]["payload"]["proposed_lessons"] == ["Closeout lessons require review"]
    workflow = client.get(
        f"/api/v1/projects/default/tasks/{body['key']}/workflow", headers=headers,
    ).json()
    assert workflow["closeout"]["payload"]["went_well"] == ["The outcome is bounded and attributable"]
    stale = client.post(
        f"/api/v1/projects/default/tasks/{body['key']}/closeout", headers=headers,
        json={"intent": "again", "result": "again", "expected_version": body["version"]},
    )
    assert stale.status_code == 409
    pending = client.get("/api/v1/projects/default/lesson-proposals", headers=headers)
    assert [row["id"] for row in pending.json()] == [proposal_id]
    reviewed = client.post(
        f"/api/v1/projects/default/lesson-proposals/{proposal_id}/review", headers=headers,
        json={"decision": "accept", "title": "Reviewed closeout lesson", "review_note": "Reusable and independently reviewed"},
    )
    assert reviewed.status_code == 200
    assert reviewed.json()["status"] == "accepted"
    assert reviewed.json()["published_memory"]["kind"] == "lesson"
    assert reviewed.json()["published_memory"]["body"] == "Closeout lessons require review"
    assert reviewed.json()["published_memory"]["source_ref"].startswith("activity:")
    assert client.get("/api/v1/projects/default/lesson-proposals", headers=headers).json() == []
    duplicate_review = client.post(
        f"/api/v1/projects/default/lesson-proposals/{proposal_id}/review", headers=headers,
        json={"decision": "reject"},
    )
    assert duplicate_review.status_code == 409


def test_closeout_resolves_typed_resource_artifact_and_rejects_foreign_or_secret_locator(client: TestClient, admin):
    _, headers = admin
    resource = client.post("/api/v1/projects/default/resources", headers=headers, json={
        "kind": "artifact", "title": "Release report", "locator": "reports/release.md", "l0_abstract": "Verified release evidence",
    }).json()
    assert resource["locator"] == "repo:reports/release.md"
    task = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Typed artifact", "status": "in_progress"}).json()
    closed = client.post(f"/api/v1/projects/default/tasks/{task['key']}/closeout", headers=headers, json={
        "intent": "Pin an artifact", "result": "Pinned", "artifacts": [
            {"resource_id": resource["id"], "role": "canonical_project_state"},
            {"locator": "repo:app/business/CURRENT_STATE.json", "role": "fresh_business_snapshot"},
        ],
    })
    assert closed.status_code == 200
    artifact = closed.json()["closeout"]["artifacts"][0]
    assert artifact == {"resource_id": resource["id"], "resource_version": 1, "kind": "artifact", "title": "Release report", "role": "canonical_project_state", "locator": "repo:reports/release.md"}
    assert closed.json()["closeout"]["artifacts"][1] == {"ref": "repo:app/business/CURRENT_STATE.json", "role": "fresh_business_snapshot", "title": None}

    assert client.post("/api/v1/projects/default/resources", headers=headers, json={
        "kind": "url", "title": "Unsafe", "locator": "https://example.test/report?token=secret", "l0_abstract": "Unsafe",
    }).status_code == 422


def test_work_item_revisions_diff_restore_project_history_and_milestone(client: TestClient, admin):
    _, headers = admin
    item = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Version one", "description": "Original", "status": "ready"}).json()
    changed = client.patch(
        f"/api/v1/projects/default/tasks/{item['key']}", headers=headers,
        json={"title": "Version two", "description": "Changed", "change_reason": "Clarified scope", "expected_version": item["version"]},
    ).json()
    revisions = client.get(f"/api/v1/projects/default/tasks/{item['key']}/revisions", headers=headers).json()
    assert [row["revision"] for row in revisions] == [2, 1]
    assert revisions[0]["change_reason"] == "Clarified scope"
    assert {row["field"] for row in revisions[0]["diff_from_previous"]} >= {"title", "description"}
    selected_diff = client.get(
        f"/api/v1/projects/default/tasks/{item['key']}/revisions/diff", headers=headers,
        params={"from_revision": 1, "to_revision": 2},
    ).json()
    assert {row["field"] for row in selected_diff["changes"]} >= {"title", "description"}
    restored = client.post(
        f"/api/v1/projects/default/tasks/{item['key']}/revisions/restore", headers=headers,
        json={"revision": 1, "reason": "Return to accepted wording", "expected_version": changed["version"]},
    )
    assert restored.status_code == 200
    assert restored.json()["title"] == "Version one"
    after = client.get(f"/api/v1/projects/default/tasks/{item['key']}/revisions", headers=headers).json()
    assert [row["revision"] for row in after] == [3, 2, 1]
    assert after[0]["change_type"] == "restored_from_1"

    project_before = client.get("/api/v1/projects/default/revisions", headers=headers).json()
    updated = client.patch("/api/v1/projects/default", headers=headers, json={"instructions": "Versioned policy", "change_reason": "Make policy explicit"})
    assert updated.status_code == 200
    project_after = client.get("/api/v1/projects/default/revisions", headers=headers).json()
    assert len(project_after) == len(project_before) + 1
    assert project_after[0]["change_reason"] == "Make policy explicit"
    assert project_after[0]["diff_from_previous"][0]["field"] == "instructions"
    project_restored = client.post(
        "/api/v1/projects/default/revisions/restore", headers=headers,
        json={"revision": project_before[0]["revision"], "reason": "Restore prior policy", "expected_version": updated.json()["version"]},
    )
    assert project_restored.status_code == 200
    assert project_restored.json()["instructions"] == project_before[0]["snapshot"]["instructions"]

    milestone = client.post("/api/v1/projects/default/milestones", headers=headers, json={"title": "V1 accepted", "description": "Named state"})
    assert milestone.status_code == 201
    assert milestone.json()["manifest"]["work_items"][0]["revision"] == 3
    assert milestone.json()["manifest"]["project_revision_id"]
    assert milestone.json()["manifest"]["work_items"][0]["revision_id"]
    assert client.get("/api/v1/projects/default/milestones", headers=headers).json()[0]["id"] == milestone.json()["id"]

    client.post("/api/v1/projects", headers=headers, json={"slug": "version-other", "name": "Other"})
    other = client.post("/api/v1/projects/version-other/tasks", headers=headers, json={"title": "Foreign"}).json()
    assert client.get(f"/api/v1/projects/default/tasks/{other['id']}/revisions", headers=headers).status_code == 404


def test_opaque_cursor_pages_revisions_and_activity_without_duplicates(client: TestClient, admin):
    _, headers = admin
    item = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Cursor history", "status": "in_progress"}).json()
    for ordinal in range(4):
        item = client.patch(f"/api/v1/projects/default/tasks/{item['key']}", headers=headers, json={"progress_summary": f"step {ordinal}", "expected_version": item["version"]}).json()
        assert client.post("/api/v1/projects/default/activities", headers=headers, json={"object_type": "work_item", "object_ref": item["key"], "event_type": "progress", "body": f"event {ordinal}"}).status_code == 201

    first = client.get(f"/api/v1/projects/default/tasks/{item['key']}/revisions/page", headers=headers, params={"limit": 2}).json()
    second = client.get(f"/api/v1/projects/default/tasks/{item['key']}/revisions/page", headers=headers, params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert len(first["items"]) == len(second["items"]) == 2
    assert {row["id"] for row in first["items"]}.isdisjoint({row["id"] for row in second["items"]})
    assert client.get(f"/api/v1/projects/default/tasks/{item['key']}/revisions/page", headers=headers, params={"cursor": first["next_cursor"] + "x"}).status_code == 422

    activity_first = client.get("/api/v1/projects/default/activities/page", headers=headers, params={"object_type": "work_item", "object_ref": item["key"], "limit": 2}).json()
    activity_second = client.get("/api/v1/projects/default/activities/page", headers=headers, params={"object_type": "work_item", "object_ref": item["key"], "limit": 2, "cursor": activity_first["next_cursor"]}).json()
    assert {row["id"] for row in activity_first["items"]}.isdisjoint({row["id"] for row in activity_second["items"]})


def test_run_checkpoint_context_packet_and_lineage_are_project_bound(client: TestClient, admin):
    _, headers = admin
    task = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Packet focus", "status": "in_progress", "next_step": "Create checkpoint"}).json()
    client.post("/api/v1/projects/default/memories", headers=headers, json={"title": "Packet decision", "body": "Use structured checkpoints", "kind": "decision", "status": "confirmed"})
    run = client.post("/api/v1/projects/default/runs", headers=headers, json={"task": task["key"], "harness": "codex", "metadata": {"model": "test"}})
    assert run.status_code == 201
    outsider = client.post("/api/v1/auth/tokens", headers=headers, json={"name": "other-runner", "project": "default", "subject_ref": "agent:other-runner", "scopes": ["tasks:read", "tasks:write"]}).json()
    outsider_headers = {"Authorization": f"Bearer {outsider['token']}"}
    assert client.post("/api/v1/projects/default/checkpoints", headers=outsider_headers, json={"run_id": run.json()["id"], "sequence": 1, "current_goal": "Hijack", "next_action": "Denied"}).status_code == 403
    assert client.patch(f"/api/v1/projects/default/runs/{run.json()['id']}", headers=outsider_headers, json={"status": "completed"}).status_code == 403
    checkpoint = client.post(
        "/api/v1/projects/default/checkpoints",
        headers=headers,
        json={"run_id": run.json()["id"], "task": task["key"], "sequence": 1, "trigger": "context_threshold", "context_usage": {"ratio": 0.6}, "current_goal": "Finish packet", "next_action": "Read it", "constraints": ["no transcript"], "errors_and_fixes": [{"error": "none", "fix": "none"}]},
    )
    assert checkpoint.status_code == 201
    assert checkpoint.json()["context_usage"] == {"ratio": 0.6}
    duplicate = client.post("/api/v1/projects/default/checkpoints", headers=headers, json={"run_id": run.json()["id"], "sequence": 1, "current_goal": "Duplicate", "next_action": "Denied"})
    assert duplicate.status_code == 409
    packet = client.post("/api/v1/projects/default/context-packet", headers=headers, json={"query": "structured checkpoints", "focus_task": task["key"], "run_id": run.json()["id"], "memory_limit": 3, "task_limit": 3, "activity_limit": 5})
    assert packet.status_code == 200
    body = packet.json()
    assert body["active_work"]["focus"]["id"] == task["id"]
    assert body["latest_checkpoint"]["id"] == checkpoint.json()["id"]
    assert body["recent_decisions"][0]["title"] == "Packet decision"
    assert body["lineage"]["captured_context_is_independent_evidence"] is False
    with client.app.state.store.db.connect() as connection:
        assert connection.execute("SELECT 1 FROM context_retrievals WHERE id=?", (body["packet_id"],)).fetchone()
        assert connection.execute("SELECT 1 FROM context_retrieval_items WHERE retrieval_id=?", (body["packet_id"],)).fetchone()
    finished = client.patch(f"/api/v1/projects/default/runs/{run.json()['id']}", headers=headers, json={"status": "completed"})
    assert finished.status_code == 200
    assert finished.json()["finished_at"]


def test_project_bound_token_cannot_cross_project(client: TestClient, admin):
    _, headers = admin
    other = client.post("/api/v1/projects", headers=headers, json={"slug": "other", "name": "Other"})
    assert other.status_code == 201
    issued = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"name": "node-01", "scopes": ["memory:read", "tasks:read"], "project": "default", "subject_ref": "node:wb-node-01/agent:codex"},
    )
    assert issued.status_code == 201
    bound = {"Authorization": f"Bearer {issued.json()['token']}"}
    projects = client.get("/api/v1/projects", headers=bound).json()
    assert [project["slug"] for project in projects] == ["default"]
    assert client.get("/api/v1/projects/other/tasks", headers=bound).status_code == 404
    identity = client.get("/api/v1/auth/me", headers=bound).json()
    assert identity["project_slug"] == "default"
    assert identity["subject_ref"] == "node:wb-node-01/agent:codex"


def test_unbound_non_admin_token_is_rejected(client: TestClient, admin):
    _, headers = admin
    response = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"name": "unsafe", "scopes": ["memory:read"]},
    )
    assert response.status_code == 422


def test_service_prefix_is_rendered_for_browser_assets(tmp_path: Path):
    app = create_app(Settings(database_path=tmp_path / "prefix.db", base_path="/services/codex-memory-hub"))
    with TestClient(app, root_path="/services/codex-memory-hub") as prefixed:
        response = prefixed.get("/")
    assert response.status_code == 200
    assert 'content="/services/codex-memory-hub"' in response.text
    assert 'href="/services/codex-memory-hub/static/styles.css"' in response.text


def test_browser_and_api_security_headers(client: TestClient):
    page = client.get("/")
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert "style-src 'self' 'unsafe-inline'" in page.headers["content-security-policy"]
    assert "Continuara" in page.text
    assert 'data-view="workspace"' in page.text
    assert 'id="overview-task-list"' in page.text
    assert 'data-overview-task' in client.get("/static/app.js").text
    assert 'id="people"' in page.text
    assert 'id="teams"' in page.text
    assert 'id="grants"' in page.text
    assert 'id="agents"' in page.text
    assert 'id="header-new-workspace"' not in page.text
    assert 'data-account-target="profile"' in page.text
    assert 'id="enable-agentation"' not in page.text
    assert 'class="panel security-section"' in page.text
    script = client.get("/static/app.js").text
    assert "data-continuara-agentation" in script
    assert "function finishBoot() { document.documentElement.classList.remove('app-booting'); enableAnnotationMode(); }" in script


def test_application_deep_links_serve_shell_without_capturing_api(client: TestClient):
    for path in ("/app", "/app/connect", "/app/account/profile", "/app/account/security", "/app/workspaces/example", "/projects/default/overview", "/projects/default/context", "/projects/default/work/TASK-1", "/invite/example"):
        response = client.get(path)
        assert response.status_code == 200
        assert 'id="app"' in response.text
        assert "Continuara" in response.text
    assert client.get("/api/v1/projects/not-a-project/tasks").status_code == 401
    script = client.get("/static/app.js").text
    for contract in ("parseRoute", "routeFor", "pushState", "popstate", "/projects/${encodeURIComponent(project)}/work"):
        assert contract in script
    for contract in ("parts[1] === 'workspaces'", "/app/workspaces/${encodeURIComponent(currentWorkspaceSlug)}", "accountSection: 'workspace'"):
        assert contract in script
    page = client.get("/").text
    for marker in ('data-account-panel="profile"', 'id="profile-name"', 'data-account-panel="workspace"', 'id="workspace-detail-projects"'):
        assert marker in page
    assert "continuara_pending_invite_id" in script


def test_team_grant_allows_shared_project_but_denies_other_project(client: TestClient, admin):
    bootstrap, headers = admin
    organization_id = bootstrap["organization_id"]
    bob = client.post(
        f"/api/v1/organizations/{organization_id}/users",
        headers=headers,
        json={"name": "Bob", "role": "member"},
    )
    assert bob.status_code == 201
    team = client.post(
        f"/api/v1/organizations/{organization_id}/teams",
        headers=headers,
        json={"slug": "backend", "name": "Backend"},
    )
    assert team.status_code == 201
    member = client.post(
        f"/api/v1/teams/{team.json()['id']}/members",
        headers=headers,
        json={"user_id": bob.json()["id"], "role": "member"},
    )
    assert member.status_code == 201
    assert any(item["id"] == bob.json()["id"] for item in client.get(f"/api/v1/organizations/{organization_id}/users", headers=headers).json())
    assert any(item["id"] == bob.json()["id"] for item in client.get(f"/api/v1/teams/{team.json()['id']}/members", headers=headers).json())
    grant = client.post(
        "/api/v1/projects/default/grants",
        headers=headers,
        json={"team_id": team.json()["id"], "role": "editor"},
    )
    assert grant.status_code == 201
    other = client.post("/api/v1/projects", headers=headers, json={"slug": "private", "name": "Private"})
    assert other.status_code == 201
    issued = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={
            "user_id": bob.json()["id"],
            "name": "bob-codex",
            "project": "default",
            "subject_ref": "device:bob/harness:codex",
            "scopes": ["memory:read", "memory:write", "tasks:read", "tasks:write"],
        },
    )
    assert issued.status_code == 201
    bob_headers = {"Authorization": f"Bearer {issued.json()['token']}"}
    assert [item["slug"] for item in client.get("/api/v1/projects", headers=bob_headers).json()] == ["default"]
    assert client.post("/api/v1/projects/default/tasks", headers=bob_headers, json={"title": "Shared work"}).status_code == 201
    assert client.get("/api/v1/projects/private/tasks", headers=bob_headers).status_code == 404
    grants = client.get("/api/v1/projects/default/grants", headers=headers).json()
    assert any(item["team_id"] == team.json()["id"] and item["role"] == "editor" for item in grants)
    revoked_grant = client.delete(f"/api/v1/projects/default/grants/team/{team.json()['id']}", headers=headers)
    assert revoked_grant.status_code == 204
    assert client.get("/api/v1/projects/default/tasks", headers=bob_headers).status_code == 404
    assert client.post(
        "/api/v1/projects/default/grants",
        headers=headers,
        json={"team_id": team.json()["id"], "role": "editor"},
    ).status_code == 201
    assert client.get("/api/v1/projects/default/tasks", headers=bob_headers).status_code == 200
    assert client.post(
        "/api/v1/projects/default/grants",
        headers=headers,
        json={"user_id": bob.json()["id"], "role": "auditor"},
    ).status_code == 201
    assert client.get("/api/v1/projects/default/audit", headers=bob_headers).status_code == 200
    assert client.post("/api/v1/projects/default/tasks", headers=bob_headers, json={"title": "Union of roles"}).status_code == 201
    assert any(row["id"] == issued.json()["id"] for row in client.get("/api/v1/auth/tokens", headers=headers).json())
    assert client.delete(f"/api/v1/auth/tokens/{issued.json()['id']}", headers=headers).status_code == 204
    assert client.get("/api/v1/projects", headers=bob_headers).status_code == 401


def test_viewer_role_denies_write_even_when_token_has_write_scope(client: TestClient, admin):
    bootstrap, headers = admin
    organization_id = bootstrap["organization_id"]
    viewer = client.post(
        f"/api/v1/organizations/{organization_id}/users",
        headers=headers,
        json={"name": "Viewer", "role": "member"},
    ).json()
    grant = client.post(
        "/api/v1/projects/default/grants",
        headers=headers,
        json={"user_id": viewer["id"], "role": "viewer"},
    )
    assert grant.status_code == 201
    issued = client.post(
        "/api/v1/auth/tokens",
        headers=headers,
        json={"user_id": viewer["id"], "name": "viewer-agent", "project": "default", "scopes": ["memory:read", "memory:write", "tasks:read", "tasks:write"]},
    ).json()
    viewer_headers = {"Authorization": f"Bearer {issued['token']}"}
    assert client.get("/api/v1/projects/default/tasks", headers=viewer_headers).status_code == 200
    assert client.post("/api/v1/projects/default/tasks", headers=viewer_headers, json={"title": "Denied"}).status_code == 404
    existing = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Protected from viewer"}).json()
    assert client.post(
        f"/api/v1/projects/default/trash/work_item/{existing['key']}",
        headers=viewer_headers,
        json={"reason": "Not allowed"},
    ).status_code == 404


def test_task_optimistic_concurrency_rejects_stale_update(client: TestClient, admin):
    _, headers = admin
    task = client.post("/api/v1/projects/default/tasks", headers=headers, json={"title": "Versioned"}).json()
    first = client.patch(
        "/api/v1/projects/default/tasks/TASK-1",
        headers=headers,
        json={"progress_summary": "first", "expected_version": task["version"]},
    )
    assert first.status_code == 200
    assert first.json()["version"] == task["version"] + 1
    stale = client.patch(
        "/api/v1/projects/default/tasks/TASK-1",
        headers=headers,
        json={"progress_summary": "stale", "expected_version": task["version"]},
    )
    assert stale.status_code == 409


def test_task_create_idempotency_replays_once_and_rejects_changed_payload(client: TestClient, admin):
    _, headers = admin
    keyed = {**headers, "Idempotency-Key": "retry-task-0001"}
    responses = [client.post("/api/v1/projects/default/tasks", headers=keyed, json={"title": "Created once"}) for _ in range(20)]
    assert all(response.status_code == 201 for response in responses)
    assert len({response.json()["id"] for response in responses}) == 1
    tasks = client.get("/api/v1/projects/default/tasks", headers=headers).json()
    assert [item["title"] for item in tasks].count("Created once") == 1
    events = client.get("/api/v1/projects/default/tasks/TASK-1/events", headers=headers).json()
    assert [event["event_type"] for event in events].count("created") == 1
    conflict = client.post("/api/v1/projects/default/tasks", headers=keyed, json={"title": "Different payload"})
    assert conflict.status_code == 409
    assert "different payload" in conflict.json()["detail"]


def test_idempotency_key_is_scoped_by_operation(client: TestClient, admin):
    _, headers = admin
    keyed = {**headers, "Idempotency-Key": "shared-operation-01"}
    task = client.post("/api/v1/projects/default/tasks", headers=keyed, json={"title": "Task operation"})
    memory = client.post("/api/v1/projects/default/memories", headers=keyed, json={"title": "Memory operation", "body": "Independent"})
    assert task.status_code == memory.status_code == 201
    assert task.json()["id"] != memory.json()["id"]


def test_invalid_idempotency_key_is_rejected_without_mutation(client: TestClient, admin):
    _, headers = admin
    response = client.post("/api/v1/projects/default/tasks", headers={**headers, "Idempotency-Key": "short"}, json={"title": "Never created"})
    assert response.status_code == 422
    assert client.get("/api/v1/projects/default/tasks", headers=headers).json() == []


def test_idempotency_key_is_scoped_by_project_and_credential(client: TestClient, admin):
    bootstrap, headers = admin
    assert client.post("/api/v1/projects", headers=headers, json={"slug": "other", "name": "Other"}).status_code == 201
    keyed = {**headers, "Idempotency-Key": "same-key-project-01"}
    first = client.post("/api/v1/projects/default/tasks", headers=keyed, json={"title": "Scoped"}).json()
    second = client.post("/api/v1/projects/other/tasks", headers=keyed, json={"title": "Scoped"}).json()
    assert first["id"] != second["id"]

    issued = []
    for suffix in ("a", "b"):
        response = client.post(
            "/api/v1/auth/tokens", headers=headers,
            json={"user_id": bootstrap["user_id"], "name": f"agent-{suffix}", "project": "default", "subject_ref": f"device:{suffix}/harness:codex", "scopes": ["tasks:read", "tasks:write"]},
        )
        issued.append({"Authorization": f"Bearer {response.json()['token']}", "Idempotency-Key": "same-key-agent-001"})
    by_first = client.post("/api/v1/projects/default/tasks", headers=issued[0], json={"title": "Per credential"}).json()
    by_second = client.post("/api/v1/projects/default/tasks", headers=issued[1], json={"title": "Per credential"}).json()
    assert by_first["id"] != by_second["id"]


def test_idempotency_reservation_prevents_concurrent_execution(client: TestClient, admin):
    from codex_memory_hub.store import ConflictError
    bootstrap, _ = admin
    store = client.app.state.store
    calls = 0
    lock = threading.Lock()

    def mutation():
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.1)
        return {"id": "stable-result"}

    def attempt():
        try:
            return store.idempotent_mutation(bootstrap["project_id"], "credential:one", "test.concurrent", "concurrent-key-01", {"value": 1}, mutation)
        except Exception as exc:
            return exc

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: attempt(), range(8)))
    assert calls == 1
    # A late contender may observe the completed cached result instead of a live
    # reservation. The invariant is one mutation, not one successful response.
    assert any(result == {"id": "stable-result"} for result in results)
    assert all(result == {"id": "stable-result"} or isinstance(result, ConflictError) for result in results)
    replay = store.idempotent_mutation(bootstrap["project_id"], "credential:one", "test.concurrent", "concurrent-key-01", {"value": 1}, mutation)
    assert replay == {"id": "stable-result"}
    assert calls == 1


def test_workflow_mutations_are_idempotent(client: TestClient, admin):
    _, headers = admin
    task = client.post(
        "/api/v1/projects/default/tasks", headers=headers,
        json={"title": "Retry workflow", "status": "in_progress"},
    ).json()

    activity_headers = {**headers, "Idempotency-Key": "activity-retry-001"}
    activity_body = {
        "object_type": "work_item", "object_ref": task["key"],
        "event_type": "progress", "body": "One durable progress event",
    }
    activities = [
        client.post("/api/v1/projects/default/activities", headers=activity_headers, json=activity_body)
        for _ in range(20)
    ]
    assert all(response.status_code == 201 for response in activities)
    assert len({response.json()["id"] for response in activities}) == 1
    stream = client.get(
        "/api/v1/projects/default/activities", headers=headers,
        params={"object_type": "work_item", "object_ref": task["key"]},
    ).json()
    assert [row["payload"].get("body") for row in stream].count("One durable progress event") == 1

    closeout_headers = {**headers, "Idempotency-Key": "closeout-retry-001"}
    closeout_body = {
        "intent": "Verify safe workflow retries", "result": "One closeout was committed",
        "proposed_lessons": ["Safe retries need a stable operation key"],
        "expected_version": task["version"],
    }
    closeouts = [
        client.post(f"/api/v1/projects/default/tasks/{task['key']}/closeout", headers=closeout_headers, json=closeout_body)
        for _ in range(20)
    ]
    assert all(response.status_code == 200 for response in closeouts)
    assert all(response.json() == closeouts[0].json() for response in closeouts)
    stream = client.get(
        "/api/v1/projects/default/activities", headers=headers,
        params={"object_type": "work_item", "object_ref": task["key"]},
    ).json()
    assert sum(row["event_type"] == "work_item.closeout" for row in stream) == 1
    proposals = client.get("/api/v1/projects/default/lesson-proposals", headers=headers).json()
    assert len(proposals) == 1
    changed = client.post(
        f"/api/v1/projects/default/tasks/{task['key']}/closeout",
        headers=closeout_headers,
        json={**closeout_body, "result": "Changed retry"},
    )
    assert changed.status_code == 409


def test_typed_request_coordinates_two_agents_and_resumes_task(client: TestClient, admin):
    bootstrap, headers = admin
    agent_headers = {}
    for name in ("sender", "recipient", "outsider"):
        issued = client.post(
            "/api/v1/auth/tokens", headers=headers,
            json={
                "user_id": bootstrap["user_id"], "project": "default", "name": name,
                    "subject_ref": f"agent:{name}", "scopes": ["memory:read", "tasks:read", "tasks:write"],
            },
        ).json()
        agent_headers[name] = {"Authorization": f"Bearer {issued['token']}"}
    invalid_recipient = client.post(
        "/api/v1/projects/default/requests", headers=agent_headers["sender"],
        json={"request_type": "question", "to_principal": "agent:not-in-project", "subject": "Leak"},
    )
    assert invalid_recipient.status_code == 422
    invalid_delegation = client.post(
        "/api/v1/projects/default/requests", headers=agent_headers["sender"],
        json={"request_type": "question", "to_principal": "agent:recipient", "on_behalf_of": "user:someone-else", "subject": "Forged delegation"},
    )
    assert invalid_delegation.status_code == 403
    task = client.post(
        "/api/v1/projects/default/tasks", headers=agent_headers["sender"],
        json={"title": "Need colleague input", "status": "in_progress"},
    ).json()
    request_body = {
        "request_type": "question", "to_principal": "agent:recipient", "task": task["key"],
        "subject": "Which API version is deployed?", "context": "Needed to finish migration",
        "expected_response": "Version and deployment date",
    }
    created = client.post(
        "/api/v1/projects/default/requests",
        headers={**agent_headers["sender"], "Idempotency-Key": "request-create-retry-01"}, json=request_body,
    )
    assert created.status_code == 201, created.text
    request = created.json()
    assert request["from_principal"] == "agent:sender"
    assert request["status"] == "pending"
    assert client.get(f"/api/v1/projects/default/tasks/{task['key']}", headers=agent_headers["sender"]).json()["status"] == "blocked"
    workflow = client.get(f"/api/v1/projects/default/tasks/{task['key']}/workflow", headers=agent_headers["sender"]).json()
    assert workflow["stage"] == "waiting_external"
    assert workflow["requests"][0]["id"] == request["id"]
    assert [item["id"] for item in client.get("/api/v1/projects/default/requests", headers=agent_headers["recipient"]).json()] == [request["id"]]
    packet = client.post(
        "/api/v1/projects/default/context-packet", headers=agent_headers["recipient"],
        json={"query": "current request", "focus_task": task["key"]},
    ).json()
    assert [item["id"] for item in packet["relevant_requests"]] == [request["id"]]
    assert any(reason["source_type"] == "request" for reason in packet["retrieval_reasons"])
    assert client.get("/api/v1/projects/default/requests", headers=agent_headers["outsider"]).json() == []
    forbidden = client.post(
        f"/api/v1/projects/default/requests/{request['id']}/transition", headers=agent_headers["outsider"],
        json={"action": "answer", "response": "v2"},
    )
    assert forbidden.status_code == 403
    acknowledged = client.post(
        f"/api/v1/projects/default/requests/{request['id']}/transition", headers=agent_headers["recipient"],
        json={"action": "acknowledge", "expected_version": request["version"]},
    ).json()
    answered = client.post(
        f"/api/v1/projects/default/requests/{request['id']}/transition",
        headers={**agent_headers["recipient"], "Idempotency-Key": "request-answer-retry-01"},
        json={"action": "answer", "response": "v2 deployed today", "expected_version": acknowledged["version"]},
    ).json()
    assert answered["status"] == "answered"
    resumed = client.get(f"/api/v1/projects/default/tasks/{task['key']}", headers=agent_headers["sender"]).json()
    assert resumed["status"] == "in_progress"
    assert request["id"] in resumed["next_step"]
    resolved = client.post(
        f"/api/v1/projects/default/requests/{request['id']}/transition", headers=agent_headers["sender"],
        json={"action": "resolve", "expected_version": answered["version"]},
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "resolved"
    thread = client.get(f"/api/v1/projects/default/requests/{request['id']}/thread", headers=agent_headers["sender"])
    assert thread.status_code == 200
    assert [event["event_type"] for event in thread.json()["events"]] == ["request.resolved", "request.resumed", "request.answered", "request.acknowledged", "request.waiting", "request.created"]
    assert client.get(f"/api/v1/projects/default/requests/{request['id']}/thread", headers=agent_headers["outsider"]).status_code == 403

    expiring_task = client.post(
        "/api/v1/projects/default/tasks", headers=agent_headers["sender"],
        json={"title": "Expired request fallback", "status": "in_progress"},
    ).json()
    expiring = client.post(
        "/api/v1/projects/default/requests", headers=agent_headers["sender"],
        json={
            "request_type": "action", "to_principal": "agent:recipient", "task": expiring_task["key"],
            "subject": "Temporary action", "expires_at": "2000-01-01T00:00:00Z",
        },
    ).json()
    expired_response = client.get("/api/v1/projects/default/requests", headers=agent_headers["sender"])
    assert expired_response.status_code == 200, expired_response.text
    expired = expired_response.json()
    assert next(item for item in expired if item["id"] == expiring["id"])["status"] == "expired"
    resumed_after_expiry = client.get(f"/api/v1/projects/default/tasks/{expiring_task['key']}", headers=agent_headers["sender"]).json()
    assert resumed_after_expiry["status"] == "in_progress"
    assert "expired request" in resumed_after_expiry["next_step"]


def test_memory_concurrency_and_project_audit(client: TestClient, admin):
    _, headers = admin
    memory = client.post(
        "/api/v1/projects/default/memories",
        headers=headers,
        json={"kind": "decision", "title": "Versioned", "body": "Initial"},
    ).json()
    updated = client.patch(
        f"/api/v1/projects/default/memories/{memory['id']}",
        headers=headers,
        json={"body": "Confirmed", "expected_version": memory["version"]},
    )
    assert updated.status_code == 200
    assert updated.json()["version"] == memory["version"] + 1
    stale = client.patch(
        f"/api/v1/projects/default/memories/{memory['id']}",
        headers=headers,
        json={"body": "Stale", "expected_version": memory["version"]},
    )
    assert stale.status_code == 409
    events = client.get("/api/v1/projects/default/audit", headers=headers)
    assert events.status_code == 200
    actions = {event["action"] for event in events.json()}
    assert {"memory.created", "memory.updated"} <= actions
    assert all("body" not in event["summary"] for event in events.json())


def test_append_only_knowledge_revisions_and_source_fingerprint_staleness(client: TestClient, admin):
    _, headers = admin
    locator = "repo:docs/architecture.md"
    resource = client.post(
        "/api/v1/projects/default/resources", headers=headers,
        json={"kind": "document", "title": "Architecture", "locator": locator,
              "l0_abstract": "Current architecture", "fingerprint": "a" * 64},
    ).json()
    memory = client.post(
        "/api/v1/projects/default/memories", headers=headers,
        json={"kind": "fact", "title": "Runtime", "body": "Python runtime",
              "status": "confirmed", "source_ref": locator},
    ).json()
    corrected = client.patch(
        f"/api/v1/projects/default/memories/{memory['id']}", headers=headers,
        json={"body": "Python 3.12 runtime", "expected_version": memory["version"]},
    )
    assert corrected.status_code == 200
    memory_revisions = client.get(
        f"/api/v1/projects/default/memories/{memory['id']}/revisions", headers=headers,
    ).json()
    assert [item["revision"] for item in memory_revisions] == [2, 1]
    assert memory_revisions[0]["body"] == "Python 3.12 runtime"
    assert memory_revisions[1]["body"] == "Python runtime"

    changed = client.patch(
        f"/api/v1/projects/default/resources/{resource['id']}", headers=headers,
        json={"fingerprint": "b" * 64, "status": "active", "expected_version": resource["version"]},
    )
    assert changed.status_code == 200
    assert changed.json()["status"] == "stale"
    resource_revisions = client.get(
        f"/api/v1/projects/default/resources/{resource['id']}/revisions", headers=headers,
    ).json()
    assert [item["revision"] for item in resource_revisions] == [2, 1]
    assert resource_revisions[0]["change_type"] == "fingerprint_changed"
    assert resource_revisions[1]["fingerprint"] == "a" * 64

    stale_memory = client.get(
        f"/api/v1/projects/default/memories/{memory['id']}", headers=headers,
    ).json()
    assert stale_memory["status"] == "unverified"
    stale_revisions = client.get(
        f"/api/v1/projects/default/memories/{memory['id']}/revisions", headers=headers,
    ).json()
    assert [item["revision"] for item in stale_revisions] == [3, 2, 1]
    assert stale_revisions[0]["change_type"] == "source_fingerprint_changed"
    assert stale_revisions[0]["source_resource_id"] == resource["id"]

    activity = client.get(
        "/api/v1/projects/default/activities", headers=headers,
        params={"object_type": "resource", "object_ref": resource["id"]},
    ).json()
    assert {item["event_type"] for item in activity} >= {"resource.updated", "resource.fingerprint_changed"}


def test_device_pairing_is_one_time_rotatable_and_independently_revocable(client: TestClient, admin):
    bootstrap, headers = admin
    pairing = client.post(
        "/api/v1/auth/device-pairings", headers=headers,
        json={"user_id": bootstrap["user_id"], "project": "default", "name": "test-codex",
              "harness": "codex", "subject_ref": "device:test/harness:codex",
              "scopes": ["memory:read", "tasks:read"], "ttl_minutes": 5},
    )
    assert pairing.status_code == 201
    assert pairing.json()["code"].startswith("cvp_")
    exchanged = client.post("/api/v1/auth/device-pairings/exchange", json={"code": pairing.json()["code"]})
    assert exchanged.status_code == 200
    device = exchanged.json()
    access = {"Authorization": f"Bearer {device['access_token']}"}
    assert client.get("/api/v1/projects", headers=access).status_code == 200
    assert client.post("/api/v1/auth/device-pairings/exchange", json={"code": pairing.json()["code"]}).status_code == 422

    forbidden = client.post(
        "/api/v1/auth/device-pairings", headers=headers,
        json={"project": "default", "name": "bad", "harness": "hermes", "subject_ref": "device:bad",
              "scopes": ["admin"]},
    )
    assert forbidden.status_code == 422

    rotated = client.post("/api/v1/auth/devices/refresh", json={"refresh_token": device["refresh_token"]})
    assert rotated.status_code == 200
    replacement = rotated.json()
    assert client.get("/api/v1/projects", headers=access).status_code == 401
    assert client.post("/api/v1/auth/devices/refresh", json={"refresh_token": device["refresh_token"]}).status_code == 401
    replacement_access = {"Authorization": f"Bearer {replacement['access_token']}"}
    assert client.get("/api/v1/projects", headers=replacement_access).status_code == 200
    inventory = client.get("/api/v1/projects/default/devices", headers=headers)
    assert inventory.status_code == 200
    assert inventory.json()[0]["harness"] == "codex"
    assert "refresh_hash" not in inventory.text and "access_token" not in inventory.text
    assert client.delete(f"/api/v1/projects/default/devices/{device['device_id']}", headers=headers).status_code == 204
    assert client.get("/api/v1/projects", headers=replacement_access).status_code == 401
    assert client.post("/api/v1/auth/devices/refresh", json={"refresh_token": replacement["refresh_token"]}).status_code == 401


def test_repository_aware_pairing_creates_private_project_without_renaming_default(client: TestClient):
    registered = client.post(
        "/api/v1/auth/register",
        json={"username": "repo-owner", "password": "correct horse battery staple", "display_name": "Repo Owner", "organization_name": "Repo workspace", "project_name": "My project"},
    )
    assert registered.status_code == 201
    headers = {"X-CSRF-Token": registered.json()["csrf_token"]}
    pairing = client.post(
        "/api/v1/auth/device-pairings", headers=headers,
        json={"user_id": registered.json()["user_id"], "project": "default", "name": "repo-codex",
              "harness": "codex", "subject_ref": "device:repo/harness:codex",
              "scopes": ["memory:read", "tasks:read"], "ttl_minutes": 5, "auto_discover": True},
    )
    assert pairing.status_code == 201
    exchanged = client.post(
        "/api/v1/auth/device-pairings/exchange",
        json={"code": pairing.json()["code"], "repository_name": "archivarius.online", "repository_remote": "git@example:company/archivarius.git"},
    )
    assert exchanged.status_code == 200, exchanged.text
    assert exchanged.json()["project_slug"] == "archivarius-online"
    projects = client.get('/api/v1/projects', headers=headers).json()
    assert any(p['slug'] == 'default' and p['name'] == 'My project' for p in projects)
    assert len(projects) == 2
    access = {"Authorization": f"Bearer {exchanged.json()['access_token']}"}
    visible = client.get("/api/v1/projects", headers=access)
    assert visible.status_code == 200
    assert [(item["slug"], item["name"]) for item in visible.json()] == [("archivarius-online", "archivarius.online")]

def test_device_pairing_expiry_cross_project_and_concurrent_refresh(client: TestClient, admin):
    bootstrap, headers = admin
    assert client.post("/api/v1/projects", headers=headers, json={"slug": "other-device", "name": "Other"}).status_code == 201

    expired = client.post(
        "/api/v1/auth/device-pairings", headers=headers,
        json={"project": "default", "name": "expired", "harness": "hermes",
              "subject_ref": "device:expired/harness:hermes", "scopes": ["memory:read"]},
    ).json()
    with client.app.state.store.db.connect() as connection:
        connection.execute("UPDATE device_pairings SET expires_at=? WHERE id=?", ("2000-01-01T00:00:00Z", expired["id"]))
    assert client.post("/api/v1/auth/device-pairings/exchange", json={"code": expired["code"]}).status_code == 422

    pairing = client.post(
        "/api/v1/auth/device-pairings", headers=headers,
        json={"user_id": bootstrap["user_id"], "project": "default", "name": "concurrent",
              "harness": "claude-code", "subject_ref": "device:concurrent/harness:claude-code",
              "scopes": ["memory:read", "tasks:read"]},
    ).json()
    device = client.post("/api/v1/auth/device-pairings/exchange", json={"code": pairing["code"]}).json()
    access = {"Authorization": f"Bearer {device['access_token']}"}
    assert client.get("/api/v1/projects/other-device/tasks", headers=access).status_code == 404

    def rotate():
        try:
            return "ok", client.app.state.store.refresh_device(device["refresh_token"])
        except ValueError as exc:
            return "denied", str(exc)

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: rotate(), range(2)))
    assert [kind for kind, _ in outcomes].count("ok") == 1
    assert [kind for kind, _ in outcomes].count("denied") == 1


def test_two_humans_and_two_project_bound_agents_handoff_without_chat(client: TestClient):
    alice = client.post("/api/v1/auth/register", json={"username": "journey-alice", "password": "alice correct horse battery", "display_name": "Alice", "organization_name": "Journey Org", "project_name": "Shared Journey"}).json()
    alice_csrf = {"X-CSRF-Token": alice["csrf_token"]}
    invite = client.post(f"/api/v1/organizations/{alice['organization_id']}/invites", headers=alice_csrf, json={"role": "member"}).json()
    with TestClient(client.app) as bob_client:
        bob = bob_client.post("/api/v1/auth/register", json={"username": "journey-bob", "password": "bob correct horse battery", "display_name": "Bob", "organization_name": "Bob Private Org", "project_name": "Bob Private"}).json()
        bob_csrf = {"X-CSRF-Token": bob["csrf_token"]}
        assert bob_client.post("/api/v1/invites/accept", headers=bob_csrf, json={"code": invite["code"]}).status_code == 200
        assert client.post(f"/api/v1/projects/{alice['project_id']}/grants", headers=alice_csrf, json={"user_id": bob["user_id"], "role": "project_admin"}).status_code == 201
        pairings = []
        for session, csrf, user_id, name, harness in ((client, alice_csrf, alice["user_id"], "alice", "codex"), (bob_client, bob_csrf, bob["user_id"], "bob", "hermes")):
            pairings.append(session.post("/api/v1/auth/device-pairings", headers=csrf, json={"user_id": user_id, "project": alice["project_id"], "name": f"{name}-agent", "harness": harness, "subject_ref": f"agent:journey-{name}", "scopes": ["memory:read", "memory:write", "tasks:read", "tasks:write"]}).json())
        alice_agent = client.post("/api/v1/auth/device-pairings/exchange", json={"code": pairings[0]["code"]}).json()
        bob_agent = bob_client.post("/api/v1/auth/device-pairings/exchange", json={"code": pairings[1]["code"]}).json()
        alice_headers = {"Authorization": f"Bearer {alice_agent['access_token']}"}
        bob_headers = {"Authorization": f"Bearer {bob_agent['access_token']}"}
        task = client.post(f"/api/v1/projects/{alice['project_id']}/tasks", headers=alice_headers, json={"title": "Transcript-free handoff", "description": "Continue from governed state only", "status": "in_progress", "assignee_ref": "agent:journey-bob", "next_step": "Bob validates the bounded packet"}).json()
        task = client.patch(f"/api/v1/projects/{alice['project_id']}/tasks/{task['key']}", headers=alice_headers, json={"progress_summary": "Alice completed the setup", "change_reason": "Prepare handoff", "expected_version": task["version"]}).json()
        packet = bob_client.post(f"/api/v1/projects/{alice['project_id']}/context-packet", headers=bob_headers, json={"query": "resume transcript-free handoff", "focus_task": task["key"], "max_chars": 12000}).json()
        assert packet["active_work"]["focus"]["progress_summary"] == "Alice completed the setup"
        assert packet["active_work"]["focus"]["next_step"] == "Bob validates the bounded packet"
        assert len(json.dumps(packet, ensure_ascii=False)) <= 12000
        assert bob_client.get(f"/api/v1/projects/{bob['project_id']}/tasks", headers=bob_headers).status_code == 404
        assert "admin" not in client.get("/api/v1/auth/me", headers=alice_headers).json()["scopes"]
        assert "admin" not in bob_client.get("/api/v1/auth/me", headers=bob_headers).json()["scopes"]


def test_portable_agent_workspace_todo_messages_and_cross_project_handoff(client: TestClient, admin):
    bootstrap, admin_headers = admin
    organization = bootstrap["organization_id"]
    second = client.post("/api/v1/projects", headers=admin_headers, json={"slug": "analysis", "name": "Analysis"})
    assert second.status_code == 201

    def issue(project: str, subject: str, name: str) -> dict[str, str]:
        response = client.post("/api/v1/auth/tokens", headers=admin_headers, json={
            "name": name, "project": project, "subject_ref": subject,
            "scopes": ["memory:read", "memory:write", "tasks:read", "tasks:write"],
        })
        assert response.status_code == 201, response.text
        return {"Authorization": f"Bearer {response.json()['token']}"}

    agent_a_default = issue("default", "agent:builder", "Builder")
    issue("analysis", "agent:builder", "Builder")
    agent_b_analysis = issue("analysis", "agent:analyst", "Analyst")

    profiles = client.get(f"/api/v1/organizations/{organization}/agent-profiles", headers=admin_headers)
    assert profiles.status_code == 200
    assert {item["agent_ref"] for item in profiles.json()} == {"agent:builder", "agent:analyst"}
    assert client.post(f"/api/v1/organizations/{organization}/workspace-policies", headers=admin_headers, json={
        "policy_key": "architecture.shop_topology", "title": "Shared shop topology",
        "body": "All shops use the shared runtime; separate shop containers are superseded.", "priority": 900,
    }).status_code == 201
    assert client.post(f"/api/v1/organizations/{organization}/agent-relationships", headers=admin_headers, json={
        "from_agent_ref": "agent:builder", "to_agent_ref": "agent:analyst",
        "relationship_type": "delegates_to", "working_agreement": "Send bounded analysis requests with an expected output.",
    }).status_code == 201

    for project, title in (("default", "Build shared runtime"), ("analysis", "Review shared runtime")):
        created = client.post(f"/api/v1/projects/{project}/tasks", headers=admin_headers, json={
            "title": title, "status": "ready", "assignee_ref": "agent:builder", "next_step": "Continue from current architecture",
        })
        assert created.status_code == 201

    context = client.get("/api/v1/projects/default/workspace/context", headers=agent_a_default)
    assert context.status_code == 200, context.text
    assert context.json()["agent"]["agent_ref"] == "agent:builder"
    assert {item["project_slug"] for item in context.json()["project_bindings"]} == {"default", "analysis"}
    assert context.json()["policies"][0]["policy_key"] == "architecture.shop_topology"
    assert {item["agent_ref"] for item in context.json()["directory"]} == {"agent:builder", "agent:analyst"}
    replacement = client.post(f"/api/v1/organizations/{organization}/workspace-policies", headers=admin_headers, json={
        "policy_key": "architecture.shop_topology", "title": "Shared shop topology v2",
        "body": "The shared runtime and shared deployment plane are now mandatory.", "priority": 950,
    })
    assert replacement.status_code == 201 and replacement.json()["version"] == 2
    packet = client.post("/api/v1/projects/default/context-packet", headers=agent_a_default, json={"max_chars": 4000})
    assert packet.status_code == 200 and len(json.dumps(packet.json(), ensure_ascii=False)) <= 4000
    assert packet.json()["workspace"]["policies"] == [{
        "policy_key": "architecture.shop_topology", "title": "Shared shop topology v2", "priority": 950,
        "version": 2, "updated_at": replacement.json()["updated_at"],
        "body": "The shared runtime and shared deployment plane are now mandatory.",
    }]

    todo = client.get("/api/v1/projects/default/workspace/todo", headers=agent_a_default)
    assert todo.status_code == 200
    assert {item["project_slug"] for item in todo.json()} == {"default", "analysis"}
    assert client.get("/api/v1/projects/analysis/tasks", headers=agent_a_default).status_code == 404

    message = client.post("/api/v1/projects/default/workspace/messages", headers=agent_a_default, json={
        "to_agent_ref": "agent:analyst", "kind": "note", "subject": "Tomorrow",
        "body": "Finish the topology review tomorrow; archive this note after reading.",
    })
    assert message.status_code == 201, message.text
    handoff = client.post("/api/v1/projects/default/workspace/handoffs", headers=agent_a_default, json={
        "target_project": "analysis", "to_agent_ref": "agent:analyst", "subject": "Validate shared topology",
        "context": "Separate per-shop containers are superseded.", "expected_output": "A bounded risk list.",
    })
    assert handoff.status_code == 201, handoff.text

    inbox = client.get("/api/v1/projects/analysis/workspace/inbox", headers=agent_b_analysis)
    assert inbox.status_code == 200
    assert inbox.json()["messages"][0]["id"] == message.json()["id"]
    assert inbox.json()["handoffs"][0]["id"] == handoff.json()["id"]
    assert client.post(f"/api/v1/projects/analysis/workspace/messages/{message.json()['id']}/transition", headers=agent_b_analysis, json={"status": "archived"}).status_code == 200
    completed = client.post(f"/api/v1/projects/analysis/workspace/handoffs/{handoff.json()['id']}/transition", headers=agent_b_analysis, json={
        "action": "complete", "response": "No per-shop container assumptions remain.", "expected_version": 1,
    })
    assert completed.status_code == 200 and completed.json()["status"] == "completed"
    assert client.get("/api/v1/projects/default/workspace/inbox", headers=agent_a_default).json()["handoffs"][0]["response"] == "No per-shop container assumptions remain."
