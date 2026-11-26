from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn
import httpx

from .config import Settings
from .db import create_database
from .migrate import migrate_sqlite_to_postgres
from .portability import export_project, import_project, read_export, write_export
from .store import Store


def main() -> None:
    parser = argparse.ArgumentParser(prog="continuara", description="Continuara project-state service")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Run the web and MCP server")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    admin = sub.add_parser("bootstrap", help="Create the first owner, project and admin token")
    admin.add_argument("--name", required=True)
    admin.add_argument("--project-name", default="My project")
    admin.add_argument("--project-slug", default="default")
    setup = sub.add_parser("setup", help="Initialize and write admin/agent tokens to protected files")
    setup.add_argument("--name", default="owner")
    setup.add_argument("--project-name", default="My project")
    setup.add_argument("--project-slug", default="default")
    setup.add_argument("--secrets-dir", default=".secrets")
    enroll = sub.add_parser("enroll-node", help="Create a project-bound node token in a protected file")
    enroll.add_argument("--node-id", required=True)
    enroll.add_argument("--project-slug", required=True)
    enroll.add_argument("--project-name", required=True)
    enroll.add_argument("--token-file", required=True)
    enroll.add_argument("--instructions-file")
    enroll.add_argument("--ttl-days", type=int, default=90)
    pair = sub.add_parser("pair-device", help="Exchange a one-time browser pairing code into a protected rotating credential file")
    pair.add_argument("--url", required=True)
    pair.add_argument("--credential-file", required=True)
    pair.add_argument("--code-file")
    migrate = sub.add_parser("migrate-postgres", help="Copy SQLite state into an empty PostgreSQL database and verify it")
    migrate.add_argument("--source", default="./data/codex-memory-hub.db")
    migrate.add_argument("--backup", required=True)
    migrate.add_argument("--target-url-env", default="CMH_DATABASE_URL")
    migrate.add_argument("--verify-only", action="store_true")
    sub.add_parser("migrate-schema", help="Apply additive schema migrations using the database owner credential")
    sub.add_parser("configure-postgres-app-role", help="Create/update the restricted PostgreSQL application role")
    export = sub.add_parser("export-project", help="Write a versioned credential-free project-state export")
    export.add_argument("--project", required=True, help="Project id or unambiguous slug")
    export.add_argument("--output", required=True)
    project_import = sub.add_parser("import-project", help="Import project state into an existing empty project")
    project_import.add_argument("--target-project", required=True, help="Target project id or unambiguous slug")
    project_import.add_argument("--input", required=True)
    reset = sub.add_parser("issue-password-reset", help="Issue a one-time reset token for a local account")
    reset.add_argument("--username", required=True)
    reset.add_argument("--ttl-minutes", type=int, default=30)
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.command == "migrate-postgres":
        target_url = os.getenv(args.target_url_env)
        if not target_url:
            print(f"target URL environment variable is not set: {args.target_url_env}", file=sys.stderr)
            raise SystemExit(1)
        try:
            result = migrate_sqlite_to_postgres(Path(args.source), target_url, Path(args.backup), args.verify_only)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(1) from exc
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command == "migrate-schema":
        database = create_database(settings.database_path, settings.database_url)
        database.initialize()
        database.validate_schema()
        print(json.dumps({"status": "ok", "action": "schema migrated and validated"}))
        return
    if args.command == "configure-postgres-app-role":
        database = create_database(settings.database_path, settings.database_url)
        if not hasattr(database, "configure_app_role"):
            raise SystemExit("PostgreSQL database URL is required")
        password = os.getenv("CMH_POSTGRES_APP_PASSWORD") or os.getenv("CMH_POSTGRES_PASSWORD")
        if not password:
            raise SystemExit("CMH_POSTGRES_APP_PASSWORD is required")
        database.configure_app_role(password)
        print(json.dumps({"status": "ok", "role": "continuara_app", "superuser": False, "bypassrls": False}))
        return
    if args.command == "export-project":
        database = create_database(settings.database_path, settings.database_url)
        if database.backend == "sqlite":
            database.initialize()
        database.validate_schema()
        payload = export_project(database, args.project)
        write_export(Path(args.output), payload)
        print(json.dumps({"status": "exported", "format_version": payload["format_version"], "project_id": payload["project"]["id"], "output": str(Path(args.output).expanduser().resolve()), "counts": {key: len(value) for key, value in payload["records"].items()}}, ensure_ascii=False))
        return
    if args.command == "import-project":
        database = create_database(settings.database_path, settings.database_url)
        if database.backend == "sqlite":
            database.initialize()
        database.validate_schema()
        print(json.dumps(import_project(database, args.target_project, read_export(Path(args.input))), ensure_ascii=False))
        return
    if args.command == "issue-password-reset":
        if not 5 <= args.ttl_minutes <= 120:
            raise SystemExit("--ttl-minutes must be between 5 and 120")
        database = create_database(settings.database_path, settings.database_url)
        if database.backend == "sqlite":
            database.initialize()
        database.validate_schema()
        try:
            result = Store(database, settings.token_pepper).issue_password_reset(args.username, args.ttl_minutes)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps({"status": "issued", **result}, ensure_ascii=False))
        return
    if args.command == "serve":
        uvicorn.run("codex_memory_hub.api:create_app", factory=True, host=args.host or settings.host, port=args.port or settings.port, access_log=False)
        return
    if args.command == "pair-device":
        credential_path = Path(args.credential_file).expanduser().resolve()
        if credential_path.exists():
            raise SystemExit(f"credential file already exists: {credential_path}")
        code = Path(args.code_file).read_text(encoding="utf-8").strip() if args.code_file else getpass.getpass("One-time pairing code: ").strip()
        if not code:
            raise SystemExit("pairing code is required")
        with httpx.Client(trust_env=False, timeout=30) as client:
            response = client.post(f"{args.url.rstrip('/')}/api/v1/auth/device-pairings/exchange", json={"code": code})
        if response.status_code != 200:
            raise SystemExit("pairing failed: code is invalid, expired, or already used")
        credential = response.json()
        credential["url"] = args.url.rstrip("/")
        credential_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(credential_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(credential, handle, ensure_ascii=False)
            handle.write("\n")
        print(json.dumps({"status": "paired", "device_id": credential["device_id"], "harness": credential["harness"], "credential_file": str(credential_path)}))
        return
    database = create_database(settings.database_path, settings.database_url)
    database.initialize()
    if args.command == "setup":
        secret_dir = Path(args.secrets_dir).resolve()
        secret_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        store = Store(database, settings.token_pepper)
        try:
            result = store.bootstrap(args.name, args.project_name, args.project_slug)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(1) from exc
        agent = store.create_token(
            result["user_id"],
            "codex-agent",
            ["memory:read", "memory:write", "tasks:read", "tasks:write", "feedback:write"],
            None,
            result["project_id"],
            "agent:local-codex",
        )
        admin_path = secret_dir / "admin-token"
        agent_path = secret_dir / "agent-token"
        admin_path.write_text(result["token"] + "\n", encoding="utf-8")
        agent_path.write_text(agent["token"] + "\n", encoding="utf-8")
        admin_path.chmod(0o600)
        agent_path.chmod(0o600)
        print(json.dumps({"project": result["project_slug"], "admin_token_file": str(admin_path), "agent_token_file": str(agent_path)}, ensure_ascii=False, indent=2))
        return
    if args.command == "enroll-node":
        token_path = Path(args.token_file).resolve()
        if token_path.exists():
            print(f"token file already exists: {token_path}", file=sys.stderr)
            raise SystemExit(1)
        store = Store(database, settings.token_pepper)
        owner = store.first_user()
        if not owner:
            print("service is not bootstrapped", file=sys.stderr)
            raise SystemExit(1)
        project = store.get_project(owner["id"], args.project_slug)
        instructions = ""
        if args.instructions_file:
            instructions = Path(args.instructions_file).read_text(encoding="utf-8")
        if not project:
            project = store.create_project(owner["id"], {"slug": args.project_slug, "name": args.project_name, "instructions": instructions})
        elif instructions and project["instructions"] != instructions:
            project = store.update_project(owner["id"], project["id"], {"instructions": instructions})
            assert project
        expires_at = (datetime.now(timezone.utc) + timedelta(days=args.ttl_days)).isoformat().replace("+00:00", "Z")
        issued = store.create_token(
            owner["id"],
            f"node-{args.node_id}",
            ["memory:read", "memory:write", "tasks:read", "tasks:write", "feedback:write"],
            expires_at,
            project["id"],
            f"node:{args.node_id}/agent:codex",
        )
        token_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        token_path.write_text(issued["token"] + "\n", encoding="utf-8")
        token_path.chmod(0o600)
        print(json.dumps({"node_id": args.node_id, "project": project["slug"], "token_id": issued["id"], "token_file": str(token_path)}, ensure_ascii=False))
        return
    try:
        result = Store(database, settings.token_pepper).bootstrap(args.name, args.project_name, args.project_slug)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
