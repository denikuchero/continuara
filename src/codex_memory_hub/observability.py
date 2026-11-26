from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
from threading import Lock
from time import monotonic, time
from typing import Any
from uuid import uuid4


_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,63}$")
# Uvicorn configures this logger in packaged deployments. Reusing its handler
# keeps one JSON event per request while the URL-bearing access log is disabled.
_logger = logging.getLogger("uvicorn.error")


def log_mcp_error(message: dict[str, Any], code: int, category: str, *, error_id: str | None = None, exception_type: str | None = None) -> None:
    """Record protocol failures even when HTTP succeeds, without client payloads."""
    params = message.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    # Accept only names in the server catalogue, never arbitrary caller strings.
    from .api import _mcp_tools
    known = {tool["name"] for tool in _mcp_tools({"scopes": ["admin"]})}
    tool = name if isinstance(name, str) and name in known else "<unknown>"
    event = {"event": "mcp.error", "tool": tool, "code": code, "category": category}
    if error_id:
        event["error_id"] = error_id
        event["exception_type"] = exception_type
    _logger.warning(json.dumps(event, separators=(",", ":")))


def request_id(value: str | None) -> str:
    """Accept a bounded opaque correlation id or generate a new one."""
    return value if value and _REQUEST_ID.fullmatch(value) else uuid4().hex


@dataclass
class _Aggregate:
    count: int = 0
    errors: int = 0
    duration_ms: float = 0.0
    max_duration_ms: float = 0.0


class RequestMetrics:
    """Small in-process operational aggregates; never stores bodies or identities."""

    def __init__(self, started_at: float | None = None, max_series: int = 256):
        self.started_at = started_at or time()
        self.max_series = max_series
        self._lock = Lock()
        self._values: dict[tuple[str, str, int], _Aggregate] = defaultdict(_Aggregate)

    def observe(self, method: str, route: str, status_code: int, duration_ms: float) -> None:
        route = route if route.startswith("/") and len(route) <= 200 else "<unmatched>"
        key = (method[:10], route, status_code)
        with self._lock:
            if key not in self._values and len(self._values) >= self.max_series:
                key = (method[:10], "<overflow>", status_code)
            item = self._values[key]
            item.count += 1
            item.errors += int(status_code >= 500)
            item.duration_ms += duration_ms
            item.max_duration_ms = max(item.max_duration_ms, duration_ms)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            series = [
                {
                    "method": method,
                    "route": route,
                    "status": status,
                    "count": value.count,
                    "errors": value.errors,
                    "average_ms": round(value.duration_ms / value.count, 3),
                    "max_ms": round(value.max_duration_ms, 3),
                }
                for (method, route, status), value in sorted(self._values.items())
            ]
        return {"uptime_seconds": int(time() - self.started_at), "series": series}

    def log(self, correlation_id: str, method: str, route: str, status_code: int, duration_ms: float) -> None:
        _logger.info(json.dumps({
            "event": "http.request",
            "request_id": correlation_id,
            "method": method,
            "route": route,
            "status": status_code,
            "duration_ms": round(duration_ms, 3),
        }, separators=(",", ":")))


def backup_signal(status_file: Path | None, maximum_age_hours: int) -> dict[str, Any]:
    if status_file is None:
        return {"state": "not_configured"}
    try:
        payload = json.loads(status_file.read_text(encoding="utf-8"))
        completed_at = int(payload["completed_at"])
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return {"state": "unhealthy", "alert": "backup_status_unreadable"}
    age_seconds = max(0, int(time()) - completed_at)
    if age_seconds > maximum_age_hours * 3600:
        return {"state": "unhealthy", "alert": "backup_overdue", "age_seconds": age_seconds}
    return {"state": "ok", "age_seconds": age_seconds, "verified": bool(payload.get("verified"))}


def elapsed_ms(started: float) -> float:
    return (monotonic() - started) * 1000
