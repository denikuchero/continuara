from datetime import datetime, timedelta, timezone

from codex_memory_hub.db import create_database
from codex_memory_hub.rate_limit import SharedRateLimiter


def test_rate_limit_is_shared_hashed_and_expires(tmp_path):
    database = create_database(tmp_path / "shared.db")
    database.initialize()
    first = SharedRateLimiter(database, "pepper")
    second = SharedRateLimiter(database, "pepper")
    now = datetime(2026, 9, 2, tzinfo=timezone.utc)

    assert first.consume("login", "127.0.0.1:person", limit=2, window_seconds=300, now=now)
    assert second.consume("login", "127.0.0.1:person", limit=2, window_seconds=300, now=now)
    assert not first.consume("login", "127.0.0.1:person", limit=2, window_seconds=300, now=now)

    with database.connect() as connection:
        row = connection.execute("SELECT key_digest,attempts FROM auth_rate_limits").fetchone()
    assert row["attempts"] == 3
    assert "person" not in row["key_digest"]

    later = now + timedelta(seconds=301)
    assert second.consume("login", "127.0.0.1:person", limit=2, window_seconds=300, now=later)


def test_success_can_clear_only_its_bucket(tmp_path):
    database = create_database(tmp_path / "clear.db")
    database.initialize()
    limiter = SharedRateLimiter(database, "pepper")

    assert limiter.consume("login", "client:person", limit=1, window_seconds=300)
    assert limiter.consume("register", "client:person", limit=1, window_seconds=300)
    limiter.clear("login", "client:person")
    assert limiter.consume("login", "client:person", limit=1, window_seconds=300)
    assert not limiter.consume("register", "client:person", limit=1, window_seconds=300)
