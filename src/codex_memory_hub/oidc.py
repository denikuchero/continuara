from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import urlparse

import jwt


ALLOWED_ID_TOKEN_ALGORITHMS = {"RS256", "ES256"}


def code_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def validate_metadata(configured_issuer: str, metadata: dict) -> dict:
    issuer = configured_issuer.rstrip("/")
    parsed = urlparse(issuer)
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("OIDC issuer must be an HTTPS URL without query or fragment")
    if metadata.get("issuer") != issuer:
        raise ValueError("OIDC discovery issuer does not match configuration")
    for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        value = metadata.get(field)
        target = urlparse(value or "")
        if target.scheme != "https" or not target.netloc:
            raise ValueError(f"OIDC discovery {field} must be HTTPS")
    if "code" not in metadata.get("response_types_supported", ["code"]):
        raise ValueError("OIDC provider does not support authorization code flow")
    methods = metadata.get("code_challenge_methods_supported", [])
    if "S256" not in methods:
        raise ValueError("OIDC provider must support PKCE S256")
    return metadata


def validate_id_token(raw_token: str, jwks: dict, *, issuer: str, audience: str, nonce: str) -> dict:
    header = jwt.get_unverified_header(raw_token)
    algorithm = header.get("alg")
    if algorithm not in ALLOWED_ID_TOKEN_ALGORITHMS:
        raise ValueError("OIDC ID token algorithm is not allowed")
    kid = header.get("kid")
    candidates = [key for key in jwks.get("keys", []) if key.get("kid") == kid and key.get("kty") in {"RSA", "EC"}]
    if len(candidates) != 1:
        raise ValueError("OIDC signing key is missing or ambiguous")
    key = jwt.PyJWK.from_dict(candidates[0], algorithm=algorithm).key
    claims = jwt.decode(raw_token, key, algorithms=[algorithm], audience=audience, issuer=issuer, options={"require": ["exp", "iat", "iss", "sub", "aud", "nonce"]})
    if claims.get("nonce") != nonce:
        raise ValueError("OIDC nonce mismatch")
    if not isinstance(claims.get("sub"), str) or not claims["sub"] or len(claims["sub"]) > 255:
        raise ValueError("OIDC subject is invalid")
    return claims


def compact_json(value: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).rstrip(b"=").decode()


def parse_compact_json(value: str) -> dict:
    padding = "=" * (-len(value) % 4)
    decoded = base64.urlsafe_b64decode(value + padding)
    result = json.loads(decoded)
    if not isinstance(result, dict):
        raise ValueError("invalid OIDC transaction")
    return result
