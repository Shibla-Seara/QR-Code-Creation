"""Sessions, roles, CSRF protection and a small in-memory rate limiter."""
import hmac
import secrets
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

from .config import settings

ROLE_ADMIN = "admin"
ROLE_APPROVER = "approver"


def role_for(email: str) -> str | None:
    email = (email or "").lower()
    if email in settings.hr_admin_emails or (settings.local_admin_email and email == settings.local_admin_email):
        return ROLE_ADMIN
    if email in settings.hr_approver_emails:
        return ROLE_APPROVER
    return None


class LoginRequired(Exception):
    pass


def current_user(request: Request) -> dict | None:
    user = request.session.get("user")
    if not user:
        return None
    # Re-check the role on every request so removing someone from the env list takes effect immediately
    role = role_for(user.get("email", ""))
    if not role:
        request.session.clear()
        return None
    user["role"] = role
    return user


def require_user(request: Request) -> dict:
    user = current_user(request)
    if not user:
        raise LoginRequired()
    return user


def require_admin(request: Request) -> dict:
    user = require_user(request)
    if user["role"] != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Only HR admins can do this.")
    return user


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(32)
        request.session["csrf"] = tok
    return tok


async def verify_csrf(request: Request) -> None:
    if request.method != "POST":
        return
    form = await request.form()
    sent = str(form.get("csrf_token", ""))
    expected = request.session.get("csrf", "")
    if not expected or not hmac.compare_digest(sent, expected):
        raise HTTPException(status_code=400, detail="Your session expired. Go back, refresh the page and try again.")


class RateLimiter:
    def __init__(self, limit: int, window_seconds: int):
        self.limit, self.window = limit, window_seconds
        self.hits: dict[str, deque] = defaultdict(deque)

    def check(self, key: str) -> None:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            raise HTTPException(status_code=429, detail="Too many attempts. Please wait a few minutes and try again.")
        q.append(now)


login_limiter = RateLimiter(limit=10, window_seconds=300)
form_limiter = RateLimiter(limit=20, window_seconds=300)


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")
