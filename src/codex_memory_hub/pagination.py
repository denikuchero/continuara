from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any


class CursorCodec:
    def __init__(self, pepper: str):
        self.key = pepper.encode("utf-8")

    def encode(self, project_id: str, scope: str, position: dict[str, Any]) -> str:
        payload = base64.urlsafe_b64encode(json.dumps({"p": project_id, "s": scope, "v": position}, separators=(",", ":")).encode()).rstrip(b"=").decode()
        signature = hmac.new(self.key, f"cursor:{payload}".encode(), hashlib.sha256).hexdigest()
        return f"{payload}.{signature}"

    def decode(self, cursor: str, project_id: str, scope: str) -> dict[str, Any]:
        try:
            payload, signature = cursor.rsplit(".", 1)
            expected = hmac.new(self.key, f"cursor:{payload}".encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError
            padding = "=" * (-len(payload) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(payload + padding))
            if decoded.get("p") != project_id or decoded.get("s") != scope or not isinstance(decoded.get("v"), dict):
                raise ValueError
            return decoded["v"]
        except Exception as exc:
            raise ValueError("invalid or out-of-scope cursor") from exc
