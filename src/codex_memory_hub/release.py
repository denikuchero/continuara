from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from . import __version__
from .db import POSTGRES_FORWARD_MIGRATIONS, SQLITE_SCHEMA_VERSION


CLIENT_VERSION = __version__
LAUNCHER_VERSION = __version__
# Patch releases in the RC2 protocol line are wire-compatible. Raising these
# floors is an explicit breaking-release decision, never an automatic consequence
# of publishing a bug fix: otherwise an older launcher can be blocked before it
# gets a chance to download its replacement.
MINIMUM_SUPPORTED_CLIENT_VERSION = "2.9.0rc2"
MINIMUM_SUPPORTED_LAUNCHER_VERSION = "2.9.0rc2"
API_PROFILE = "v1"
SUPPORTED_MCP_PROTOCOL_VERSIONS = ("2025-06-18",)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def version_manifest(static_dir: Path, database_backend: str) -> dict[str, Any]:
    schema_version = SQLITE_SCHEMA_VERSION if database_backend == "sqlite" else POSTGRES_FORWARD_MIGRATIONS[-1][0]
    return {
        "product": "Continuara",
        "release_version": __version__,
        "release_channel": "release-candidate",
        "client_version": CLIENT_VERSION,
        "minimum_supported_client_version": MINIMUM_SUPPORTED_CLIENT_VERSION,
        "launcher_version": LAUNCHER_VERSION,
        "minimum_supported_launcher_version": MINIMUM_SUPPORTED_LAUNCHER_VERSION,
        "api_profile": API_PROFILE,
        "mcp_protocol_versions": list(SUPPORTED_MCP_PROTOCOL_VERSIONS),
        "schema": {"backend": database_backend, "version": schema_version},
        "artifacts": {
            "client": {"path": "/static/continuara-client.py", "sha256": _sha256(static_dir / "continuara-client.py")},
            "launcher": {"path": "/static/continuara-launcher.sh", "sha256": _sha256(static_dir / "continuara-launcher.sh")},
            "codex_workflow_skill": {"path": "/static/continuara-workflow.SKILL.md", "sha256": _sha256(static_dir / "continuara-workflow.SKILL.md")},
            "codex_documentation_skill": {"path": "/static/continuara-documentation.SKILL.md", "sha256": _sha256(static_dir / "continuara-documentation.SKILL.md")},
            "codex_connection_skill": {"path": "/static/continuara-connection.SKILL.md", "sha256": _sha256(static_dir / "continuara-connection.SKILL.md")},
        },
    }
