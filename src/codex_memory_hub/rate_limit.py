from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac

from .db import Database, PostgresDatabase


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class SharedRateLimiter:
    """Fixed-window limiter shared by every process using the same database."""

    def __init__(self, database: Database | PostgresDatabase, pepper: str):
        self.database = database
        self.pepper = pepper.encode("utf-8")

    def _digest(self, bucket: str, subject: str) -> str:
        payload = f"{bucket}\0{subject}".encode("utf-8")
        return hmac.new(self.pepper, b"rate-limit\0" + payload, hashlib.sha256).hexdigest()

    def consume(
        self,
        bucket: str,
        subject: str,
        *,
        limit: int,
        window_seconds: int,
        now: datetime | None = None,
    ) -> bool:
        current = now or datetime.now(timezone.utc)
        started = _timestamp(current)
        expires = _timestamp(current + timedelta(seconds=window_seconds))
        digest = self._digest(bucket, subject)
        with self.database.connect() as connection:
            connection.execute("DELETE FROM auth_rate_limits WHERE expires_at<=?", (started,))
            row = connection.execute(
                """INSERT INTO auth_rate_limits(key_digest,window_started,attempts,expires_at)
                   VALUES(?,?,1,?)
                   ON CONFLICT(key_digest) DO UPDATE SET attempts=auth_rate_limits.attempts+1
                   RETURNING attempts""",
                (digest, started, expires),
            ).fetchone()
        return bool(row and row["attempts"] <= limit)

    def clear(self, bucket: str, subject: str) -> None:
        with self.database.connect() as connection:
            connection.execute("DELETE FROM auth_rate_limits WHERE key_digest=?", (self._digest(bucket, subject),))
