"""Email sending: Microsoft Graph (production) or console (development).

Graph setup: an Entra ID app registration with the *application* permission Mail.Send
(admin consent), restricted to the sender mailbox with an Exchange Application Access Policy.
"""
import base64
import logging
from dataclasses import dataclass, field

import httpx
import msal

from ..config import settings

log = logging.getLogger("mailer")

# In-memory record of sent mail, used by the console backend and tests.
OUTBOX: list["Email"] = []


@dataclass
class Attachment:
    filename: str
    content: bytes
    mime: str
    content_id: str | None = None  # set to embed inline (cid:...)


@dataclass
class Email:
    to: list[str]
    subject: str
    html: str
    attachments: list[Attachment] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)


class MailError(RuntimeError):
    pass


_token_cache: dict = {}


def _graph_token() -> str:
    app = _token_cache.get("app")
    if app is None:
        app = msal.ConfidentialClientApplication(
            settings.azure_client_id,
            authority=f"https://login.microsoftonline.com/{settings.azure_tenant_id}",
            client_credential=settings.azure_client_secret,
        )
        _token_cache["app"] = app
    result = app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
    if "access_token" not in result:
        raise MailError(f"Could not get Graph token: {result.get('error_description', result)}")
    return result["access_token"]


def _send_graph(email: Email) -> None:
    if not settings.mail_sender:
        raise MailError("MAIL_SENDER is not configured.")
    message = {
        "subject": email.subject,
        "body": {"contentType": "HTML", "content": email.html},
        "toRecipients": [{"emailAddress": {"address": a}} for a in email.to],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in email.cc],
        "attachments": [
            {
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": a.filename,
                "contentType": a.mime,
                "contentBytes": base64.b64encode(a.content).decode("ascii"),
                **({"contentId": a.content_id, "isInline": True} if a.content_id else {}),
            }
            for a in email.attachments
        ],
    }
    url = f"https://graph.microsoft.com/v1.0/users/{settings.mail_sender}/sendMail"
    resp = httpx.post(url, json={"message": message, "saveToSentItems": True},
                      headers={"Authorization": f"Bearer {_graph_token()}"}, timeout=30)
    if resp.status_code >= 300:
        raise MailError(f"Graph sendMail failed ({resp.status_code}): {resp.text[:300]}")


def _attach_brand_logo(email: Email) -> None:
    if "cid:brandlogo" not in email.html or any(a.content_id == "brandlogo" for a in email.attachments):
        return
    from pathlib import Path
    logo = Path(__file__).resolve().parent.parent / "static" / settings.brand_logo
    if logo.is_file():
        email.attachments.insert(0, Attachment("logo.png", logo.read_bytes(), "image/png", content_id="brandlogo"))
    else:
        email.html = email.html.replace('src="cid:brandlogo"', 'src=""')


def send(email: Email) -> bool:
    """Send an email. Returns True on success; failures are logged, never raised to the user flow."""
    _attach_brand_logo(email)
    OUTBOX.append(email)
    try:
        if settings.mail_backend == "graph":
            _send_graph(email)
        else:
            log.info("[console mail] to=%s subject=%s attachments=%s", email.to, email.subject,
                     [a.filename for a in email.attachments])
        return True
    except Exception as exc:  # noqa: BLE001
        log.exception("Email to %s failed: %s", email.to, exc)
        return False
