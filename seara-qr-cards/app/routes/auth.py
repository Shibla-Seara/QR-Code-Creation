import hmac

import msal
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..security import client_ip, csrf_token, current_user, login_limiter, role_for, verify_csrf
from ..services.workflow import audit
from ..templating import templates

router = APIRouter()

SSO_SCOPES = ["User.Read"]


def _msal_app() -> msal.ConfidentialClientApplication:
    return msal.ConfidentialClientApplication(
        settings.azure_client_id,
        authority=f"https://login.microsoftonline.com/{settings.azure_tenant_id}",
        client_credential=settings.azure_client_secret,
    )


@router.get("/hr/login", response_class=HTMLResponse)
def login_page(request: Request, error: str | None = None):
    if current_user(request):
        return RedirectResponse("/hr", status_code=303)
    return templates.TemplateResponse(request, "hr/login.html", {
        "error": error, "csrf": csrf_token(request),
        "local_enabled": bool(settings.local_admin_email and settings.local_admin_password),
    })


@router.post("/hr/login", dependencies=[Depends(verify_csrf)])
def login_local(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    login_limiter.check(client_ip(request))
    ok = (settings.local_admin_email and settings.local_admin_password
          and hmac.compare_digest(email.strip().lower(), settings.local_admin_email)
          and hmac.compare_digest(password, settings.local_admin_password))
    if not ok:
        return RedirectResponse("/hr/login?error=Invalid+email+or+password", status_code=303)
    request.session.clear()
    request.session["user"] = {"email": settings.local_admin_email, "name": "Local admin"}
    audit(db, None, settings.local_admin_email, "login", "local")
    db.commit()
    return RedirectResponse("/hr", status_code=303)


@router.get("/hr/login/microsoft")
def login_microsoft(request: Request):
    if not settings.sso_enabled:
        return RedirectResponse("/hr/login?error=Microsoft+sign-in+is+not+configured", status_code=303)
    flow = _msal_app().initiate_auth_code_flow(SSO_SCOPES, redirect_uri=f"{settings.base_url}/auth/callback")
    request.session["auth_flow"] = flow  # auth_target ("me" for employees) is kept in the session
    return RedirectResponse(flow["auth_uri"], status_code=303)


@router.get("/auth/callback")
def auth_callback(request: Request, db: Session = Depends(get_db)):
    flow = request.session.pop("auth_flow", None)
    if not flow:
        return RedirectResponse("/hr/login?error=Sign-in+session+expired", status_code=303)
    try:
        result = _msal_app().acquire_token_by_auth_code_flow(flow, dict(request.query_params))
    except ValueError:
        return RedirectResponse("/hr/login?error=Sign-in+failed", status_code=303)
    claims = result.get("id_token_claims") or {}
    if "error" in result or claims.get("tid") != settings.azure_tenant_id:
        target = request.session.pop("auth_target", "hr")
        return RedirectResponse("/me/login" if target == "me" else "/hr/login?error=Sign-in+failed", status_code=303)
    email = (claims.get("preferred_username") or claims.get("email") or "").lower()
    if request.session.pop("auth_target", "hr") == "me":
        request.session["employee"] = {"email": email, "name": claims.get("name") or email}
        audit(db, None, email, "employee_login", "microsoft")
        db.commit()
        return RedirectResponse("/me", status_code=303)
    if not role_for(email):
        return RedirectResponse("/hr/login?error=Your+account+does+not+have+HR+access", status_code=303)
    request.session.clear()
    request.session["user"] = {"email": email, "name": claims.get("name") or email}
    audit(db, None, email, "login", "microsoft")
    db.commit()
    return RedirectResponse("/hr", status_code=303)


@router.post("/hr/logout", dependencies=[Depends(verify_csrf)])
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/hr/login", status_code=303)


@router.get("/auth/mailbox-callback")
def mailbox_callback(request: Request, db: Session = Depends(get_db)):
    from ..security import current_user
    from ..services import mailbox
    user = current_user(request)
    flow = request.session.pop("mailbox_flow", None)
    if not user or user.get("role") != "admin" or not flow:
        return RedirectResponse("/hr/login", status_code=303)
    msgs = request.session.setdefault("flash", [])
    try:
        conn = mailbox.finish_connect(db, flow, dict(request.query_params), user["email"])
        audit(db, None, user["email"], "mailbox_connected", f"Signed in as {conn.account_email}")
        db.commit()
        msgs.append({"kind": "ok", "message": f"Mailbox connected (signed in as {conn.account_email}). "
                                               f"Emails will be sent from {settings.mail_sender or conn.account_email}."})
    except mailbox.MailboxError as exc:
        msgs.append({"kind": "error", "message": f"Couldn't connect the mailbox: {exc}"})
    return RedirectResponse("/hr/email", status_code=303)
