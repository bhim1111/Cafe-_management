import base64
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.mail.backends.base import BaseEmailBackend


class ResendEmailBackend(BaseEmailBackend):
    api_url = "https://api.resend.com/emails"

    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently, **kwargs)
        self.api_key = getattr(settings, "RESEND_API_KEY", "")
        if not self.api_key:
            raise ImproperlyConfigured("RESEND_API_KEY is required for the Resend email backend.")

    def _payload_for(self, message):
        payload = {
            "from": message.from_email,
            "to": message.to,
            "subject": message.subject,
        }
        if message.cc:
            payload["cc"] = message.cc
        if message.bcc:
            payload["bcc"] = message.bcc
        if message.reply_to:
            payload["reply_to"] = message.reply_to
        if message.extra_headers:
            payload["headers"] = {
                key: value
                for key, value in message.extra_headers.items()
                if key.lower() not in {"from", "to", "cc", "bcc", "subject"}
            }

        if message.content_subtype == "html":
            payload["html"] = message.body
        else:
            payload["text"] = message.body

        for content, mimetype in getattr(message, "alternatives", ()):
            if mimetype == "text/html":
                payload["html"] = content
            elif mimetype == "text/plain":
                payload["text"] = content

        attachments = []
        for attachment in message.attachments:
            if hasattr(attachment, "filename"):
                filename = attachment.filename
                content = attachment.content
                content_type = attachment.mimetype
            else:
                filename, content, content_type = attachment
            if isinstance(content, str):
                content = content.encode(message.encoding or "utf-8")
            attachments.append(
                {
                    "filename": filename,
                    "content": base64.b64encode(content).decode("ascii"),
                    "content_type": content_type,
                }
            )
        if attachments:
            payload["attachments"] = attachments
        return payload

    def _send(self, message):
        request = Request(
            self.api_url,
            data=json.dumps(self._payload_for(message)).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                # Resend's firewall answers Python's default User-Agent with 403 "error code: 1010".
                "User-Agent": "django-email-backend/1.0",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=settings.EMAIL_TIMEOUT) as response:
                response.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise OSError(f"Resend rejected the email (HTTP {exc.code}): {detail}") from exc
        except URLError as exc:
            raise OSError(f"Could not connect to the Resend email API: {exc.reason}") from exc

    def send_messages(self, email_messages):
        sent = 0
        for message in email_messages:
            try:
                self._send(message)
            except OSError:
                if not self.fail_silently:
                    raise
            else:
                sent += 1
        return sent
