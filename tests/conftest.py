from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from codex_memory_hub.api import create_app
from codex_memory_hub.config import Settings


@pytest.fixture
def client(tmp_path: Path):
    app = create_app(Settings(database_path=tmp_path / "test.db", bootstrap_secret="test-bootstrap", token_pepper="pepper", allow_registration=True, secure_cookies=False))
    with TestClient(app) as value:
        yield value


@pytest.fixture
def admin(client: TestClient) -> tuple[dict, dict[str, str]]:
    response = client.post(
        "/api/v1/auth/bootstrap",
        headers={"X-Bootstrap-Secret": "test-bootstrap"},
        json={"name": "Owner", "project_name": "Demo", "project_slug": "default"},
    )
    assert response.status_code == 201
    result = response.json()
    return result, {"Authorization": f"Bearer {result['token']}"}
