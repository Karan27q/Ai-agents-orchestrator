"""
Transactional email delivery for verification, password resets, and team invites.

Supports:
  - Resend HTTP API (``RESEND_API_KEY``)
  - Standard SMTP (``SMTP_HOST``, ``SMTP_PORT``, ``SMTP_USER``, ``SMTP_PASSWORD``)
  - Development fallback logging when ``ENV=development`` and no provider is configured.
"""

from email.message import EmailMessage
import os
import smtplib
from typing import Optional

import httpx


def _is_dev() -> bool:
    return os.getenv("ENV", "development").strip().lower() == "development"


def _app_base_url() -> str:
    return os.getenv("APP_BASE_URL", "http://localhost:8000").rstrip("/")


def _from_address() -> str:
    return os.getenv("EMAIL_FROM", "no-reply@ai-orchestrator.local").strip()


def is_configured() -> bool:
    return bool(os.getenv("RESEND_API_KEY", "").strip() or os.getenv("SMTP_HOST", "").strip())


def send_email(
    to_email: str,
    subject: str,
    text_body: str,
    html_body: Optional[str] = None,
) -> bool:
    """Send an email via Resend or SMTP. Returns True if delivered."""
    resend_key = os.getenv("RESEND_API_KEY", "").strip()
    from_addr = _from_address()

    if resend_key:
        payload = {
            "from": from_addr,
            "to": [to_email],
            "subject": subject,
            "text": text_body,
        }
        if html_body:
            payload["html"] = html_body
        resp = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_key}"},
            json=payload,
            timeout=10.0,
        )
        if not resp.is_success:
            raise RuntimeError(f"Resend API error {resp.status_code}: {resp.text[:200]}")
        return True

    smtp_host = os.getenv("SMTP_HOST", "").strip()
    if smtp_host:
        smtp_port = int(os.getenv("SMTP_PORT", "587"))
        smtp_user = os.getenv("SMTP_USER", "").strip()
        smtp_pass = os.getenv("SMTP_PASSWORD", "").strip()
        use_tls = os.getenv("SMTP_TLS", "true").strip().lower() in {"1", "true", "yes"}

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = from_addr
        msg["To"] = to_email
        msg.set_content(text_body)
        if html_body:
            msg.add_alternative(html_body, subtype="html")

        with smtplib.SMTP(smtp_host, smtp_port, timeout=10.0) as server:
            if use_tls:
                server.starttls()
            if smtp_user and smtp_pass:
                server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        return True

    if os.getenv("REQUIRE_EMAIL_DELIVERY", "").strip().lower() in {"1", "true", "yes"}:
        raise RuntimeError("No email provider configured (set RESEND_API_KEY or SMTP_HOST).")
    return False


def send_verification_email(to_email: str, token: str, user_id: Optional[int] = None) -> bool:
    verify_url = f"{_app_base_url()}/#/verify-email?token={token}"
    delivered = send_email(
        to_email=to_email,
        subject="Verify your AI Orchestrator email",
        text_body=(
            f"Welcome to AI Orchestrator.\n\n"
            f"Verify your email address using this token or link:\n"
            f"{verify_url}\n\nToken: {token}\n"
        ),
    )
    if not delivered:
        if _is_dev():
            print(f"[DEV] Email verification token generated for user_id={user_id}: {token}")
        else:
            print(f"[MAILER] WARNING: verification email not sent for {to_email}; configure RESEND_API_KEY or SMTP_HOST.")
    return delivered


def send_password_reset_email(to_email: str, token: str, user_id: Optional[int] = None) -> bool:
    reset_url = f"{_app_base_url()}/#/reset-password?token={token}"
    delivered = send_email(
        to_email=to_email,
        subject="Reset your AI Orchestrator password",
        text_body=(
            f"A password reset was requested for your account.\n\n"
            f"Reset link: {reset_url}\n\nToken: {token}\n"
            f"If you did not request this, you can safely ignore this email."
        ),
    )
    if not delivered:
        if _is_dev():
            print(f"[DEV] Password reset token generated for user_id={user_id}: {token}")
        else:
            print(f"[MAILER] WARNING: password reset email not sent for {to_email}; configure RESEND_API_KEY or SMTP_HOST.")
    return delivered
