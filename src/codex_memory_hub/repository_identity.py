"""Repository hints identify a location, never authorize a project."""
import re
from urllib.parse import urlsplit


def normalize_remote(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if any(c in value for c in "\r\n\0"):
        raise ValueError("invalid repository locator")
    if "://" not in value:
        match = re.fullmatch(r"(?:git@)?([A-Za-z0-9.-]+):(.+)", value)
        if not match:
            raise ValueError("repository remote must be HTTPS or SSH")
        value = "ssh://" + match[1] + "/" + match[2]
    parsed = urlsplit(value)
    if parsed.scheme not in ("https", "ssh") or not parsed.hostname or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("repository remote must not contain credentials, queries or fragments")
    if parsed.username and not (parsed.scheme == "ssh" and parsed.username == "git"):
        raise ValueError("repository remote must not contain credentials")
    path = parsed.path.rstrip("/").removesuffix(".git")
    if not path or any(p in (".", "..", "") for p in path.lstrip("/").split("/")):
        raise ValueError("invalid repository path")
    port = f":{parsed.port}" if parsed.port and parsed.port not in (22, 443) else ""
    return parsed.hostname.lower() + port + path
