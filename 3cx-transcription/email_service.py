"""Email service via SendGrid Web API.

Replaces smtplib (blocked on DigitalOcean) with HTTPS calls to
https://api.sendgrid.com/v3/mail/send (port 443).

Two main emails per call:
  send_summary_email()    — Email 1: HTML call summary
  send_transcript_email() — Email 2: HTML conversation bubbles

Plus admin alert helpers.

Note: _send() and _send_plain() are synchronous (httpx).
      The async admin alert helpers run them in a thread executor
      so they don't block the FastAPI event loop.
"""
import asyncio
import logging
import uuid
from typing import Optional

import httpx

from api.config import settings
from api.services.parser import ParsedRecording

logger = logging.getLogger(__name__)

SENDGRID_API_URL = "https://api.sendgrid.com/v3/mail/send"


def _sendgrid_headers() -> dict:
    return {
        "Authorization": f"Bearer {settings.SENDGRID_API_KEY}",
        "Content-Type": "application/json",
    }


class _SendGridAuthError(Exception):
    """401/403 from SendGrid — bad API key, non-retryable."""


class _SendGridRecipientError(Exception):
    """Permanent recipient rejection — maps to SMTPRecipientsRefused behaviour."""


def _raise_for_sendgrid_status(resp: httpx.Response, to: str) -> None:
    """Raise typed exceptions matching the worker's existing error handling."""
    if resp.status_code == 202:
        return  # success

    body = resp.text
    code = resp.status_code

    if code in (401, 403):
        logger.error("SendGrid auth error %s: %s", code, body)
        raise _SendGridAuthError(f"SendGrid auth failed ({code}): {body}")

    if code == 400:
        # Treat invalid recipient as permanent failure
        if "invalid" in body.lower() or "does not exist" in body.lower():
            logger.error("SendGrid permanent recipient rejection for %s: %s", to, body)
            raise _SendGridRecipientError(f"Recipient rejected by SendGrid: {to} — {body}")
        logger.error("SendGrid 400 error sending to %s: %s", to, body)
        raise Exception(f"SendGrid 400: {body}")

    if code == 429:
        logger.warning("SendGrid rate limit hit sending to %s", to)
        raise Exception(f"SendGrid rate limited (429): {body}")

    # 5xx and anything else — retryable
    logger.error("SendGrid error %s sending to %s: %s", code, to, body)
    raise Exception(f"SendGrid error {code}: {body}")


def _send(to: str, subject: str, html_body: str, text_fallback: str = "") -> str:
    """Send HTML email via SendGrid. Returns a synthetic message ID for logging."""
    content = []
    if text_fallback:
        content.append({"type": "text/plain", "value": text_fallback})
    content.append({"type": "text/html", "value": html_body})

    payload: dict = {
        "personalizations": [{"to": [{"email": to}]}],
        "from": {
            "email": settings.GMAIL_ADDRESS,
            "name": settings.EMAIL_FROM_NAME,
        },
        "subject": subject,
        "content": content,
    }
    if settings.REPLY_TO_EMAIL:
        payload["reply_to"] = {"email": settings.REPLY_TO_EMAIL}

    try:
        resp = httpx.post(
            SENDGRID_API_URL,
            headers=_sendgrid_headers(),
            json=payload,
            timeout=15,
        )
        _raise_for_sendgrid_status(resp, to)
        message_id = f"sg-{uuid.uuid4().hex[:12]}"
        logger.info("Email sent to %s — MessageID=%s subject=%r", to, message_id, subject)
        return message_id
    except (_SendGridAuthError, _SendGridRecipientError):
        raise
    except httpx.HTTPError as exc:
        logger.error("SendGrid HTTP error sending to %s: %s", to, exc)
        raise
    except Exception as exc:
        logger.error("Failed to send email to %s: %s", to, exc)
        raise


def _send_plain(to: str, subject: str, text_body: str) -> str:
    """Send plain-text email via SendGrid (used for admin alerts)."""
    payload: dict = {
        "personalizations": [{"to": [{"email": to}]}],
        "from": {
            "email": settings.GMAIL_ADDRESS,
            "name": settings.EMAIL_FROM_NAME,
        },
        "subject": subject,
        "content": [{"type": "text/plain", "value": text_body}],
    }
    if settings.REPLY_TO_EMAIL:
        payload["reply_to"] = {"email": settings.REPLY_TO_EMAIL}

    try:
        resp = httpx.post(
            SENDGRID_API_URL,
            headers=_sendgrid_headers(),
            json=payload,
            timeout=15,
        )
        _raise_for_sendgrid_status(resp, to)
        return f"sg-{uuid.uuid4().hex[:12]}"
    except Exception as exc:
        logger.error("Failed to send plain email to %s: %s", to, exc)
        raise


# ── Email 1: HTML Summary ─────────────────────────────────────────────────────

def send_summary_email(recipient_email: str, subject: str, html_body: str) -> str:
    """
    Send Email 1 — the HTML call summary.

    Args:
        recipient_email: matched user's email
        subject: output of generate_subject_line()
        html_body: output of generate_html_summary() — full HTML document

    Returns:
        Synthetic message ID string for logging
    """
    text_fallback = (
        "Your call summary is attached as HTML. "
        "Please view this email in an HTML-capable email client."
    )
    return _send(recipient_email, subject, html_body, text_fallback)


# ── Email 2: HTML Conversation Transcript ─────────────────────────────────────

def send_transcript_email(recipient_email: str, subject: str, html_body: str) -> str:
    """
    Send Email 2 — the HTML conversation transcript (chat bubbles).

    Args:
        recipient_email: matched user's email
        subject: same subject as Email 1
        html_body: output of generate_transcript_html()

    Returns:
        Synthetic message ID string for logging
    """
    text_fallback = (
        "Your call transcript is attached as HTML. "
        "Please view this email in an HTML-capable email client."
    )
    return _send(recipient_email, subject, html_body, text_fallback)


# ── Admin Alerts ──────────────────────────────────────────────────────────────

async def send_admin_alert_unmatched(object_name: str, parsed: Optional[ParsedRecording]) -> None:
    """Alert admin when a recording cannot be matched to a user."""
    if not settings.ADMIN_EMAIL:
        logger.warning("ADMIN_EMAIL not configured — cannot send unmatched alert")
        return

    name = parsed.user_name if parsed else "Unknown"
    ext = parsed.folder_extension if parsed else "Unknown"

    subject = "Unmatched 3CX Recording — Action Required"
    body = (
        f"A new recording could not be matched to a user.\n\n"
        f"File:\n  {object_name}\n\n"
        f"Extracted Name:\n  {name}\n\n"
        f"Extracted Extension:\n  {ext}\n\n"
        f"Required Action:\n"
        f"  Add this user in the admin dashboard or correct their extension.\n\n"
        f"Dashboard: {settings.APP_URL}/admin/users\n"
    )
    try:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _send_plain, settings.ADMIN_EMAIL, subject, body)
    except Exception as exc:
        logger.error("Failed to send unmatched alert to admin: %s", exc)


async def send_admin_alert_parser_failure(object_name: str) -> None:
    """Alert admin when filename parsing fails."""
    if not settings.ADMIN_EMAIL:
        return
    subject = "3CX Recording Parser Failure"
    body = (
        f"A recording filename could not be parsed.\n\n"
        f"File:\n  {object_name}\n\n"
        f"The system could not extract extension, name, or phone number from this path.\n"
        f"Please check the recording filename format.\n\n"
        f"Dashboard: {settings.APP_URL}/admin/jobs\n"
    )
    try:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _send_plain, settings.ADMIN_EMAIL, subject, body)
    except Exception as exc:
        logger.error("Failed to send parser failure alert: %s", exc)


async def send_admin_alert_job_failed(job) -> None:
    """Alert admin when a job fails after all retries."""
    if not settings.ADMIN_EMAIL:
        return
    subject = f"3CX Recording Job Failed — {job.gcs_object_name}"
    body = (
        f"A recording job has failed after all retry attempts.\n\n"
        f"Job ID:       {job.id}\n"
        f"File:         {job.gcs_object_name}\n"
        f"Status:       {job.status}\n"
        f"Retry Count:  {job.retry_count}\n"
        f"Error:        {job.error_message or 'No error message recorded'}\n\n"
        f"Dashboard: {settings.APP_URL}/admin/jobs\n"
    )
    try:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _send_plain, settings.ADMIN_EMAIL, subject, body)
    except Exception as exc:
        logger.error("Failed to send job failed alert: %s", exc)


def send_admin_alert_bad_recipient(job, bad_email: str) -> None:
    """Alert admin when a recipient email is permanently rejected by SMTP.

    Called synchronously from the worker — no asyncio wrapper needed.
    """
    if not settings.ADMIN_EMAIL:
        logger.warning("ADMIN_EMAIL not configured — cannot send bad-recipient alert")
        return
    subject = f"3CX — Bad Recipient Email: {bad_email}"
    body = (
        f"A recording job could not be delivered because the recipient email was rejected.\n\n"
        f"Job ID:         {job.id}\n"
        f"File:           {job.gcs_object_name}\n"
        f"Bad Email:      {bad_email}\n"
        f"Error:          {job.error_message or 'SMTP recipients refused'}\n\n"
        f"Required Action:\n"
        f"  Fix the email address in the Users page, then use the Retry button on the job.\n"
        f"  All calls for this user are stored and will be re-sent once the email is corrected.\n\n"
        f"Users page:  {settings.APP_URL}/admin/users\n"
        f"Job detail:  {settings.APP_URL}/admin/jobs/{job.id}\n"
    )
    try:
        _send_plain(settings.ADMIN_EMAIL, subject, body)
    except Exception as exc:
        logger.error("Failed to send bad-recipient alert to admin: %s", exc)


def send_test_email(recipient_email: str, recipient_name: str) -> str:
    """Send a test HTML email to verify delivery for a user."""
    subject = "Test Email — 3CX Transcription System"
    html_body = f"""<!DOCTYPE html>
<html>
<body style="background-color:#f0f4f8;margin:0;padding:0;">
  <div style="background-color:#ffffff;max-width:680px;margin:36px auto;border-radius:12px;
              box-shadow:0 2px 12px rgba(0,0,0,0.08);padding:28px 20px;
              font-family:Arial,Helvetica,sans-serif;color:#1d1d1f;line-height:1.45;">
    <div style="background:#fff3cd;border:1px solid #ffc107;border-radius:8px;padding:12px 16px;margin-bottom:20px;">
      <b style="color:#856404;">&#9888; THIS IS A TEST EMAIL</b>
    </div>
    <p>This is a test email sent from the <b>3CX Transcription System</b> admin dashboard.</p>
    <table style="width:100%;border-collapse:collapse;margin:16px 0;">
      <tr><td style="padding:6px 0;color:#555;width:120px;">Recipient:</td><td style="padding:6px 0;"><b>{recipient_name}</b></td></tr>
      <tr><td style="padding:6px 0;color:#555;">Email:</td><td style="padding:6px 0;">{recipient_email}</td></tr>
    </table>
    <p style="color:#555;font-size:14px;">
      If you received this, email delivery is working correctly for this user.<br>
      Real call summaries and transcripts will appear in this format after each call is processed.
    </p>
    <hr style="border:none;border-top:1px solid #e5e7eb;margin:20px 0;">
    <p style="color:#aaa;font-size:12px;">3CX Transcription System &mdash; Admin Dashboard</p>
  </div>
</body>
</html>"""
    return _send(recipient_email, subject, html_body, "This is a test email from the 3CX Transcription System.")
