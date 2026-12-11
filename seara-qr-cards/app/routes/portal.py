"""Employee portal (/me): sign in, see and download my card, request a card or a change, notifications."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import CardRequest, Status
from ..security import RateLimiter, client_ip, csrf_token, login_limiter, verify_csrf
from ..services import accounts, notify, portal_auth, workflow
from ..services.cards import build_vcard, employee_qr_card_png, employee_qr_svg, vcard_filename, whatsapp_link
from ..templating import templates

router = APIRouter(prefix="/me", dependencies=[Depends(verify_csrf)])


class EmployeeLoginRequired(Exception):
    pass


def current_employee(request: Request) -> dict | None:
    return request.session.get("employee")


def require_employee(request: Request) -> dict:
    emp = current_employee(request)
    if not emp:
        raise EmployeeLoginRequired()
    return emp


def _flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session.setdefault("flash", []).append({"kind": kind, "message": message})


def _ctx(request: Request, db: Session, me: dict | None, **extra) -> dict:
    return {"me": me, "csrf": csrf_token(request), "flashes": request.session.pop("flash", []),
            "unread": notify.unread_count(db, notify.EMPLOYEE, me["email"]) if me else 0, **extra}


# ---------------------------------------------------------------- sign in

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db)):
    if current_employee(request):
        return RedirectResponse("/me", status_code=303)
    return templates.TemplateResponse(request, "me/login.html", _ctx(
        request, db, None, last_email=request.session.pop("last_email", ""),
        mode=request.query_params.get("mode", "password")))


account_limiter = RateLimiter(limit=10, window_seconds=900)  # per email, on top of the per-IP limit


def _start_session(request: Request, db: Session, email: str, name: str | None, method: str) -> RedirectResponse:
    card = workflow.active_card(db, email)
    request.session.pop("pending_email", None)
    request.session.pop("signup_email", None)
    request.session.pop("reset_email", None)
    request.session["employee"] = {"email": email, "name": card.full_name if card else (name or email)}
    workflow.audit(db, card, email, "employee_login", method)
    db.commit()
    return RedirectResponse("/me", status_code=303)


@router.post("/login/password")
def login_password(request: Request, email: str = Form(...), password: str = Form(...),
                   db: Session = Depends(get_db)):
    login_limiter.check(client_ip(request))
    email = accounts.normalize_email(email)
    account_limiter.check(email)
    try:
        acct = accounts.authenticate(db, email, password)
    except accounts.AccountError as exc:
        _flash(request, str(exc), "error")
        request.session["last_email"] = email
        return RedirectResponse("/me/login", status_code=303)
    return _start_session(request, db, acct.email, acct.full_name, "password")


# ---------------------------------------------------------------- sign up

@router.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request, db: Session = Depends(get_db)):
    if current_employee(request):
        return RedirectResponse("/me", status_code=303)
    return templates.TemplateResponse(request, "me/signup.html", _ctx(
        request, db, None, form=request.session.pop("signup_form", {})))


@router.post("/signup")
def signup_submit(request: Request, full_name: str = Form(""), email: str = Form(""), password: str = Form(""),
                  confirm_password: str = Form(""), db: Session = Depends(get_db)):
    login_limiter.check(client_ip(request))
    try:
        email = accounts.start_signup(db, full_name, email, password, confirm_password)
    except accounts.AccountError as exc:
        db.rollback()
        _flash(request, str(exc), "error")
        request.session["signup_form"] = {"full_name": full_name[:150], "email": email[:255]}
        return RedirectResponse("/me/signup", status_code=303)
    request.session["signup_email"] = email
    return RedirectResponse("/me/signup/verify", status_code=303)


@router.get("/signup/verify", response_class=HTMLResponse)
def signup_verify_page(request: Request, db: Session = Depends(get_db)):
    email = request.session.get("signup_email")
    if not email:
        return RedirectResponse("/me/signup", status_code=303)
    return templates.TemplateResponse(request, "me/verify.html", _ctx(
        request, db, None, email=email, action="/me/signup/verify",
        heading="Confirm your email", button="Confirm and sign in", back="/me/signup", back_label="Start again"))


@router.post("/signup/verify")
def signup_verify_submit(request: Request, code: str = Form(...), db: Session = Depends(get_db)):
    login_limiter.check(client_ip(request))
    email = request.session.get("signup_email")
    if not email:
        return RedirectResponse("/me/signup", status_code=303)
    try:
        acct = accounts.finish_signup(db, email, code)
    except accounts.AccountError as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse("/me/signup/verify", status_code=303)
    _flash(request, "Your account is ready. Next time, sign in with your email and password.")
    return _start_session(request, db, acct.email, acct.full_name, "sign-up")


# ---------------------------------------------------------------- forgot password

@router.get("/forgot", response_class=HTMLResponse)
def forgot_page(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "me/forgot.html", _ctx(request, db, None))


@router.post("/forgot")
def forgot_submit(request: Request, email: str = Form(...), db: Session = Depends(get_db)):
    login_limiter.check(client_ip(request))
    email = accounts.normalize_email(email)
    if accounts.get(db, email):
        portal_auth.send_code(db, email)  # outcome deliberately not revealed
    request.session["reset_email"] = email
    return RedirectResponse("/me/reset", status_code=303)


@router.get("/reset", response_class=HTMLResponse)
def reset_page(request: Request, db: Session = Depends(get_db)):
    email = request.session.get("reset_email")
    if not email:
        return RedirectResponse("/me/forgot", status_code=303)
    return templates.TemplateResponse(request, "me/reset.html", _ctx(request, db, None, email=email))


@router.post("/reset")
def reset_submit(request: Request, code: str = Form(""), password: str = Form(""), confirm_password: str = Form(""),
                 db: Session = Depends(get_db)):
    login_limiter.check(client_ip(request))
    email = request.session.get("reset_email")
    if not email:
        return RedirectResponse("/me/forgot", status_code=303)
    try:
        acct = accounts.reset_password(db, email, code, password, confirm_password)
    except accounts.AccountError as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse("/me/reset", status_code=303)
    _flash(request, "Password changed. You're signed in.")
    return _start_session(request, db, acct.email, acct.full_name, "password reset")


# ---------------------------------------------------------------- email code

@router.post("/login")
def login_send_code(request: Request, email: str = Form(...), db: Session = Depends(get_db)):
    login_limiter.check(client_ip(request))
    email = email.strip().lower()
    portal_auth.send_code(db, email)  # outcome deliberately not revealed
    request.session["pending_email"] = email
    return RedirectResponse("/me/verify", status_code=303)


@router.get("/verify", response_class=HTMLResponse)
def verify_page(request: Request, db: Session = Depends(get_db)):
    email = request.session.get("pending_email")
    if not email:
        return RedirectResponse("/me/login", status_code=303)
    return templates.TemplateResponse(request, "me/verify.html", _ctx(request, db, None, email=email))


@router.post("/verify")
def verify_submit(request: Request, code: str = Form(...), db: Session = Depends(get_db)):
    login_limiter.check(client_ip(request))
    email = request.session.get("pending_email")
    if not email:
        return RedirectResponse("/me/login", status_code=303)
    if not portal_auth.verify_code(db, email, code):
        _flash(request, "That code is wrong or has expired. Check the latest email, or request a new code.", "error")
        return RedirectResponse("/me/verify", status_code=303)
    acct = accounts.get(db, email)
    return _start_session(request, db, email, acct.full_name if acct else None, "email code")


@router.get("/login/microsoft")
def login_microsoft(request: Request):
    if not settings.sso_enabled:
        return RedirectResponse("/me/login", status_code=303)
    request.session["auth_target"] = "me"
    return RedirectResponse("/hr/login/microsoft", status_code=303)


@router.post("/logout")
def logout(request: Request):
    request.session.pop("employee", None)
    return RedirectResponse("/me/login", status_code=303)


# ---------------------------------------------------------------- my card

@router.get("", response_class=HTMLResponse)
def dashboard(request: Request, me: dict = Depends(require_employee), db: Session = Depends(get_db)):
    card = workflow.active_card(db, me["email"])
    active_invite = None
    if card:
        active_invite = next((i for i in sorted(card.invites, key=lambda i: i.created_at, reverse=True)
                              if i.is_valid()), None)
    requests = db.scalars(select(CardRequest).where(CardRequest.email == me["email"])
                          .order_by(CardRequest.created_at.desc()).limit(10)).all()
    return templates.TemplateResponse(request, "me/dashboard.html", _ctx(
        request, db, me, card=card, active_invite=active_invite, requests=requests,
        pending_new=workflow.pending_request(db, me["email"], "new"),
        pending_change=workflow.pending_request(db, me["email"], "change"),
        photo_url="/me/photo", whatsapp=whatsapp_link((card.whatsapp or card.mobile) if card else None),
        emp=card))


@router.post("/request")
def request_card(request: Request, full_name: str = Form(""), department: str = Form(""),
                 employee_code: str = Form(""), message: str = Form(""), brand: str = Form(""),
                 me: dict = Depends(require_employee), db: Session = Depends(get_db)):
    try:
        workflow.create_request(db, me["email"], kind="new", full_name=full_name, department=department,
                                employee_code=employee_code, message=message, brand=brand)
        _flash(request, "Request sent. HR will review it and you'll get a notification.")
    except workflow.WorkflowError as exc:
        db.rollback()
        _flash(request, str(exc), "error")
    return RedirectResponse("/me", status_code=303)


@router.post("/request-change")
def request_change(request: Request, message: str = Form(""),
                   me: dict = Depends(require_employee), db: Session = Depends(get_db)):
    try:
        workflow.create_request(db, me["email"], kind="change", message=message)
        _flash(request, "Change request sent to HR.")
    except workflow.WorkflowError as exc:
        db.rollback()
        _flash(request, str(exc), "error")
    return RedirectResponse("/me", status_code=303)


@router.post("/new-link")
def new_link(request: Request, me: dict = Depends(require_employee), db: Session = Depends(get_db)):
    card = workflow.active_card(db, me["email"])
    try:
        if not card:
            raise workflow.WorkflowError("You don't have a card yet.")
        workflow.resend_invite(db, card, me["email"])
        _flash(request, "A new form link is ready below, and we've emailed it to you too.")
    except workflow.WorkflowError as exc:
        _flash(request, str(exc), "error")
    return RedirectResponse("/me", status_code=303)


def _my_card(db: Session, me: dict, approved: bool = True):
    card = workflow.active_card(db, me["email"])
    if not card or (approved and card.status_enum != Status.APPROVED):
        raise HTTPException(404)
    return card


@router.get("/photo")
def my_photo(me: dict = Depends(require_employee), db: Session = Depends(get_db)):
    card = _my_card(db, me, approved=False)
    if not card.photo:
        raise HTTPException(404)
    return Response(card.photo, media_type=card.photo_mime or "image/jpeg", headers={"Cache-Control": "private, no-store"})


@router.get("/qr.png")
def my_qr_png(me: dict = Depends(require_employee), db: Session = Depends(get_db)):
    card = _my_card(db, me)
    return Response(employee_qr_card_png(card, scale=20), media_type="image/png",
                    headers={"Content-Disposition": 'attachment; filename="My QR code.png"'})


@router.get("/qr.svg")
def my_qr_svg(me: dict = Depends(require_employee), db: Session = Depends(get_db)):
    card = _my_card(db, me)
    return Response(employee_qr_svg(card), media_type="image/svg+xml",
                    headers={"Content-Disposition": 'attachment; filename="My QR code.svg"'})


@router.get("/contact.vcf")
def my_vcard(me: dict = Depends(require_employee), db: Session = Depends(get_db)):
    card = _my_card(db, me)
    return Response(build_vcard(card), media_type="text/vcard; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{vcard_filename(card)}"'})


# ---------------------------------------------------------------- notifications

@router.get("/notifications", response_class=HTMLResponse)
def notifications(request: Request, me: dict = Depends(require_employee), db: Session = Depends(get_db)):
    items, previous = notify.latest(db, notify.EMPLOYEE, me["email"])
    return templates.TemplateResponse(request, "me/notifications.html", _ctx(
        request, db, me, items=items, previous=previous, is_unread=notify.is_unread))


@router.get("/notifications/count")
def notifications_count(request: Request, db: Session = Depends(get_db)):
    me = current_employee(request)
    if not me:
        return JSONResponse({"unread": 0}, status_code=401)
    return {"unread": notify.unread_count(db, notify.EMPLOYEE, me["email"])}
