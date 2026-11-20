"""Plain-text transactional mail. Prints to stdout when SMTP_HOST is empty (local dev)."""

from __future__ import annotations

import asyncio
import os
import smtplib
import ssl
from email.message import EmailMessage


def _send_smtp(to: str, subject: str, text: str) -> None:
    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "587") or 587)
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("SMTP_FROM", "").strip() or user
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    message.set_content(text)
    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context, timeout=20) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(message)
        return
    with smtplib.SMTP(host, port, timeout=20) as smtp:
        smtp.starttls(context=context)
        if user:
            smtp.login(user, password)
        smtp.send_message(message)


async def send_mail(to: str, subject: str, text: str) -> None:
    if not os.environ.get("SMTP_HOST", "").strip():
        print(f"--- mail (SMTP_HOST unset) ---\nTo: {to}\nSubject: {subject}\n\n{text}\n--- end mail ---")
        return
    await asyncio.to_thread(_send_smtp, to, subject, text)
