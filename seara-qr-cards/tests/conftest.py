"""Test environment: isolated SQLite DB and console mail. Must load before the app is imported."""
import os
import tempfile

_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ.update({
    "DATABASE_URL": os.getenv("TEST_DATABASE_URL", f"sqlite:///{_db.name}"),
    "LOCAL_ADMIN_EMAIL": "hr.admin@example.com",
    "LOCAL_ADMIN_PASSWORD": "test-password-123",
    "HR_APPROVER_EMAILS": "approver@example.com",
    "HR_NOTIFY_EMAIL": "hr@example.com",
    "BASE_URL": "http://testserver",
    "MAIL_BACKEND": "console",
})


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    """All test requests share one client IP; reset the limiters so tests don't throttle each other."""
    from app.security import form_limiter, login_limiter
    login_limiter.hits.clear()
    form_limiter.hits.clear()
    yield
