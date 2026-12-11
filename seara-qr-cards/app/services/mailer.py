"""Email sending backends (MAIL_BACKEND):

- console: print to the log (default, for local testing)
- graph:   Microsoft 365 via Graph API, app permission set up by IT (recommended for production)
- mailbox: Microsoft 365 via Graph API, using a mailbox an HR admin connected once ("Connect mailbox")
- resend:  Resend email API over HTTPS (works on all Railway plans; good for testing)
- smtp:    any SMTP account, e.g. Gmail with an App Password (blocked on Railway Trial/Hobby)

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


def _send_graph(email: Email, token: str | None = None) -> None:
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
                      headers={"Authorization": f"Bearer {token or _graph_token()}"}, timeout=30)
    if resp.status_code >= 300:
        raise MailError(f"Graph sendMail failed ({resp.status_code}): {resp.text[:300]}")


def _from_header() -> str:
    sender = settings.mail_sender or settings.smtp_username
    if not sender:
        raise MailError("MAIL_SENDER is not configured.")
    name = settings.mail_sender_name or f"{settings.company_name} HR"
    from email.utils import formataddr
    return formataddr((name, sender))


def _send_smtp(email: Email) -> None:
    import smtplib
    import ssl
    from email.message import EmailMessage
    if not settings.smtp_host:
        raise MailError("SMTP_HOST is not configured.")
    msg = EmailMessage()
    msg["Subject"] = email.subject
    msg["From"] = _from_header()
    msg["To"] = ", ".join(email.to)
    if email.cc:
        msg["Cc"] = ", ".join(email.cc)
    msg.set_content("This email needs an HTML-capable email app to display correctly.")
    msg.add_alternative(email.html, subtype="html")
    html_part = msg.get_payload()[-1]
    for a in email.attachments:
        maintype, _, subtype = a.mime.partition("/")
        if a.content_id:
            html_part.add_related(a.content, maintype=maintype, subtype=subtype or "octet-stream",
                                  cid=f"<{a.content_id}>", filename=a.filename)
    for a in email.attachments:
        if not a.content_id:
            maintype, _, subtype = a.mime.partition("/")
            msg.add_attachment(a.content, maintype=maintype, subtype=subtype or "octet-stream", filename=a.filename)
    ctx = ssl.create_default_context()
    if settings.smtp_port == 465:
        server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=ctx, timeout=30)
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30)
        server.starttls(context=ctx)
    with server:
        if settings.smtp_username:
            server.login(settings.smtp_username, settings.smtp_password)
        server.send_message(msg)


def _send_resend(email: Email) -> None:
    if not settings.resend_api_key:
        raise MailError("RESEND_API_KEY is not configured.")
    payload = {
        "from": _from_header(),
        "to": email.to,
        "subject": email.subject,
        "html": email.html,
        "attachments": [
            {"filename": a.filename, "content": base64.b64encode(a.content).decode("ascii"),
             "content_type": a.mime, **({"content_id": a.content_id} if a.content_id else {})}
            for a in email.attachments
        ],
    }
    if email.cc:
        payload["cc"] = email.cc
    resp = httpx.post("https://api.resend.com/emails", json=payload, timeout=30,
                      headers={"Authorization": f"Bearer {settings.resend_api_key}"})
    if resp.status_code >= 300:
        raise MailError(f"Resend failed ({resp.status_code}): {resp.text[:300]}")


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
        elif settings.mail_backend == "mailbox":
            from . import mailbox
            token, conn_id = mailbox.access_token()
            try:
                _send_graph(email, token=token)
            except MailError as exc:
                mailbox.record_failure(str(exc))
                raise
            mailbox.mark_sent(conn_id)
        elif settings.mail_backend == "smtp":
            _send_smtp(email)
        elif settings.mail_backend == "resend":
            _send_resend(email)
        else:
            log.info("[console mail] to=%s subject=%s attachments=%s", email.to, email.subject,
                     [a.filename for a in email.attachments])
        if settings.mail_backend in ("graph", "mailbox", "smtp", "resend"):
            log.info("Email sent via %s to %s: %s", settings.mail_backend, email.to, email.subject)
        return True
    except Exception as exc:  # noqa: BLE001
        log.exception("Email to %s via %s FAILED: %s", email.to, settings.mail_backend, exc)
        return False
