from __future__ import annotations

import json
import os
import fcntl
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx


def _device_token(path: Path, configured_url: str) -> tuple[str, str]:
    with path.open("r+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        credential = json.load(handle)
        url = str(credential.get("url") or configured_url).rstrip("/")
        expires = datetime.fromisoformat(str(credential["access_expires_at"]).replace("Z", "+00:00"))
        if expires <= datetime.now(timezone.utc) + timedelta(minutes=5):
            with httpx.Client(trust_env=False, timeout=30) as client:
                response = client.post(f"{url}/api/v1/auth/devices/refresh", json={"refresh_token": credential["refresh_token"]})
            response.raise_for_status()
            credential.update(response.json())
            handle.seek(0)
            json.dump(credential, handle, ensure_ascii=False)
            handle.write("\n")
            handle.truncate()
            handle.flush()
            os.fchmod(handle.fileno(), 0o600)
        return url, str(credential["access_token"])


def _settings() -> tuple[str, str]:
    url = os.getenv("CMH_URL", "http://127.0.0.1:8765").rstrip("/")
    token_file = os.getenv("CMH_TOKEN_FILE")
    if not token_file:
        raise RuntimeError("CMH_TOKEN_FILE is required")
    path = Path(token_file).expanduser()
    token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError("CMH_TOKEN_FILE is empty")
    if token.startswith("{"):
        return _device_token(path, url)
    return url, token


def _project(project: str | None) -> str:
    return project or os.getenv("CMH_PROJECT", "default")


def _request(method: str, path: str, *, json_body: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> Any:
    url, token = _settings()
    with httpx.Client(trust_env=False, timeout=30) as client:
        response = client.request(
            method,
            f"{url}{path}",
            headers={"Authorization": f"Bearer {token}"},
            json=json_body,
            params=params,
        )
    response.raise_for_status()
    if response.status_code == 204:
        return None
    return response.json()


def memory_recall(query: str, project: str | None = None, memory_limit: int = 8, task_limit: int = 8) -> dict[str, Any]:
    """Retrieve relevant durable memories and active tasks before work."""
    return _request("POST", f"/api/v1/projects/{_project(project)}/context", json_body={"query": query, "memory_limit": memory_limit, "task_limit": task_limit})


def memory_save(
    title: str,
    body: str,
    kind: str = "note",
    status: str = "active",
    confidence: float = 0.5,
    source_ref: str | None = None,
    tags: list[str] | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Save one durable memory item; never save secrets or full transcripts."""
    return _request("POST", f"/api/v1/projects/{_project(project)}/memories", json_body={"title": title, "body": body, "kind": kind, "status": status, "confidence": confidence, "source_ref": source_ref, "tags": tags or []})


def task_create(
    title: str,
    description: str = "",
    status: str = "backlog",
    priority: int = 2,
    next_step: str = "",
    properties: list[dict[str, Any]] | None = None,
    related_tasks: list[str] | None = None,
    duplicate_of: str | None = None,
    resource_ids: list[str] | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Create a kanban task card for substantive work."""
    return _request("POST", f"/api/v1/projects/{_project(project)}/tasks", json_body={"title": title, "description": description, "status": status, "priority": priority, "next_step": next_step, "properties": properties or [], "related_tasks": related_tasks or [], "duplicate_of": duplicate_of, "resource_ids": resource_ids or []})


def task_list(project: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    """List task cards from the kanban board."""
    return _request("GET", f"/api/v1/projects/{_project(project)}/tasks", params={"status": status} if status else None)


def task_update(
    task: str,
    project: str | None = None,
    title: str | None = None,
    description: str | None = None,
    status: str | None = None,
    priority: int | None = None,
    progress_summary: str | None = None,
    next_step: str | None = None,
    result_summary: str | None = None,
    properties: list[dict[str, Any]] | None = None,
    related_tasks: list[str] | None = None,
    duplicate_of: str | None = None,
    resource_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Move or update a task and append an audit event."""
    body = {key: value for key, value in {"title": title, "description": description, "status": status, "priority": priority, "progress_summary": progress_summary, "next_step": next_step, "result_summary": result_summary, "properties": properties, "related_tasks": related_tasks, "duplicate_of": duplicate_of, "resource_ids": resource_ids}.items() if value is not None}
    return _request("PATCH", f"/api/v1/projects/{_project(project)}/tasks/{task}", json_body=body)


def project_instructions(project: str | None = None) -> dict[str, Any]:
    """Read durable instructions that govern work in the project."""
    projects = _request("GET", "/api/v1/projects")
    project_ref = _project(project)
    for item in projects:
        if item["slug"] == project_ref or item["id"] == project_ref:
            return {"project": item["slug"], "instructions": item["instructions"]}
    raise RuntimeError("project not found")


def _forward(message: dict[str, Any] | list[dict[str, Any]]) -> dict[str, Any] | list[dict[str, Any]] | None:
    url, token = _settings()
    with httpx.Client(trust_env=False, timeout=30) as client:
        response = client.post(
            f"{url}/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json=message,
        )
    if response.status_code == 202 or not response.content:
        return None
    try:
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError:
        request_id = message.get("id") if isinstance(message, dict) else None
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32001, "message": f"Continuara HTTP {response.status_code}"}}


def main() -> None:
    """Bridge newline-delimited MCP stdio messages to the canonical HTTP endpoint."""
    for raw_line in sys.stdin:
        if not raw_line.strip():
            continue
        try:
            message = json.loads(raw_line)
            response = _forward(message)
        except Exception as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": f"Continuara proxy error: {type(exc).__name__}"}}
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
