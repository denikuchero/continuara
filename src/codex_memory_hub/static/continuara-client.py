#!/usr/bin/env python3
"""Dependency-free local MCP bridge installed by Continuara's bootstrap script."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import errno
import stat
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CLIENT_VERSION = "2.9.0rc53"
MCP_PROTOCOL_VERSION = "2025-06-18"


def request(url: str, path: str, body: dict | None = None, token: str | None = None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{url.rstrip('/')}{path}", data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        return exc.code, None


def version_key(value: str) -> tuple[int, int, int, int, int]:
    """Compare the supported numeric and rc version forms without dependencies."""
    import re

    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:(?:-?rc\.?(\d+))|(?:rc(\d+)))?", value)
    if not match:
        raise ValueError(f"unsupported Continuara version: {value}")
    major, minor, patch = (int(match.group(index)) for index in range(1, 4))
    rc = match.group(4) or match.group(5)
    return major, minor, patch, 0 if rc is not None else 1, int(rc or 0)


def check_compatibility(url: str) -> dict | None:
    try:
        status, manifest = request(url, "/version")
    except (OSError, urllib.error.URLError):
        print("Continuara update check unavailable; using the last verified local client.", file=sys.stderr)
        return None
    if status != 200 or not isinstance(manifest, dict):
        print(f"Continuara update check returned HTTP {status}; using the last verified local client.", file=sys.stderr)
        return None
    minimum = str(manifest.get("minimum_supported_client_version", ""))
    if not minimum:
        raise RuntimeError("server version manifest has no minimum client version")
    if version_key(CLIENT_VERSION) < version_key(minimum):
        raise RuntimeError(
            f"Continuara client {CLIENT_VERSION} is no longer supported; server requires {minimum}. "
            "Run the connection upgrade command from Continuara and restart the harness."
        )
    return manifest


def save(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".continuara-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def credential(path: Path, configured_url: str) -> tuple[str, str]:
    lock_path = path.with_name(f"{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock_path.open("a", encoding="utf-8") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        # Another harness process may have rotated the one-time refresh token while
        # this process waited, so always reload after acquiring the shared lock.
        value = json.loads(path.read_text(encoding="utf-8"))
        url = str(value.get("url") or configured_url).rstrip("/")
        expires = datetime.fromisoformat(str(value["access_expires_at"]).replace("Z", "+00:00"))
        if expires <= datetime.now(timezone.utc) + timedelta(minutes=5):
            status, refreshed = request(url, "/api/v1/auth/devices/refresh", {"refresh_token": value["refresh_token"]})
            if status != 200 or not refreshed:
                raise RuntimeError("device credential could not be refreshed")
            value.update(refreshed)
            value["url"] = url
            save(path, value)
    return url, str(value["access_token"])


def exchange(args) -> None:
    path = Path(args.credential_file).expanduser().resolve()
    if path.exists():
        raise SystemExit(f"Continuara is already paired: {path}")
    payload = {"code": args.code, "repository_name": args.repository_name}
    if args.repository_remote:
        payload["repository_remote"] = args.repository_remote
    status, value = request(args.url, "/api/v1/auth/device-pairings/exchange", payload)
    if status == 200 and value and value.get("selection_required"):
        try:
            # Text update mode (r+) seeks while switching read/write on a TTY.
            # Separate streams also keep the piped install script out of input.
            with open("/dev/tty", "r", encoding="utf-8") as terminal_input, open("/dev/tty", "w", encoding="utf-8") as terminal:
                terminal.write("Continuara: выберите проект для этой папки.\n")
                candidates = value.get("candidates", [])
                for index, item in enumerate(candidates, 1):
                    terminal.write(f"{index}. {item['name']} ({item['slug']})\n")
                terminal.write(f"0. Создать проект «{value['new_project_name']}» в выбранном пространстве\nНомер (пусто — отмена): ")
                terminal.flush()
                answer = terminal_input.readline().strip()
                if answer == "0":
                    payload["create_project"] = True
                elif answer.isdigit() and 1 <= int(answer) <= len(candidates):
                    payload["selected_project"] = candidates[int(answer) - 1]["id"]
                else:
                    raise SystemExit("Подключение отменено. Проект не изменён.")
        except OSError:
            raise SystemExit("Нужно выбрать проект: запустите команду в терминале или подключитесь из нужного проекта в кабинете.")
        status, value = request(args.url, "/api/v1/auth/device-pairings/exchange", payload)
    if status == 422:
        raise SystemExit("Pairing code is invalid, expired, or already used. Create a new command in Continuara.")
    if status != 200 or not value:
        raise SystemExit(f"Continuara could not connect this repository (HTTP {status}). The pairing code was not consumed; retry after the service is fixed.")
    value["url"] = args.url.rstrip("/")
    save(path, value)
    print(str(path))


def doctor(args) -> None:
    path = Path(args.credential_file).expanduser().resolve()
    url, token = credential(path, args.url)
    check_compatibility(url)
    status, value = request(url, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "continuara-installer", "version": CLIENT_VERSION}}}, token)
    if status != 200 or not isinstance(value, dict) or "result" not in value:
        raise SystemExit("Continuara MCP verification failed")
    print("Continuara MCP connection verified")


def status(args) -> None:
    path = Path(args.credential_file).expanduser().resolve()
    if not path.is_file():
        print("Continuara status: reconnect required (repository credential is missing)")
        raise SystemExit(2)
    try:
        url, token = credential(path, args.url)
        manifest = check_compatibility(url)
        status_code, value = request(
            url,
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "continuara-status", "version": CLIENT_VERSION}}},
            token,
        )
        if status_code != 200 or not isinstance(value, dict) or "result" not in value:
            raise RuntimeError(f"MCP verification returned HTTP {status_code}")
    except (KeyError, ValueError, RuntimeError, OSError, urllib.error.URLError) as exc:
        detail = "reconnect required" if "credential" in str(exc).lower() or isinstance(exc, (KeyError, ValueError)) else "temporarily unavailable"
        print(f"Continuara status: {detail} ({exc})")
        raise SystemExit(2) from exc
    release = manifest.get("release_version", "unknown") if isinstance(manifest, dict) else "unknown"
    print(f"Continuara status: connected (server {release}, client {CLIENT_VERSION})")


def degraded_response(message: dict, reason: str) -> dict | None:
    """Keep the harness usable without pretending remote tools are available."""
    method = message.get("method")
    request_id = message.get("id")
    if method == "notifications/initialized" or request_id is None:
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "continuara", "version": CLIENT_VERSION},
                "instructions": (
                    "Continuara is unavailable in this session; no durable tools are exposed. "
                    "Continue local work, do not claim remote state was saved, and run the repository "
                    "Continuara status/reconnect workflow. Reason: " + reason
                ),
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": []}}
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32002, "message": "Continuara is unavailable; reconnect the repository before using durable tools."},
    }


def local_source_access(target: dict) -> dict:
    """Check file accessibility, never contents, remote URLs, or global freshness."""
    result = {key: target[key] for key in ('resource_id', 'resource_version', 'locator')}
    result.update(scope='calling_harness_only', checked_at=datetime.now(timezone.utc).isoformat(),
                  next_action='Availability is local and momentary; read and verify the source before using its claims.')
    locator = target['locator']
    if not isinstance(locator, str) or not locator.startswith('repo:'):
        return dict(result, status='requires_external_connector')
    relative = locator[5:].split('#', 1)[0]
    parts = relative.split('/')
    # Deny hidden/private sources and encoded/ambiguous paths. A resource locator
    # is untrusted; authorization to see it never grants arbitrary local access.
    if (not relative or any(not p or p.startswith('.') or p in ('secrets', 'credentials') for p in parts)
            or any(c in relative for c in ('%', '\\', '?', '\x00', ':'))
            or any(p.lower().endswith(('.key', '.pem', '.p12', '.pfx')) for p in parts)):
        return dict(result, status='denied')
    root = os.getenv('CONTINUARA_REPOSITORY_ROOT')
    if not root or not Path(root).is_absolute():
        return dict(result, status='requires_repository_root')
    if not hasattr(os, 'O_NOFOLLOW') or os.open not in os.supports_dir_fd:
        return dict(result, status='unsupported_platform')
    handles = []
    try:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        handles.append(os.open(root, directory_flags))
        for part in parts[:-1]:
            handles.append(os.open(part, directory_flags, dir_fd=handles[-1]))
        handles.append(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=handles[-1]))
        return dict(result, status='available' if stat.S_ISREG(os.fstat(handles[-1]).st_mode) else 'not_regular_file')
    except FileNotFoundError:
        return dict(result, status='missing')
    except OSError as exc:
        return dict(result, status='denied' if exc.errno in (errno.EACCES, errno.EPERM, errno.ELOOP, errno.ENOTDIR) else 'unavailable')
    finally:
        for handle in reversed(handles):
            os.close(handle)


def resolve_local_source(message: dict, response: dict) -> dict:
    if message.get('method') != 'tools/call' or message.get('params', {}).get('name') != 'resource_access_check':
        return response
    payload = response.get('result', {})
    target = payload.get('structuredContent', {})
    requested = message.get('params', {}).get('arguments', {}).get('resource_id')
    if (response.get('error') or payload.get('isError') or target.get('status') != 'requires_local_connector'
            or not requested or target.get('resource_id') != requested
            or not all(key in target for key in ('resource_version', 'locator'))):
        return response
    checked = local_source_access(target)
    return {**response, 'result': {**payload, 'structuredContent': checked,
            'content': [{'type': 'text', 'text': json.dumps(checked, ensure_ascii=False)}]}}


def proxy() -> None:
    configured_url = os.getenv("CMH_URL", "http://127.0.0.1:8765")
    if os.getenv("CONTINUARA_SKIP_COMPATIBILITY_CHECK") != "1":
        try:
            check_compatibility(configured_url)
        except Exception as exc:
            raise SystemExit(f"Continuara compatibility check failed: {exc}") from exc
    raw_path = os.getenv("CMH_TOKEN_FILE")
    if not raw_path:
        raise SystemExit("CMH_TOKEN_FILE is required")
    path = Path(raw_path).expanduser().resolve()
    for line in sys.stdin:
        if not line.strip():
            continue
        message = None
        try:
            message = json.loads(line)
            url, token = credential(path, configured_url)
            status, response = request(url, "/mcp", message, token)
            if status == 202:
                continue
            if status != 200 or response is None:
                response = degraded_response(message, f"server returned HTTP {status}")
            else:
                response = resolve_local_source(message, response)
        except Exception as exc:
            message = message if isinstance(message, dict) else {"id": None}
            reason = "repository credential requires reconnection" if "credential" in str(exc).lower() else "service is temporarily unavailable"
            response = degraded_response(message, reason)
        if response is not None:
            print(json.dumps(response, ensure_ascii=False, separators=(",", ":")), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version=CLIENT_VERSION)
    sub = parser.add_subparsers(dest="command")
    for name in ("exchange", "doctor", "status"):
        command = sub.add_parser(name)
        command.add_argument("--url", required=True)
        command.add_argument("--credential-file", required=True)
        if name == "exchange":
            command.add_argument("--code", required=True)
            command.add_argument("--repository-name", required=True)
            command.add_argument("--repository-remote")
    args = parser.parse_args()
    if args.command == "exchange":
        exchange(args)
    elif args.command == "doctor":
        doctor(args)
    elif args.command == "status":
        status(args)
    else:
        proxy()


if __name__ == "__main__":
    main()
