"""'Connect mailbox' - send email from a Microsoft 365 mailbox via delegated Microsoft Graph.

How it works
- An HR admin clicks "Connect mailbox" and signs in with Microsoft once (as the Ecard mailbox itself,
  or as their own account that has "Send as" on Ecard) and accepts the permission prompt.
- Microsoft returns tokens. We keep only the MSAL token cache (incl. refresh token), encrypted with a key
  derived from SECRET_KEY. No password is stored.
- Every email is sent with POST /users/{MAIL_SENDER}/sendMail, using a fresh access token from the cache.

Graph delegated permissions needed on the app registration: Mail.Send, Mail.Send.Shared, User.Read
(offline_access is added automatically).
"""
import base64
import hashlib
import logging

import msal
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import SessionLocal
from ..models import MailboxConnection, utcnow

log = logging.getLogger("mailbox")

SCOPES = ["Mail.Send", "Mail.Send.Shared", "User.Read"]
CALLBACK_PATH = "/auth/mailbox-callback"


class MailboxError(RuntimeError):
    pass


def _fernet() -> Fernet:
    key = hashlib.sha256(("mailbox:" + settings.secret_key).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode()


def _decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise MailboxError("Stored mailbox connection can't be read (SECRET_KEY changed?). Reconnect the mailbox.") from exc


def _app(cache: msal.SerializableTokenCache | None = None) -> msal.ConfidentialClientApplication:
    if not (settings.azure_tenant_id and settings.azure_client_id and settings.azure_client_secret):
        raise MailboxError("Microsoft 365 isn't configured. Set AZURE_TENANT_ID, AZURE_CLIENT_ID and AZURE_CLIENT_SECRET.")
    return msal.ConfidentialClientApplication(
        settings.azure_client_id,
        authority=f"https://login.microsoftonline.com/{settings.azure_tenant_id}",
        client_credential=settings.azure_client_secret,
        token_cache=cache,
    )


def redirect_uri() -> str:
    return f"{settings.base_url}{CALLBACK_PATH}"


def start_connect(login_hint: str | None = None) -> dict:
    """Return the MSAL auth-code flow (store it in the session; redirect the user to flow['auth_uri'])."""
    return _app().initiate_auth_code_flow(SCOPES, redirect_uri=redirect_uri(), login_hint=login_hint or None,
                                          prompt="select_account")


def finish_connect(db: Session, flow: dict, query_params: dict, connected_by: str) -> MailboxConnection:
    cache = msal.SerializableTokenCache()
    try:
        result = _app(cache).acquire_token_by_auth_code_flow(flow, query_params)
    except ValueError as exc:
        raise MailboxError("The Microsoft sign-in session expired. Please try again.") from exc
    if "error" in result:
        desc = result.get("error_description", result["error"])
        if "AADSTS65001" in desc or "consent" in desc.lower():
            desc = "Your company requires an administrator to approve this app (admin consent). Ask IT to grant consent. " + desc
        raise MailboxError(desc[:500])
    claims = result.get("id_token_claims") or {}
    if claims.get("tid") and claims.get("tid") != settings.azure_tenant_id:
        raise MailboxError("That account belongs to a different Microsoft 365 organisation.")
    account = (claims.get("preferred_username") or claims.get("email") or "").lower()
    for old in db.scalars(select(MailboxConnection)).all():
        db.delete(old)
    conn = MailboxConnection(account_email=account, token_cache_encrypted=_encrypt(cache.serialize()),
                             connected_by=connected_by)
    db.add(conn)
    db.commit()
    return conn


def current(db: Session) -> MailboxConnection | None:
    return db.scalar(select(MailboxConnection).order_by(MailboxConnection.connected_at.desc()))


def disconnect(db: Session) -> None:
    for c in db.scalars(select(MailboxConnection)).all():
        db.delete(c)
    db.commit()


def access_token() -> tuple[str, int]:
    """Fresh access token for sending, refreshing silently. Returns (token, connection id)."""
    with SessionLocal() as db:
        conn = current(db)
        if not conn:
            raise MailboxError("No mailbox is connected. An HR admin must open HR → Email and click Connect mailbox.")
        cache = msal.SerializableTokenCache()
        cache.deserialize(_decrypt(conn.token_cache_encrypted))
        app = _app(cache)
        accounts = app.get_accounts()
        result = app.acquire_token_silent(SCOPES, account=accounts[0]) if accounts else None
        if not result or "access_token" not in result:
            err = (result or {}).get("error_description", "sign-in expired or was revoked")
            _record_error(db, conn, f"Reconnect needed: {err}")
            raise MailboxError(f"The mailbox connection needs to be renewed: {err[:200]}")
        if cache.has_state_changed:
            conn.token_cache_encrypted = _encrypt(cache.serialize())
            db.commit()
        return result["access_token"], conn.id


def mark_sent(conn_id: int) -> None:
    with SessionLocal() as db:
        conn = db.get(MailboxConnection, conn_id)
        if conn:
            conn.last_sent_at = utcnow()
            conn.last_error = None
            db.commit()


def record_failure(message: str) -> None:
    with SessionLocal() as db:
        conn = current(db)
        if conn:
            _record_error(db, conn, message)


def _record_error(db: Session, conn: MailboxConnection, message: str) -> None:
    first_time = conn.last_error is None
    conn.last_error, conn.last_error_at = message[:1000], utcnow()
    if first_time:  # alert HR once, not on every failed email
        from . import notify
        notify.hr(db, "Email sending stopped - mailbox needs attention", message[:300], "/hr/email", "warning")
    db.commit()
