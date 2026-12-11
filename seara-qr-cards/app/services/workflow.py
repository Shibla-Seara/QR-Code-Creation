"""Business rules for the card lifecycle. Every state change is audited."""
import logging
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (REJECTION_REASONS, SOCIAL_FIELD, SOCIAL_PLATFORMS, AuditLog, CardRequest, Employee, Invite,
                      Status, utcnow)
from ..templating import render
from . import mailer, notify
from .cards import build_vcard, employee_qr_card_png, vcard_filename


log = logging.getLogger("workflow")


class WorkflowError(ValueError):
    pass


def audit(db: Session, emp: Employee | None, actor: str, action: str, details: str | None = None) -> None:
    db.add(AuditLog(employee_id=emp.id if emp else None, actor=actor, action=action, details=details))


def _require(emp: Employee, *allowed: Status) -> None:
    if emp.status_enum not in allowed:
        raise WorkflowError(f"Action not allowed while card is '{emp.status_enum.label}'.")


# ---------------------------------------------------------------- invites

def _new_invite(db: Session, emp: Employee, purpose: str) -> Invite:
    now = utcnow()
    for inv in emp.invites:
        if inv.used_at is None and inv.cancelled_at is None:
            inv.cancelled_at = now
    inv = Invite(employee=emp, purpose=purpose, expires_at=now + timedelta(hours=settings.invite_valid_hours))
    db.add(inv)
    db.flush()
    return inv


def form_link(inv: Invite) -> str:
    return f"{settings.base_url}/f/{inv.token}"


def _send_invite_email(emp: Employee, inv: Invite) -> bool:
    html = render("emails/invite.html", emp=emp, link=form_link(inv), hours=settings.invite_valid_hours)
    return mailer.send(mailer.Email(to=[emp.email], subject=f"Create your {emp.brand_info.name} digital business card",
                                    html=html))


def invite_employee(db: Session, actor: str, *, email: str, full_name: str,
                    department: str | None = None, employee_code: str | None = None,
                    brand: str | None = None) -> Employee:
    from ..brands import clean_key
    email = email.strip().lower()
    brand = clean_key(brand)
    if not email or "@" not in email or not full_name.strip():
        raise WorkflowError("Name and a valid email are required.")
    existing = db.scalar(select(Employee).where(Employee.email == email, Employee.status != Status.REVOKED.value))
    if existing:
        raise WorkflowError(f"{email} already has a card ({existing.status_enum.label}).")
    emp = Employee(email=email, full_name=full_name.strip(), department=(department or "").strip() or None,
                   employee_code=(employee_code or "").strip() or None, brand=brand)
    db.add(emp)
    db.flush()
    inv = _new_invite(db, emp, "initial")
    audit(db, emp, actor, "invited", f"Invite sent to {email}")
    notify.employee(db, email, "Your e-business card form is ready",
                    "Fill in your details and upload a photo. HR will review your card.", "/me", "action")
    db.commit()
    _send_invite_email(emp, inv)
    return emp


def resend_invite(db: Session, emp: Employee, actor: str) -> Invite:
    _require(emp, Status.INVITED, Status.REJECTED)
    inv = _new_invite(db, emp, "initial" if emp.status_enum == Status.INVITED else "resubmit")
    audit(db, emp, actor, "invite_resent")
    notify.employee(db, emp.email, "A new link to your card form is ready",
                    f"It's valid for {settings.invite_valid_hours} hours.", "/me", "action")
    db.commit()
    if emp.status_enum == Status.INVITED:
        _send_invite_email(emp, inv)
    else:
        _send_rejection_email(emp, inv)
    return inv


def find_invite(db: Session, token: str) -> Invite | None:
    return db.scalar(select(Invite).where(Invite.token == token))


# ---------------------------------------------------------------- submission

# Only LinkedIn is collected on the card (other social media fields were removed from the forms)
SOCIAL_FIELDS = ("linkedin",)
EMPLOYEE_FIELDS = ("full_name_ar", "job_title", "job_title_ar", "phone", "mobile", "whatsapp") + SOCIAL_FIELDS

_FIELD_TO_PLATFORM = {v: k for k, v in SOCIAL_FIELD.items()}


def normalize_social(field_name: str, value: str | None) -> str | None:
    """Accept a full URL, a bare domain URL or just a username/@handle and return a clean https URL."""
    value = (value or "").strip()
    if not value:
        return None
    platform = _FIELD_TO_PLATFORM[field_name]
    label, base = SOCIAL_PLATFORMS[platform]
    if " " in value or len(value) > 255:
        raise WorkflowError(f"{label}: enter a profile link or username without spaces.")
    lower = value.lower()
    if lower.startswith("http://"):
        value = "https://" + value[7:]
        lower = value.lower()
    if lower.startswith("https://"):
        return value
    if "." in value.split("/")[0] and "/" in value:  # e.g. instagram.com/seara
        return "https://" + value
    handle = value.lstrip("@").strip("/")
    if not handle:
        raise WorkflowError(f"{label}: enter a valid profile link or username.")
    return base + handle


def submit(db: Session, inv: Invite, data: dict, photo: tuple[bytes, str] | None) -> Employee:
    if not inv.is_valid():
        raise WorkflowError("This link has expired or was already used.")
    emp = inv.employee
    _require(emp, Status.INVITED, Status.REJECTED)
    for key in EMPLOYEE_FIELDS:
        val = (data.get(key) or "").strip()
        if key in SOCIAL_FIELDS:
            val = normalize_social(key, val)
        setattr(emp, key, val or None)
    if photo:
        emp.photo, emp.photo_mime = photo
    if not emp.photo:
        raise WorkflowError("A profile photo is required.")
    if not emp.job_title or not emp.mobile:
        raise WorkflowError("Job title and mobile number are required.")
    emp.status = Status.SUBMITTED.value
    emp.submitted_at = utcnow()
    emp.flagged_fields = None
    inv.used_at = utcnow()
    audit(db, emp, emp.email, "submitted", f"Attempt {emp.rejection_count + 1}")
    notify.hr(db, f"{emp.full_name} submitted a card for review",
              f"Attempt {emp.rejection_count + 1} of {settings.max_rejections}.", f"/hr/employees/{emp.id}", "action")
    notify.employee(db, emp.email, "Card submitted - waiting for HR review",
                    "You'll be notified when HR approves it or asks for changes.", "/me")
    db.commit()
    if settings.hr_notify_email:
        html = render("emails/hr_new_submission.html", emp=emp, link=f"{settings.base_url}/hr/employees/{emp.id}")
        mailer.send(mailer.Email(to=[settings.hr_notify_email],
                                 subject=f"Card pending approval: {emp.full_name}", html=html))
    return emp


# ---------------------------------------------------------------- decisions

def approve(db: Session, emp: Employee, actor: str) -> None:
    _require(emp, Status.SUBMITTED)
    emp.status = Status.APPROVED.value
    emp.approved_at = utcnow()
    emp.approved_by = actor
    emp.last_rejection_reasons = emp.last_rejection_comment = None
    audit(db, emp, actor, "approved")
    notify.employee(db, emp.email, "Your e-business card is approved and live",
                    "Download your QR code and add your card to your wallet.", "/me", "success")
    db.commit()
    send_card_email(emp)


def send_card_email(emp: Employee) -> bool:
    from . import wallet
    png = employee_qr_card_png(emp, scale=12)
    attachments = [
        mailer.Attachment("qr-inline.png", png, "image/png", content_id="qrcode"),
        mailer.Attachment(f"QR - {emp.full_name}.png", png, "image/png"),
        mailer.Attachment(vcard_filename(emp), build_vcard(emp).encode("utf-8"), "text/vcard"),
    ]
    apple_url = google_url = None
    if settings.apple_wallet_enabled:
        apple_url = f"{emp.public_url}/wallet/apple.pkpass"
        try:
            attachments.append(mailer.Attachment("BusinessCard.pkpass", wallet.build_pkpass(emp),
                                                 "application/vnd.apple.pkpass"))
        except wallet.WalletError as exc:
            apple_url = None
            log.warning("Apple pass not attached: %s", exc)
    if settings.google_wallet_enabled:
        google_url = f"{emp.public_url}/wallet/google"
    html = render("emails/approved.html", emp=emp, card_url=emp.public_url, apple_url=apple_url, google_url=google_url)
    return mailer.send(mailer.Email(
        to=[emp.email],
        subject=f"Your {emp.brand_info.name} digital business card is ready",
        html=html,
        attachments=attachments,
    ))


def reject(db: Session, emp: Employee, actor: str, reason_codes: list[str], comment: str | None) -> None:
    _require(emp, Status.SUBMITTED)
    reason_codes = [c for c in reason_codes if c in REJECTION_REASONS]
    comment = (comment or "").strip() or None
    if not reason_codes:
        raise WorkflowError("Select at least one rejection reason.")
    if "other" in reason_codes and not comment:
        raise WorkflowError("Add a comment when choosing 'Other'.")
    emp.rejection_count += 1
    emp.last_rejection_reasons = "\n".join(REJECTION_REASONS[c][0] for c in reason_codes)
    emp.last_rejection_comment = comment
    emp.flagged_fields = ",".join(sorted({REJECTION_REASONS[c][1] for c in reason_codes if REJECTION_REASONS[c][1]}))
    details = "; ".join(REJECTION_REASONS[c][0] for c in reason_codes) + (f" | {comment}" if comment else "")

    if emp.rejection_count >= settings.max_rejections:
        emp.status = Status.ESCALATED.value
        audit(db, emp, actor, "rejected", details)
        audit(db, emp, "system", "escalated", f"Reached {settings.max_rejections} rejections")
        notify.hr(db, f"Escalated: {emp.full_name}", f"Rejected {emp.rejection_count} times. Last: {details}",
                  f"/hr/employees/{emp.id}", "warning")
        notify.employee(db, emp.email, "Your card needs HR follow-up",
                        "HR will contact you directly to finish your card.", "/me", "warning")
        db.commit()
        html = render("emails/escalated.html", emp=emp)
        mailer.send(mailer.Email(to=[emp.email], subject="Your digital business card request needs HR follow-up",
                                 html=html))
        if settings.hr_notify_email:
            mailer.send(mailer.Email(to=[settings.hr_notify_email], subject=f"Escalated: {emp.full_name}",
                                     html=render("emails/hr_escalated.html", emp=emp,
                                                 link=f"{settings.base_url}/hr/employees/{emp.id}")))
        return

    emp.status = Status.REJECTED.value
    inv = _new_invite(db, emp, "resubmit")
    audit(db, emp, actor, "rejected", details)
    notify.employee(db, emp.email, "HR asked for changes to your card", details, "/me", "warning")
    db.commit()
    _send_rejection_email(emp, inv)


def _send_rejection_email(emp: Employee, inv: Invite) -> bool:
    html = render("emails/rejected.html", emp=emp, link=form_link(inv), hours=settings.invite_valid_hours,
                  remaining=settings.max_rejections - emp.rejection_count)
    return mailer.send(mailer.Email(to=[emp.email], subject="Action needed: update your digital business card",
                                    html=html))


def reopen_escalated(db: Session, emp: Employee, actor: str) -> None:
    """HR gives an escalated employee one more chance."""
    _require(emp, Status.ESCALATED)
    emp.rejection_count = settings.max_rejections - 1
    emp.status = Status.REJECTED.value
    inv = _new_invite(db, emp, "resubmit")
    audit(db, emp, actor, "reopened", "One more attempt granted")
    notify.employee(db, emp.email, "You can update your card one more time", None, "/me", "action")
    db.commit()
    _send_rejection_email(emp, inv)


# ---------------------------------------------------------------- lifecycle

def revoke(db: Session, emp: Employee, actor: str, reason: str | None) -> None:
    _require(emp, Status.APPROVED, Status.SUBMITTED, Status.REJECTED, Status.INVITED, Status.ESCALATED)
    emp.status = Status.REVOKED.value
    emp.revoke_reason = (reason or "").strip() or None
    for inv in emp.invites:
        if inv.used_at is None and inv.cancelled_at is None:
            inv.cancelled_at = utcnow()
    audit(db, emp, actor, "revoked", emp.revoke_reason)
    notify.employee(db, emp.email, "Your e-business card has been deactivated",
                    "Contact HR if you think this is a mistake.", "/me", "warning")
    db.commit()
    from . import wallet
    wallet.set_google_pass_state(emp, active=False)


def reactivate(db: Session, emp: Employee, actor: str) -> str:
    """Bring a revoked card back. Returns a message for HR.

    - Was approved before: live again with the same QR code.
    - Revoked while still in review (never approved): back to "Pending review" if the employee had
      submitted their details (HR can approve or reject it), otherwise a fresh form link is sent.
    """
    _require(emp, Status.REVOKED)
    clash = db.scalar(select(Employee).where(func.lower(Employee.email) == emp.email.lower(), Employee.id != emp.id,
                                             Employee.status != Status.REVOKED.value))
    if clash:
        raise WorkflowError("Another active record exists for this email.")
    emp.revoke_reason = None
    if emp.approved_at:
        emp.status = Status.APPROVED.value
        audit(db, emp, actor, "reactivated")
        notify.employee(db, emp.email, "Your e-business card is active again", None, "/me", "success")
        db.commit()
        from . import wallet
        wallet.set_google_pass_state(emp, active=True)
        return "Card reactivated. The QR code works again."
    if emp.submitted_at:
        emp.status = Status.SUBMITTED.value
        audit(db, emp, actor, "reactivated", "restored to pending review")
        db.commit()
        return "Card restored to Pending review. Approve it, or reject it with a reason so the employee can fix it."
    emp.status = Status.INVITED.value
    inv = _new_invite(db, emp, "initial")
    audit(db, emp, actor, "reactivated", "new form link sent")
    notify.employee(db, emp.email, "Your e-business card form is ready",
                    "Fill in your details and upload a photo. HR will review your card.", "/me", "action")
    db.commit()
    _send_invite_email(emp, inv)
    return "Card restored and a new form link was emailed to the employee."


HR_EDITABLE = ("full_name", "full_name_ar", "job_title", "job_title_ar", "department", "employee_code",
               "phone", "mobile", "whatsapp", "website", "address") + SOCIAL_FIELDS


def change_email(db: Session, emp: Employee, new_email: str, actor: str = "system") -> bool:
    """Move a card to another email (e.g. personal -> organization email). QR link stays the same.

    Returns True if the email changed. The employee then sees the card when they sign in with the new email.
    """
    new_email = (new_email or "").strip().lower()
    if not new_email or new_email == emp.email:
        return False
    if "@" not in new_email or len(new_email) > 255 or " " in new_email:
        raise WorkflowError("Enter a valid work email.")
    clash = db.scalar(select(Employee).where(func.lower(Employee.email) == new_email, Employee.id != emp.id,
                                             Employee.status != Status.REVOKED.value))
    if clash:
        raise WorkflowError(f"{new_email} already has another card ({clash.full_name}, {clash.status_enum.label}).")
    old = emp.email
    emp.email = new_email
    audit(db, emp, actor, "email_changed", f"{old} -> {new_email}")
    return True


def hr_edit(db: Session, emp: Employee, actor: str, data: dict, photo: tuple[bytes, str] | None) -> None:
    changes = []
    if "email" in data and change_email(db, emp, data["email"], actor):
        changes.append("email")
    if "brand" in data:
        from ..brands import clean_key
        new_brand = clean_key(data["brand"])
        if new_brand != emp.brand:
            emp.brand = new_brand
            changes.append("brand")
    for key in HR_EDITABLE:
        if key not in data:
            continue
        new = (data.get(key) or "").strip() or None
        if key in SOCIAL_FIELDS:
            new = normalize_social(key, new)
        if key == "full_name" and not new:
            raise WorkflowError("Full name cannot be empty.")
        if getattr(emp, key) != new:
            changes.append(key)
            setattr(emp, key, new)
    if photo:
        emp.photo, emp.photo_mime = photo
        changes.append("photo")
    if changes:
        audit(db, emp, actor, "edited", ", ".join(changes))
        notify.employee(db, emp.email, "HR updated your e-business card",
                        "Changed: " + ", ".join(c.replace("_", " ") for c in changes), "/me")
        db.commit()


# ---------------------------------------------------------------- employee requests

def active_card(db: Session, email: str) -> Employee | None:
    # Case-insensitive, so a card stored as "Name@Company.com" still matches the signed-in email
    email = (email or "").strip().lower()
    return db.scalar(select(Employee).where(func.lower(Employee.email) == email, Employee.status != Status.REVOKED.value)
                     .order_by(Employee.created_at.desc()))


def pending_request(db: Session, email: str, kind: str | None = None) -> "CardRequest | None":
    stmt = select(CardRequest).where(CardRequest.email == email.lower(), CardRequest.status == "pending")
    if kind:
        stmt = stmt.where(CardRequest.kind == kind)
    return db.scalar(stmt)


def create_request(db: Session, email: str, *, kind: str, full_name: str = "", department: str | None = None,
                   employee_code: str | None = None, message: str | None = None,
                   brand: str | None = None) -> CardRequest:
    from ..brands import clean_key
    brand = clean_key(brand)
    email = email.strip().lower()
    message = (message or "").strip()[:2000] or None
    if kind not in ("new", "change"):
        raise WorkflowError("Unknown request type.")
    card = active_card(db, email)
    if kind == "new":
        if card:
            raise WorkflowError("You already have a card. Use 'Request a change' instead.")
        if not full_name.strip():
            raise WorkflowError("Enter your full name.")
    else:
        if not card or card.status_enum != Status.APPROVED:
            raise WorkflowError("You need an active card before requesting a change.")
        if not message:
            raise WorkflowError("Describe what should change on your card.")
        full_name = card.full_name
        department = card.department
    if pending_request(db, email, kind):
        raise WorkflowError("You already have a pending request. HR will get back to you.")
    req = CardRequest(email=email, full_name=full_name.strip()[:150], kind=kind, message=message,
                      department=(department or "").strip()[:120] or None,
                      employee_code=(employee_code or "").strip()[:50] or None, brand=brand,
                      employee_id=card.id if card else None)
    db.add(req)
    db.flush()
    audit(db, card, email, "request_created", f"{req.kind_label}: {message or ''}".strip(": "))
    notify.hr(db, f"New request: {req.kind_label} from {req.full_name}", message, "/hr/requests", "action")
    notify.employee(db, email, f"Request sent to HR ({req.kind_label.lower()})",
                    "You'll be notified when HR responds.", "/me")
    db.commit()
    if settings.hr_notify_email:
        mailer.send(mailer.Email(to=[settings.hr_notify_email], subject=f"Card request: {req.kind_label} - {req.full_name}",
                                 html=render("emails/hr_new_request.html", req=req,
                                             link=f"{settings.base_url}/hr/requests")))
    return req


def _require_pending(req: CardRequest) -> None:
    if req.status != "pending":
        raise WorkflowError("This request was already handled.")


def accept_request(db: Session, req: CardRequest, actor: str, note: str | None = None) -> Employee | None:
    _require_pending(req)
    note = (note or "").strip() or None
    emp = None
    if req.kind == "new":
        emp = invite_employee(db, actor, email=req.email, full_name=req.full_name, department=req.department,
                              employee_code=req.employee_code, brand=req.brand)
        req.employee_id = emp.id
    else:
        notify.employee(db, req.email, "Your change request is done",
                        note or "HR has updated your card. Your QR code stays the same.", "/me", "success")
    req.status, req.decided_by, req.decided_at, req.decision_note = "accepted", actor, utcnow(), note
    audit(db, emp or (db.get(Employee, req.employee_id) if req.employee_id else None), actor, "request_accepted",
          req.kind_label + (f" | {note}" if note else ""))
    db.commit()
    return emp


def decline_request(db: Session, req: CardRequest, actor: str, note: str) -> None:
    _require_pending(req)
    note = (note or "").strip()
    if not note:
        raise WorkflowError("Give the employee a reason for declining.")
    req.status, req.decided_by, req.decided_at, req.decision_note = "declined", actor, utcnow(), note
    audit(db, db.get(Employee, req.employee_id) if req.employee_id else None, actor, "request_declined",
          f"{req.kind_label} | {note}")
    notify.employee(db, req.email, f"Your request was declined ({req.kind_label.lower()})", note, "/me", "warning")
    db.commit()
    mailer.send(mailer.Email(to=[req.email], subject="Update on your e-business card request",
                             html=render("emails/request_declined.html", req=req, link=f"{settings.base_url}/me")))
