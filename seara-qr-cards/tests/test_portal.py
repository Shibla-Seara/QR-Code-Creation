"""Employee portal: code sign-in, card requests, HR decisions and notifications."""
import io
import re

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import settings
from app.main import app
from app.services.mailer import OUTBOX


def _csrf(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _photo():
    buf = io.BytesIO()
    Image.new("RGB", (700, 700), (40, 90, 160)).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture(autouse=True, scope="module")
def _tables():
    from app.db import init_db
    init_db()


@pytest.fixture()
def domains(monkeypatch):
    monkeypatch.setattr(settings, "employee_email_domains", ["portal.example.com"])


def hr_client():
    c = TestClient(app)
    page = c.get("/hr/login")
    c.post("/hr/login", data={"email": "hr.admin@example.com", "password": "test-password-123",
                              "csrf_token": _csrf(page.text)})
    return c


def employee_login(c: TestClient, email: str) -> None:
    page = c.get("/me/login")
    OUTBOX.clear()
    r = c.post("/me/login", data={"email": email, "csrf_token": _csrf(page.text)}, follow_redirects=False)
    assert r.headers["location"] == "/me/verify"
    code = re.search(r"sign-in code: (\d{6})", OUTBOX[-1].subject).group(1)
    page = c.get("/me/verify")
    r = c.post("/me/verify", data={"code": code, "csrf_token": _csrf(page.text)}, follow_redirects=False)
    assert r.headers["location"] == "/me", r.text


def _post(c, url, page_url, **data):
    return c.post(url, data={"csrf_token": _csrf(c.get(page_url).text), **data}, follow_redirects=False)


def test_portal_requires_login():
    c = TestClient(app)
    r = c.get("/me", follow_redirects=False)
    assert r.headers["location"] == "/me/login"
    assert c.get("/").status_code == 200 and "I'm an employee" in c.get("/").text


def test_unknown_email_gets_no_code_but_same_screen():
    c = TestClient(app)
    page = c.get("/me/login")
    OUTBOX.clear()
    r = c.post("/me/login", data={"email": "stranger@nowhere.example", "csrf_token": _csrf(page.text)},
               follow_redirects=False)
    assert r.headers["location"] == "/me/verify"
    assert OUTBOX == []
    assert "If <strong>stranger@nowhere.example</strong> can use the portal" in c.get("/me/verify").text


def test_wrong_code_is_rejected_and_locks_after_5(domains):
    c = TestClient(app)
    page = c.get("/me/login")
    OUTBOX.clear()
    c.post("/me/login", data={"email": "lock@portal.example.com", "csrf_token": _csrf(page.text)})
    real = re.search(r"(\d{6})", OUTBOX[-1].subject).group(1)
    wrong = "000000" if real != "000000" else "111111"
    for _ in range(5):
        _post(c, "/me/verify", "/me/verify", code=wrong)
    r = _post(c, "/me/verify", "/me/verify", code=real)
    assert r.headers["location"] == "/me/verify"  # locked out, even with the right code
    assert c.get("/me", follow_redirects=False).status_code == 303


def test_request_new_card_accept_complete_approve(domains):
    emp = TestClient(app)
    employee_login(emp, "newbie@portal.example.com")
    dash = emp.get("/me").text
    assert "Request my e-business card" in dash

    r = _post(emp, "/me/request", "/me", full_name="Noor Khan", department="Sales", message="Joined this month")
    assert r.status_code == 303
    assert "Your request was sent" in emp.get("/me").text
    # duplicate blocked
    _post(emp, "/me/request", "/me", full_name="Noor Khan")
    assert "already have a pending request" in emp.get("/me").text

    hr = hr_client()
    assert hr.get("/hr/notifications/count").json()["unread"] >= 1
    reqs = hr.get("/hr/requests").text
    assert "Noor Khan" in reqs and "Joined this month" in reqs
    req_id = re.search(r"/hr/requests/(\d+)/accept", reqs).group(1)
    OUTBOX.clear()
    r = _post(hr, f"/hr/requests/{req_id}/accept", "/hr/requests")
    assert r.headers["location"].startswith("/hr/employees/")
    emp_url = r.headers["location"]
    assert OUTBOX[-1].to == ["newbie@portal.example.com"]  # invite emailed

    # employee sees notification + form button
    assert emp.get("/me/notifications/count").json()["unread"] >= 2
    notes = emp.get("/me/notifications").text
    assert "Your e-business card form is ready" in notes
    assert emp.get("/me/notifications/count").json()["unread"] == 0  # opening marks as read
    dash = emp.get("/me").text
    link = re.search(r'href="(/f/[A-Za-z0-9_\-]+)"', dash).group(1)

    form = emp.get(link)
    emp.post(link, data={"csrf_token": _csrf(form.text), "job_title": "Sales Executive", "mobile": "+971500000009",
                         "consent": "1"}, files={"photo": ("p.jpg", _photo(), "image/jpeg")})
    assert "with HR for review" in emp.get("/me").text
    assert "submitted a card for review" in hr.get("/hr/notifications").text

    _post(hr, emp_url + "/approve", emp_url)
    dash = emp.get("/me").text
    assert "Download QR (PNG)" in dash and "Your card is live" in dash
    assert emp.get("/me/qr.png").headers["content-type"] == "image/png"
    assert "BEGIN:VCARD" in emp.get("/me/contact.vcf").text

    # change request -> HR marks done -> employee notified
    _post(emp, "/me/request-change", "/me", message="New title: Senior Sales Executive")
    reqs = hr.get("/hr/requests").text
    rid = re.search(r"/hr/requests/(\d+)/accept", reqs).group(1)
    _post(hr, f"/hr/requests/{rid}/accept", "/hr/requests", note="Title updated")
    assert "Your change request is done" in emp.get("/me/notifications").text


def test_decline_request_notifies_and_emails(domains):
    emp = TestClient(app)
    employee_login(emp, "declined@portal.example.com")
    _post(emp, "/me/request", "/me", full_name="Dee Clined")
    hr = hr_client()
    rid = re.search(r"/hr/requests/(\d+)/accept", hr.get("/hr/requests").text).group(1)
    OUTBOX.clear()
    _post(hr, f"/hr/requests/{rid}/decline", "/hr/requests", note="Cards are only for client-facing roles")
    assert OUTBOX[-1].to == ["declined@portal.example.com"]
    assert "client-facing" in emp.get("/me/notifications").text
    assert "Declined" in emp.get("/me").text


def test_employee_session_cannot_open_hr_and_vice_versa(domains):
    emp = TestClient(app)
    employee_login(emp, "nosy@portal.example.com")
    assert emp.get("/hr", follow_redirects=False).headers["location"] == "/hr/login"
    hr = hr_client()
    assert hr.get("/me", follow_redirects=False).headers["location"] == "/me/login"


def test_card_page_uses_solid_orange():
    assert "--page: #E9430F" in TestClient(app).get("/").text
