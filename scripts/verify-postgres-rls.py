#!/usr/bin/env python3
"""Fail-closed PostgreSQL RLS drill; never prints credentials or row bodies."""

from __future__ import annotations

import os
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import psycopg
from psycopg.rows import dict_row

from codex_memory_hub.config import Settings
from codex_memory_hub.db import create_database
from codex_memory_hub.store import Store


def api_request(base_url: str, path: str, token: str, payload: dict | None = None) -> tuple[int, dict]:
    body = None if payload is None else json.dumps(payload).encode()
    request = Request(
        f"{base_url.rstrip('/')}{path}", body,
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="GET" if payload is None else "POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except HTTPError as exc:
        return exc.code, json.load(exc)


def app_url(owner_url: str) -> str:
    explicit = os.getenv("CMH_APP_DATABASE_URL")
    if explicit:
        return explicit
    password = os.getenv("CMH_POSTGRES_APP_PASSWORD") or os.getenv("CMH_POSTGRES_PASSWORD")
    if not password or "postgresql://continuara:" not in owner_url:
        raise SystemExit("Set CMH_APP_DATABASE_URL or PostgreSQL app password variables")
    prefix, rest = owner_url.split("postgresql://continuara:", 1)
    _, host = rest.split("@", 1)
    return f"{prefix}postgresql://continuara_app:{password}@{host}"


def main() -> None:
    settings = Settings.from_env()
    if not settings.database_url:
        raise SystemExit("CMH_DATABASE_URL must contain the owner connection")
    owner = create_database(settings.database_path, settings.database_url)
    store = Store(owner, settings.token_pepper)
    with owner.connect() as connection:
        projects = connection.execute("SELECT id,owner_id,slug FROM projects ORDER BY created_at LIMIT 2").fetchall()
    if len(projects) < 2:
        raise SystemExit("RLS drill requires two existing projects; use an isolated acceptance fixture")
    allowed, denied = projects
    credential = store.create_token(
        allowed["owner_id"], "rls-verifier", ["memory:read", "tasks:read", "tasks:write"], None,
        allowed["id"], "test:postgres-rls-verifier",
    )
    try:
        with psycopg.connect(app_url(settings.database_url), row_factory=dict_row) as connection:
            role = connection.execute("SELECT current_user,rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user").fetchone()
            unset_rows = connection.execute("SELECT count(*) AS n FROM tasks").fetchone()["n"]
            revision_tables = ("memory_revisions", "resource_revisions", "work_item_revisions", "project_revisions", "project_milestones")
            unset_revisions = sum(connection.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] for table in revision_tables)
            connection.execute("SELECT set_config('continuara.user_id','forged',true)")
            connection.execute("SELECT set_config('continuara.principal_kind','agent',true)")
            connection.execute("SELECT set_config('continuara.bound_project_id',%s,true)", (allowed["id"],))
            connection.execute("SELECT set_config('continuara.token_id','forged',true)")
            forged_rows = connection.execute("SELECT count(*) AS n FROM tasks").fetchone()["n"]
            forged_revisions = sum(connection.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] for table in revision_tables)
            connection.commit()
            connection.execute("SELECT set_config('continuara.user_id',%s,true)", (allowed["owner_id"],))
            connection.execute("SELECT set_config('continuara.principal_kind','agent',true)")
            connection.execute("SELECT set_config('continuara.bound_project_id',%s,true)", (allowed["id"],))
            connection.execute("SELECT set_config('continuara.token_id',%s,true)", (credential["id"],))
            allowed_rows = connection.execute("SELECT count(*) AS n FROM tasks WHERE project_id=%s", (allowed["id"],)).fetchone()["n"]
            denied_rows = connection.execute("SELECT count(*) AS n FROM tasks WHERE project_id=%s", (denied["id"],)).fetchone()["n"]
            allowed_revisions = sum(connection.execute(f"SELECT count(*) AS n FROM {table} WHERE project_id=%s", (allowed["id"],)).fetchone()["n"] for table in revision_tables)
            denied_revisions = sum(connection.execute(f"SELECT count(*) AS n FROM {table} WHERE project_id=%s", (denied["id"],)).fetchone()["n"] for table in revision_tables)
            denied_writes = connection.execute("UPDATE tasks SET title=title WHERE project_id=%s", (denied["id"],)).rowcount
            connection.commit()
            reused_rows = connection.execute("SELECT count(*) AS n FROM tasks").fetchone()["n"]
        assert role and role["current_user"] == "continuara_app" and not role["rolsuper"] and not role["rolbypassrls"]
        assert unset_rows == forged_rows == denied_rows == denied_writes == reused_rows == 0
        assert unset_revisions == forged_revisions == 0
        assert allowed_revisions > 0 and denied_revisions == 0
        api_base = os.getenv("CMH_RLS_API_URL", "http://memory-hub:8765")
        mcp_status, mcp_body = api_request(api_base, "/mcp", credential["token"], {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "memory_recall", "arguments": {"query": "rls drill", "project": denied["slug"]},
            },
        })
        assert mcp_status == 200 and mcp_body.get("error", {}).get("message") == "project not found"
        with owner.connect() as connection:
            connection.execute("UPDATE api_tokens SET expires_at=? WHERE id=?", ("2000-01-01T00:00:00Z", credential["id"]))
        expired_status, _ = api_request(api_base, "/api/v1/projects", credential["token"])
        assert expired_status == 401
        print(f"PostgreSQL RLS drill passed: allowed_rows={allowed_rows} allowed_revisions={allowed_revisions} denied_rows=0 denied_revisions=0 forged_rows=0 reused_rows=0 mcp_cross=denied expired=denied")
    finally:
        store.revoke_token(allowed["owner_id"], credential["id"])


if __name__ == "__main__":
    main()
