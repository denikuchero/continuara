from __future__ import annotations

import json
import stat

from codex_memory_hub import mcp_proxy


class FakeResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return {
            "access_token": "cmh_new_secret",
            "access_expires_at": "2099-01-01T00:00:00Z",
            "refresh_token": "cvr_device_new",
            "refresh_expires_at": "2099-02-01T00:00:00Z",
        }


class FakeClient:
    calls = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def post(self, url, json):
        self.calls.append((url, json))
        return FakeResponse()


def test_device_credential_refreshes_atomically_and_preserves_mode(tmp_path, monkeypatch):
    credential = tmp_path / "device.json"
    credential.write_text(json.dumps({
        "url": "https://continuara.example", "access_token": "cmh_old_secret",
        "access_expires_at": "2000-01-01T00:00:00Z", "refresh_token": "cvr_device_old",
    }))
    credential.chmod(0o600)
    FakeClient.calls = []
    monkeypatch.setattr(mcp_proxy.httpx, "Client", FakeClient)

    url, token = mcp_proxy._device_token(credential, "https://ignored.example")

    assert (url, token) == ("https://continuara.example", "cmh_new_secret")
    assert FakeClient.calls == [("https://continuara.example/api/v1/auth/devices/refresh", {"refresh_token": "cvr_device_old"})]
    saved = json.loads(credential.read_text())
    assert saved["refresh_token"] == "cvr_device_new"
    assert stat.S_IMODE(credential.stat().st_mode) == 0o600


def test_stdio_bridge_forwards_canonical_mcp_contract(tmp_path, monkeypatch):
    token_file = tmp_path / "token"
    token_file.write_text("cmh_test_secret\n")
    token_file.chmod(0o600)
    monkeypatch.setenv("CMH_URL", "https://continuara.example")
    monkeypatch.setenv("CMH_TOKEN_FILE", str(token_file))

    class BridgeResponse:
        status_code = 200
        content = b"response"

        def raise_for_status(self):
            return None

        def json(self):
            return {"jsonrpc": "2.0", "id": 7, "result": {"tools": [{"name": "context_packet_get"}]}}

    class BridgeClient(FakeClient):
        def post(self, url, headers, json):
            assert url == "https://continuara.example/mcp"
            assert headers == {"Authorization": "Bearer cmh_test_secret"}
            assert json["method"] == "tools/list"
            return BridgeResponse()

    monkeypatch.setattr(mcp_proxy.httpx, "Client", BridgeClient)
    response = mcp_proxy._forward({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
    assert response["result"]["tools"][0]["name"] == "context_packet_get"
