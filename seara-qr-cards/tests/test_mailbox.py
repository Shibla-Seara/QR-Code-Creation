"""'Connect mailbox' (delegated Microsoft Graph) - tested with a fake Microsoft sign-in."""
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db import SessionLocal, init_db
from app.main import app
from app.models import MailboxConnection, Notification
from app.services import mailbox, mailer


class FakeCache:
    def __init__(self):
        self.data, self.has_state_changed = "", False

    def serialize(self):
        return self.data

    def deserialize(self, s):
        self.data = s


class FakeApp:
    revoked = False

    def __init__(self, client_id, authority=None, client_credential=None, token_cache=None):
        self.cache = token_cache

    def initiate_auth_code_flow(self, scopes, redirect_uri=None, login_hint=None, prompt=None):
        assert "Mail.Send.Shared" in scopes and redirect_uri.endswith("/auth/mailbox-callback")
        return {"auth_uri": "https://login.microsoftonline.com/fake/authorize", "state": "s1", "hint": login_hint}

    def acquire_token_by_auth_code_flow(self, flow, params):
        if params.get("error"):
            return {"error": "access_denied", "error_description": "AADSTS65001: consent required"}
        self.cache.data = '{"refresh_token": "rt-super-secret"}'
        return {"access_token": "at-1", "id_token_claims": {"tid": settings.azure_tenant_id,
                                                              "preferred_username": "Ecard@searafoodsme.com"}}

    def get_accounts(self):
        return [{"username": "ecard"}] if "rt-super-secret" in self.cache.data else []

    def acquire_token_silent(self, scopes, account=None):
        if FakeApp.revoked:
            return {"error": "invalid_grant", "error_description": "AADSTS700082: refresh token expired"}
        return {"access_token": "at-fresh"}


@pytest.fixture()
def ms(monkeypatch):
    init_db()
    for k, v in {"azure_tenant_id": "tenant-123", "azure_client_id": "client-123", "azure_client_secret": "s",
                 "mail_sender": "Ecard@searafoodsme.com"}.items():
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(mailbox.msal, "ConfidentialClientApplication", FakeApp)
    monkeypatch.setattr(mailbox.msal, "SerializableTokenCache", FakeCache)
    FakeApp.revoked = False
    with SessionLocal() as db:
        mailbox.disconnect(db)
    yield


def _csrf(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _admin():
    c = TestClient(app)
    page = c.get("/hr/login")
    c.post("/hr/login", data={"email": "hr.admin@example.com", "password": "test-password-123",
                              "csrf_token": _csrf(page.text)})
    return c


def _connect(c):
    tok = _csrf(c.get("/hr/email").text)
    r = c.post("/hr/email/connect", data={"csrf_token": tok, "login_hint": "Ecard@searafoodsme.com"},
               follow_redirects=False)
    assert r.headers["location"].startswith("https://login.microsoftonline.com/")
    return c.get("/auth/mailbox-callback?code=abc&state=s1", follow_redirects=False)


def test_connect_stores_encrypted_token_and_shows_status(ms):
    c = _admin()
    r = _connect(c)
    assert r.headers["location"] == "/hr/email"
    page = c.get("/hr/email").text
    assert "Mailbox connected" in page and "Ecard@searafoodsme.com" in page.lower() or "ecard@searafoodsme.com" in page
    with SessionLocal() as db:
        conn = db.query(MailboxConnection).one()
        assert "rt-super-secret" not in conn.token_cache_encrypted  # encrypted at rest
        assert conn.account_email == "ecard@searafoodsme.com"


def test_send_uses_connected_mailbox(ms, monkeypatch):
    c = _admin()
    _connect(c)
    sent = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.update(url=url, auth=headers["Authorization"], json=json)
        return httpx.Response(202)

    monkeypatch.setattr(mailer.httpx, "post", fake_post)
    monkeypatch.setattr(settings, "mail_backend", "mailbox")
    assert mailer.send(mailer.Email(to=["someone@example.com"], subject="Hi", html="<p>x</p>")) is True
    assert sent["url"] == "https://graph.microsoft.com/v1.0/users/Ecard@searafoodsme.com/sendMail"
    assert sent["auth"] == "Bearer at-fresh"
    with SessionLocal() as db:
        assert db.query(MailboxConnection).one().last_sent_at is not None
    # test-email button
    r = c.post("/hr/email/test", data={"csrf_token": _csrf(c.get("/hr/email").text), "to": "me@example.com"},
               follow_redirects=False)
    assert "Test email sent to me@example.com" in c.get("/hr/email").text


def test_expired_connection_alerts_hr_once(ms, monkeypatch):
    c = _admin()
    _connect(c)
    monkeypatch.setattr(settings, "mail_backend", "mailbox")
    FakeApp.revoked = True
    with SessionLocal() as db:
        before = db.query(Notification).filter(Notification.title.like("Email sending stopped%")).count()
    assert mailer.send(mailer.Email(to=["a@example.com"], subject="x", html="x")) is False
    assert mailer.send(mailer.Email(to=["b@example.com"], subject="x", html="x")) is False
    with SessionLocal() as db:
        after = db.query(Notification).filter(Notification.title.like("Email sending stopped%")).count()
    assert after == before + 1
    assert "Needs attention" in c.get("/hr/email").text


def test_consent_error_is_explained(ms):
    c = _admin()
    tok = _csrf(c.get("/hr/email").text)
    c.post("/hr/email/connect", data={"csrf_token": tok}, follow_redirects=False)
    c.get("/auth/mailbox-callback?error=access_denied&state=s1", follow_redirects=False)
    assert "administrator to approve this app" in c.get("/hr/email").text


def test_email_page_is_admin_only():
    c = TestClient(app)
    assert c.get("/hr/email", follow_redirects=False).headers["location"] == "/hr/login"
