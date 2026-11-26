from __future__ import annotations

from email.message import EmailMessage
from html import escape
import smtplib
import ssl

from .config import Settings


class EmailDelivery:
    def __init__(self, settings: Settings):
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return bool(self.settings.email_smtp_user and self.settings.email_smtp_password and self.settings.email_from)

    def send_login_code(self, recipient: str, code: str, expires_minutes: int) -> None:
        if not self.enabled:
            raise RuntimeError("Email delivery is not configured")
        message = EmailMessage()
        message["Subject"] = f"{code} — код входа в Continuara"
        message["From"] = f"{self.settings.email_from_name} <{self.settings.email_from}>"
        message["To"] = recipient
        message["Auto-Submitted"] = "auto-generated"
        message.set_content(
            f"Код входа в Continuara: {code}\n\n"
            f"Он действует {expires_minutes} минут и может быть использован один раз.\n"
            "Если вы не запрашивали вход, просто проигнорируйте письмо."
        )
        message.add_alternative(
            "<!doctype html><html><body style=\"font-family:Arial,sans-serif;color:#1f2d27\">"
            "<div style=\"max-width:520px;margin:auto;padding:32px\">"
            "<h1 style=\"font-size:24px\">Вход в Continuara</h1>"
            f"<p>Ваш одноразовый код:</p><p style=\"font-size:34px;font-weight:700;letter-spacing:8px\">{code}</p>"
            f"<p>Код действует {expires_minutes} минут и может быть использован один раз.</p>"
            "<p style=\"color:#66736d\">Если вы не запрашивали вход, ничего делать не нужно.</p>"
            "</div></body></html>",
            subtype="html",
        )
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(self.settings.email_smtp_host, self.settings.email_smtp_port, timeout=15, context=context) as client:
            client.login(self.settings.email_smtp_user, self.settings.email_smtp_password)
            client.send_message(message)

    def send_project_invitation(self, recipient: str, invite_url: str, project_name: str, inviter_name: str, role: str, expires_at: str) -> None:
        if not self.enabled:
            raise RuntimeError("Email delivery is not configured")
        message = EmailMessage()
        message["Subject"] = f"Приглашение в проект {project_name} — Continuara"
        message["From"] = f"{self.settings.email_from_name} <{self.settings.email_from}>"
        message["To"] = recipient
        message["Auto-Submitted"] = "auto-generated"
        message.set_content(f"{inviter_name} приглашает вас в проект «{project_name}» с ролью {role}.\n\nОткрыть приглашение: {invite_url}\n\nСсылка одноразовая и действует до {expires_at}.")
        safe_project, safe_inviter, safe_role, safe_url, safe_expiry = map(escape, (project_name, inviter_name, role, invite_url, expires_at))
        message.add_alternative("<!doctype html><html><body style=\"font-family:Arial,sans-serif;color:#1f2d27\"><div style=\"max-width:560px;margin:auto;padding:32px\">" f"<h1>Проект «{safe_project}»</h1><p>{safe_inviter} приглашает вас работать в Continuara.</p><p>Роль: <strong>{safe_role}</strong></p><p><a href=\"{safe_url}\" style=\"display:inline-block;padding:12px 18px;background:#195c43;color:white;text-decoration:none;border-radius:8px\">Принять приглашение</a></p><p style=\"color:#66736d\">Ссылка одноразовая и действует до {safe_expiry}.</p></div></body></html>", subtype="html")
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(self.settings.email_smtp_host, self.settings.email_smtp_port, timeout=15, context=context) as client:
            client.login(self.settings.email_smtp_user, self.settings.email_smtp_password)
            client.send_message(message)
