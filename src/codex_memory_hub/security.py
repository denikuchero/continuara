from __future__ import annotations

import hashlib
import hmac
import secrets

from pwdlib import PasswordHash


TOKEN_PREFIX = "cmh"
PASSWORD_HASH = PasswordHash.recommended()
DUMMY_PASSWORD_HASH = PASSWORD_HASH.hash("continuara-dummy-password-never-used")


def issue_token() -> tuple[str, str, str]:
    token_id = secrets.token_hex(8)
    secret = secrets.token_urlsafe(32)
    return token_id, f"{TOKEN_PREFIX}_{token_id}_{secret}", secret


def parse_token(raw_token: str) -> tuple[str, str] | None:
    parts = raw_token.split("_", 2)
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


def token_digest(secret: str, pepper: str) -> str:
    return hmac.new(pepper.encode(), secret.encode(), hashlib.sha256).hexdigest()


def token_matches(secret: str, expected_digest: str, pepper: str) -> bool:
    return hmac.compare_digest(token_digest(secret, pepper), expected_digest)


def secret_digest(purpose: str, secret: str, pepper: str) -> str:
    return hmac.new(pepper.encode(), f"{purpose}:{secret}".encode(), hashlib.sha256).hexdigest()


def hash_password(password: str) -> str:
    return PASSWORD_HASH.hash(password)


def verify_password(password: str, expected_hash: str | None) -> bool:
    try:
        return PASSWORD_HASH.verify(password, expected_hash or DUMMY_PASSWORD_HASH)
    except Exception:
        return False


def issue_session() -> tuple[str, str, str, str]:
    session_id = secrets.token_hex(16)
    secret = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    return session_id, f"{session_id}.{secret}", secret, csrf


def parse_session(raw_session: str) -> tuple[str, str] | None:
    parts = raw_session.split(".", 1)
    return (parts[0], parts[1]) if len(parts) == 2 and all(parts) else None
