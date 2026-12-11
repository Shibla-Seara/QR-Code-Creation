"""Employee accounts: sign up and sign in with an organization email and a password.

Flow
- Sign up: full name, organization email, password. The email must be on EMPLOYEE_EMAIL_DOMAINS
  (or belong to someone HR already knows). We email a one-time code; entering it proves the
  employee owns the mailbox and activates the account.
- Sign in: email + password. 5 wrong passwords lock the account for 15 minutes.
- Forgot password: a one-time email code lets the employee choose a new password.

Passwords are stored as salted scrypt hashes (Python standard library, no extra dependency).
"""
import base64
import hashlib
import hmac
import secrets
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import EmployeeAccount, utcnow
from . import portal_auth

MAX_FAILED = 5
LOCK_FOR = timedelta(minutes=15)
_N, _R, _P = 2 ** 14, 8, 1


class AccountError(ValueError):
    pass


# ---------------------------------------------------------------- password hashing

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt${}${}${}${}${}".format(_N, _R, _P, base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def check_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        expected = base64.b64decode(dk)
        got = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt),
                             n=int(n), r=int(r), p=int(p), dklen=len(expected))
        return hmac.compare_digest(got, expected)
    except (ValueError, TypeError):
        return False


_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))  # keeps timing equal for unknown emails


def validate_password(password: str, confirm: str | None = None) -> None:
    if len(password) < settings.min_password_length:
        raise AccountError(f"Use a password of at least {settings.min_password_length} characters.")
    if len(password) > 200:
        raise AccountError("That password is too long.")
    if password.isdigit() or password.isalpha():
        raise AccountError("Use a mix of letters and numbers (or symbols) in your password.")
    if confirm is not None and password != confirm:
        raise AccountError("The two passwords don't match.")


# ---------------------------------------------------------------- accounts

def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def is_org_email(email: str) -> bool:
    """True if the domain is one of the organization domains (EMPLOYEE_EMAIL_DOMAINS)."""
    return email.rsplit("@", 1)[-1] in settings.employee_email_domains


def get(db: Session, email: str) -> EmployeeAccount | None:
    return db.scalar(select(EmployeeAccount).where(EmployeeAccount.email == normalize_email(email)))


def start_signup(db: Session, full_name: str, email: str, password: str, confirm: str) -> str:
    """Create (or refresh) an unverified account and email a verification code. Returns the email."""
    email = normalize_email(email)
    full_name = " ".join((full_name or "").split())[:150]
    if not full_name:
        raise AccountError("Enter your full name.")
    if "@" not in email or len(email) > 255:
        raise AccountError("Enter a valid email address.")
    if settings.employee_email_domains and not is_org_email(email) and not portal_auth.may_sign_in(db, email):
        domains = ", ".join("@" + d for d in settings.employee_email_domains)
        raise AccountError(f"Sign up with your organization email ({domains}).")
    validate_password(password, confirm)
    acct = get(db, email)
    if acct and acct.verified_at:
        # Don't overwrite a working account; the owner can use "Forgot password".
        raise AccountError("An account already exists for this email. Sign in, or use 'Forgot password'.")
    if not acct:
        acct = EmployeeAccount(email=email, full_name=full_name, password_hash=hash_password(password))
        db.add(acct)
    else:
        acct.full_name, acct.password_hash = full_name, hash_password(password)
    db.commit()
    portal_auth.send_code(db, email)  # only sent if the email may sign in; outcome not revealed
    return email


def finish_signup(db: Session, email: str, code: str) -> EmployeeAccount:
    acct = get(db, email)
    if not acct or not portal_auth.verify_code(db, email, code):
        raise AccountError("That code is wrong or has expired. Check the latest email, or start again.")
    acct.verified_at = acct.verified_at or utcnow()
    acct.last_login_at = utcnow()
    db.commit()
    return acct


def authenticate(db: Session, email: str, password: str) -> EmployeeAccount:
    email = normalize_email(email)
    acct = get(db, email)
    generic = AccountError("Wrong email or password.")
    if not acct:
        check_password(password, _DUMMY_HASH)
        raise generic
    now = utcnow()
    locked = acct.locked_until
    if locked and (locked if locked.tzinfo else locked.replace(tzinfo=now.tzinfo)) > now:
        raise AccountError("Too many wrong passwords. Try again in 15 minutes, or use 'Forgot password'.")
    if not check_password(password, acct.password_hash):
        acct.failed_logins += 1
        if acct.failed_logins >= MAX_FAILED:
            acct.failed_logins, acct.locked_until = 0, now + LOCK_FOR
        db.commit()
        raise generic
    if not acct.verified_at:
        portal_auth.send_code(db, email)
        raise AccountError("Please confirm your email first. We've sent you a new code.")
    if not portal_auth.may_sign_in(db, email):  # e.g. domain removed from EMPLOYEE_EMAIL_DOMAINS
        raise generic
    acct.failed_logins, acct.locked_until, acct.last_login_at = 0, None, now
    db.commit()
    return acct


def reset_password(db: Session, email: str, code: str, password: str, confirm: str) -> EmployeeAccount:
    email = normalize_email(email)
    validate_password(password, confirm)
    acct = get(db, email)
    if not acct or not portal_auth.verify_code(db, email, code):
        raise AccountError("That code is wrong or has expired. Request a new one.")
    acct.password_hash = hash_password(password)
    acct.verified_at = acct.verified_at or utcnow()
    acct.failed_logins, acct.locked_until = 0, None
    db.commit()
    return acct
