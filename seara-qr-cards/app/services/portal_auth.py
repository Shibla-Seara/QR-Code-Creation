"""Employee portal sign-in with a one-time email code (passwordless).

- Codes are 6 digits, valid 10 minutes, single use, max 5 wrong guesses, stored only as a hash.
- At most 5 codes per email per 15 minutes.
- Who may sign in: emails on EMPLOYEE_EMAIL_DOMAINS, plus anyone who already has a card or a request.
  The response never reveals whether an email is allowed (prevents probing who works here).
"""
import hashlib
import hmac
import secrets
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import CardRequest, Employee, LoginCode, utcnow
from ..templating import render
from . import mailer

CODE_TTL = timedelta(minutes=10)
MAX_ATTEMPTS = 5
MAX_CODES_PER_WINDOW = 5
WINDOW = timedelta(minutes=15)


def _hash(email: str, code: str) -> str:
    return hmac.new(settings.secret_key.encode(), f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


def may_sign_in(db: Session, email: str) -> bool:
    email = email.lower()
    domain = email.rsplit("@", 1)[-1]
    if domain in settings.employee_email_domains:
        return True
    known = db.scalar(select(func.count()).select_from(Employee).where(func.lower(Employee.email) == email))
    if known:
        return True
    return bool(db.scalar(select(func.count()).select_from(CardRequest).where(func.lower(CardRequest.email) == email)))


def send_code(db: Session, email: str) -> bool:
    """Send a code if the email may sign in. Returns True if a code was sent (callers must not reveal this)."""
    email = email.strip().lower()
    if "@" not in email or len(email) > 255 or not may_sign_in(db, email):
        return False
    since = utcnow() - WINDOW
    recent = db.scalar(select(func.count()).select_from(LoginCode)
                       .where(LoginCode.email == email, LoginCode.created_at > since))
    if recent >= MAX_CODES_PER_WINDOW:
        return False
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.add(LoginCode(email=email, code_hash=_hash(email, code), expires_at=utcnow() + CODE_TTL))
    db.commit()
    mailer.send(mailer.Email(to=[email], subject=f"Your {settings.company_name} sign-in code: {code}",
                             html=render("emails/login_code.html", code=code, minutes=int(CODE_TTL.total_seconds() // 60))))
    return True


def verify_code(db: Session, email: str, code: str) -> bool:
    email = email.strip().lower()
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    row = db.scalar(select(LoginCode).where(LoginCode.email == email, LoginCode.used_at.is_(None))
                    .order_by(LoginCode.created_at.desc()))
    if not row:
        return False
    exp = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=utcnow().tzinfo)
    if exp < utcnow() or row.attempts >= MAX_ATTEMPTS:
        return False
    if not hmac.compare_digest(row.code_hash, _hash(email, code)):
        row.attempts += 1
        db.commit()
        return False
    row.used_at = utcnow()
    db.commit()
    return True
