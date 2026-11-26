from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_path: Path
    database_url: str | None = None
    host: str = "127.0.0.1"
    port: int = 8765
    bootstrap_secret: str | None = None
    token_pepper: str = ""
    base_path: str = ""
    allow_registration: bool = False
    secure_cookies: bool = True
    session_hours: int = 168
    public_url: str | None = None
    github_client_id: str | None = None
    github_client_secret: str | None = None
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = None
    oidc_label: str = "OpenID Connect"
    backup_status_file: Path | None = None
    backup_max_age_hours: int = 36
    offsite_backup_status_file: Path | None = None
    offsite_backup_max_age_hours: int = 36
    auto_migrate: bool = True
    email_smtp_host: str = "smtp.timeweb.ru"
    email_smtp_port: int = 465
    email_smtp_user: str | None = None
    email_smtp_password: str | None = None
    email_from: str | None = None
    email_from_name: str = "Continuara"
    email_code_ttl_minutes: int = 10
    yookassa_test_shop_id: str | None = None
    yookassa_test_secret_key: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> "Settings":
        raw_base_path = os.getenv("CMH_BASE_PATH", "").strip()
        base_path = f"/{raw_base_path.strip('/')}" if raw_base_path.strip("/") else ""
        return cls(
            database_path=Path(os.getenv("CMH_DATABASE_PATH", "./data/codex-memory-hub.db")),
            database_url=os.getenv("CMH_DATABASE_URL") or None,
            host=os.getenv("CMH_HOST", "127.0.0.1"),
            port=int(os.getenv("CMH_PORT", "8765")),
            bootstrap_secret=os.getenv("CMH_BOOTSTRAP_SECRET") or None,
            token_pepper=os.getenv("CMH_TOKEN_PEPPER", ""),
            base_path=base_path,
            allow_registration=os.getenv("CMH_ALLOW_REGISTRATION", "false").lower() in {"1", "true", "yes", "on"},
            secure_cookies=os.getenv("CMH_SECURE_COOKIES", "true").lower() not in {"0", "false", "no", "off"},
            session_hours=int(os.getenv("CMH_SESSION_HOURS", "168")),
            public_url=(os.getenv("CMH_PUBLIC_URL") or "").rstrip("/") or None,
            github_client_id=os.getenv("CMH_GITHUB_CLIENT_ID") or None,
            github_client_secret=os.getenv("CMH_GITHUB_CLIENT_SECRET") or None,
            oidc_issuer=(os.getenv("CMH_OIDC_ISSUER") or "").rstrip("/") or None,
            oidc_client_id=os.getenv("CMH_OIDC_CLIENT_ID") or None,
            oidc_client_secret=os.getenv("CMH_OIDC_CLIENT_SECRET") or None,
            oidc_label=os.getenv("CMH_OIDC_LABEL", "OpenID Connect")[:80],
            backup_status_file=Path(os.environ["CMH_BACKUP_STATUS_FILE"]) if os.getenv("CMH_BACKUP_STATUS_FILE") else None,
            backup_max_age_hours=int(os.getenv("CMH_BACKUP_MAX_AGE_HOURS", "36")),
            offsite_backup_status_file=Path(os.environ["CMH_OFFSITE_BACKUP_STATUS_FILE"]) if os.getenv("CMH_OFFSITE_BACKUP_STATUS_FILE") else None,
            offsite_backup_max_age_hours=int(os.getenv("CMH_OFFSITE_BACKUP_MAX_AGE_HOURS", "36")),
            auto_migrate=os.getenv("CMH_AUTO_MIGRATE", "true").lower() in {"1", "true", "yes", "on"},
            email_smtp_host=os.getenv("EMAIL_SMTP_HOST", "smtp.timeweb.ru"),
            email_smtp_port=int(os.getenv("EMAIL_SMTP_PORT", "465")),
            email_smtp_user=os.getenv("EMAIL_SMTP_AUTH_USER") or None,
            email_smtp_password=os.getenv("EMAIL_SMTP_AUTH_PASSWORD") or None,
            email_from=os.getenv("EMAIL_FROM") or os.getenv("EMAIL_SMTP_AUTH_USER") or None,
            email_from_name=os.getenv("EMAIL_FROM_NAME", "Continuara")[:100],
            email_code_ttl_minutes=max(2, min(30, int(os.getenv("EMAIL_CODE_TTL_MINUTES", "10")))),
            yookassa_test_shop_id=os.getenv("CMH_YOOKASSA_TEST_SHOP_ID") or None,
            yookassa_test_secret_key=os.getenv("CMH_YOOKASSA_TEST_SECRET_KEY") or None,
        )
