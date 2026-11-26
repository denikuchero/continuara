from datetime import datetime, timedelta, timezone
import json
from urllib.parse import parse_qs, urlparse

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from codex_memory_hub.api import create_app
from codex_memory_hub.config import Settings
from codex_memory_hub.oidc import code_challenge, validate_id_token, validate_metadata


def test_oidc_metadata_requires_exact_issuer_https_and_pkce():
    metadata = {
        "issuer": "https://id.example.test",
        "authorization_endpoint": "https://id.example.test/authorize",
        "token_endpoint": "https://id.example.test/token",
        "jwks_uri": "https://id.example.test/jwks",
        "response_types_supported": ["code"],
        "code_challenge_methods_supported": ["S256"],
    }
    assert validate_metadata("https://id.example.test", metadata) is metadata
    assert code_challenge("verifier") == "iMnq5o6zALKXGivsnlom_0F5_WYda32GHkxlV7mq7hQ"

    for mutation in (
        {**metadata, "issuer": "https://attacker.test"},
        {**metadata, "token_endpoint": "http://id.example.test/token"},
        {**metadata, "code_challenge_methods_supported": []},
    ):
        try:
            validate_metadata("https://id.example.test", mutation)
        except ValueError:
            pass
        else:
            raise AssertionError("unsafe OIDC metadata was accepted")


def test_oidc_id_token_validates_signature_issuer_audience_and_nonce():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk.update({"kid": "signing-key", "use": "sig", "alg": "RS256"})
    now = datetime.now(timezone.utc)
    claims = {
        "iss": "https://id.example.test", "sub": "person-1", "aud": "continuara",
        "nonce": "unique-nonce", "iat": now, "exp": now + timedelta(minutes=5), "name": "Person",
    }
    encoded = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "signing-key"})
    result = validate_id_token(encoded, {"keys": [public_jwk]}, issuer=claims["iss"], audience="continuara", nonce="unique-nonce")
    assert result["sub"] == "person-1"

    try:
        validate_id_token(encoded, {"keys": [public_jwk]}, issuer=claims["iss"], audience="continuara", nonce="replayed-nonce")
    except ValueError:
        pass
    else:
        raise AssertionError("nonce mismatch was accepted")


def test_oidc_authorization_code_pkce_flow_creates_human_session(tmp_path, monkeypatch):
    issuer = "https://id.example.test"
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk.update({"kid": "oidc-key", "use": "sig", "alg": "RS256"})
    transaction = {}
    metadata = {"issuer": issuer, "authorization_endpoint": f"{issuer}/authorize", "token_endpoint": f"{issuer}/token", "jwks_uri": f"{issuer}/jwks", "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"]}

    class Response:
        def __init__(self, status_code, payload): self.status_code, self._payload = status_code, payload
        def json(self): return self._payload

    class ProviderClient:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, url, **kwargs): return Response(200, public_jwk and ({"keys": [public_jwk]} if url.endswith("/jwks") else metadata))
        def post(self, url, data, **kwargs):
            assert data["code_verifier"] and data["grant_type"] == "authorization_code"
            now = datetime.now(timezone.utc)
            token = jwt.encode({"iss": issuer, "sub": "person-1", "aud": "continuara-client", "nonce": transaction["nonce"], "iat": now, "exp": now + timedelta(minutes=5), "name": "OIDC Person", "preferred_username": "oidc-person"}, private_key, algorithm="RS256", headers={"kid": "oidc-key"})
            return Response(200, {"id_token": token})

    monkeypatch.setattr("codex_memory_hub.api.httpx.Client", ProviderClient)
    app = create_app(Settings(database_path=tmp_path / "oidc.db", token_pepper="pepper", secure_cookies=False, public_url="https://continuara.test", oidc_issuer=issuer, oidc_client_id="continuara-client", oidc_client_secret="client-secret"))
    with TestClient(app, base_url="https://continuara.test") as client:
        start = client.get("/api/v1/auth/oidc/start", follow_redirects=False)
        assert start.status_code == 302
        query = parse_qs(urlparse(start.headers["location"]).query)
        transaction["nonce"] = query["nonce"][0]
        assert query["code_challenge_method"] == ["S256"]
        callback = client.get("/api/v1/auth/oidc/callback", params={"code": "authorization-code", "state": query["state"][0]}, follow_redirects=False)
        assert callback.status_code == 303
        assert "#oauth=oidc" in callback.headers["location"]
        assert client.get("/api/v1/auth/me").json()["username"].startswith("idp-oidc-person-")
        replay = client.get("/api/v1/auth/oidc/callback", params={"code": "authorization-code", "state": query["state"][0]}, follow_redirects=False)
        assert replay.status_code == 400
