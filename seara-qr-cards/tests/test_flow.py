"""End-to-end tests of the full card lifecycle using the console mail backend."""
import io
import re

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from app.main import app  # noqa: E402
from app.services.mailer import OUTBOX  # noqa: E402


def _photo(size=(800, 1000)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (90, 120, 160)).save(buf, format="JPEG")
    return buf.getvalue()


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def hr(client):
    page = client.get("/hr/login")
    r = client.post("/hr/login", data={"email": "hr.admin@example.com", "password": "test-password-123",
                                        "csrf_token": _csrf(page.text)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/hr"
    return client


def _hr_post(client, url, data=None, files=None):
    token = _csrf(client.get("/hr").text)
    return client.post(url, data={"csrf_token": token, **(data or {})}, files=files, follow_redirects=False)


def _last_link(path_prefix="/f/") -> str:
    html = OUTBOX[-1].html
    return re.search(r'http://testserver(/f/[A-Za-z0-9_\-]+)', html).group(1)


def _submit(client, link, **overrides):
    page = client.get(link)
    assert page.status_code == 200, page.text
    data = {"csrf_token": _csrf(page.text), "job_title": "MENA Marketing Director", "mobile": "+971 55 398 7272",
            "full_name_ar": "مونيك أوليفيرا", "linkedin": "https://www.linkedin.com/in/example", "consent": "1"}
    data.update(overrides)
    files = {"photo": ("me.jpg", _photo(), "image/jpeg")}
    return client.post(link, data=data, files=files, follow_redirects=False)


def test_login_required(client):
    fresh = TestClient(app)
    r = fresh.get("/hr", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/hr/login"


def test_csrf_enforced(hr):
    r = hr.post("/hr/invite", data={"full_name": "X", "email": "x@example.com", "csrf_token": "bad"})
    assert r.status_code == 400


def test_full_happy_path(hr):
    OUTBOX.clear()
    r = _hr_post(hr, "/hr/invite", {"full_name": "Monique Oliveira", "email": "monique@example.com",
                                    "department": "Marketing"})
    assert r.status_code == 303
    emp_url = r.headers["location"]
    assert OUTBOX[-1].to == ["monique@example.com"]
    link = _last_link()

    r = _submit(hr, link)
    assert r.status_code == 303 and r.headers["location"] == "/submitted"
    assert OUTBOX[-1].to == ["hr@example.com"]  # HR notified
    # link is single-use
    assert hr.get(link).status_code == 410

    detail = hr.get(emp_url).text
    assert "Pending review" in detail and "MENA Marketing Director" in detail

    r = _hr_post(hr, emp_url + "/approve")
    assert r.status_code == 303
    mail = OUTBOX[-1]
    assert mail.to == ["monique@example.com"]
    names = [a.filename for a in mail.attachments]
    assert "qr-inline.png" in names and any(n.endswith(".vcf") for n in names)
    card_url = re.search(r'http://testserver(/c/[A-Za-z0-9]+)', mail.html).group(1)

    card = hr.get(card_url)
    assert card.status_code == 200 and "Monique Oliveira" in card.text and "Save contact" in card.text
    vcf = hr.get(card_url + "/contact.vcf")
    assert vcf.status_code == 200
    body = vcf.text
    assert "BEGIN:VCARD" in body and "FN:Monique Oliveira" in body and "TEL;TYPE=CELL" in body and "PHOTO;" in body
    assert hr.get(card_url + "/qr.png").headers["content-type"] == "image/png"

    # HR edit keeps same URL
    r = _hr_post(hr, emp_url + "/edit", {"full_name": "Monique Oliveira", "job_title": "Marketing Director"})
    assert r.status_code == 303
    assert "Marketing Director" in hr.get(card_url).text

    # revoke -> public page says no longer active
    r = _hr_post(hr, emp_url + "/revoke", {"reason": "Left company"})
    assert hr.get(card_url).status_code == 410
    assert hr.get(card_url + "/contact.vcf").status_code == 404
    _hr_post(hr, emp_url + "/reactivate")
    assert hr.get(card_url).status_code == 200


def test_reject_retry_and_escalation(hr):
    OUTBOX.clear()
    r = _hr_post(hr, "/hr/invite", {"full_name": "Ali Hassan", "email": "ali@example.com"})
    emp_url = r.headers["location"]
    link = _last_link()

    for attempt in range(1, 4):
        assert _submit(hr, link).status_code == 303
        r = _hr_post(hr, emp_url + "/reject", {"reasons": ["photo_quality"], "comment": "Plain background please"})
        assert r.status_code == 303
        mail = OUTBOX[-1] if attempt < 3 else OUTBOX[-2]
        assert "Photo is not professional" in mail.html
        if attempt < 3:
            link = _last_link()
            form = hr.get(link).text
            assert "HR asked for these changes" in form and "Plain background please" in form
            assert "flagged" in form

    detail = hr.get(emp_url).text
    assert "Escalated" in detail
    assert OUTBOX[-1].to == ["hr@example.com"]

    # Admin grants one more attempt
    _hr_post(hr, emp_url + "/reopen")
    link = _last_link()
    assert _submit(hr, link).status_code == 303
    _hr_post(hr, emp_url + "/approve")
    assert "Active" in hr.get(emp_url).text


def test_reject_requires_reason(hr):
    OUTBOX.clear()
    r = _hr_post(hr, "/hr/invite", {"full_name": "Sara Khan", "email": "sara@example.com"})
    emp_url = r.headers["location"]
    _submit(hr, _last_link())
    _hr_post(hr, emp_url + "/reject", {"comment": "x"})
    assert "Select at least one rejection reason" in hr.get(emp_url).text


def test_duplicate_invite_blocked(hr):
    r = _hr_post(hr, "/hr/invite", {"full_name": "Monique Again", "email": "MONIQUE@example.com"})
    assert r.headers["location"] == "/hr/invite"
    assert "already has a card" in hr.get("/hr/invite").text


def test_bad_photo_rejected(hr):
    OUTBOX.clear()
    _hr_post(hr, "/hr/invite", {"full_name": "Tiny Photo", "email": "tiny@example.com"})
    link = _last_link()
    page = hr.get(link)
    r = hr.post(link, data={"csrf_token": _csrf(page.text), "job_title": "X", "mobile": "+971500000000", "consent": "1"},
                files={"photo": ("x.jpg", _photo((100, 100)), "image/jpeg")}, follow_redirects=True)
    assert "too small" in r.text
    r = hr.post(link, data={"csrf_token": _csrf(page.text), "job_title": "X", "mobile": "+971500000000", "consent": "1"},
                files={"photo": ("x.jpg", b"not an image", "image/jpeg")}, follow_redirects=True)
    assert "not a valid image" in r.text


def test_bulk_csv_and_export(hr):
    OUTBOX.clear()
    csv_body = "full_name,email,department\nA One,a1@example.com,Sales\nB Two,b2@example.com,Ops\nBad,,Ops\n"
    r = _hr_post(hr, "/hr/invite/bulk", files={"file": ("x.csv", csv_body.encode(), "text/csv")})
    assert r.status_code == 303
    assert len([m for m in OUTBOX if m.to[0] in ("a1@example.com", "b2@example.com")]) == 2
    exp = hr.get("/hr/export.csv")
    assert exp.status_code == 200 and "a1@example.com" in exp.text
    assert hr.get("/hr/audit").status_code == 200


def test_unknown_card_404(client):
    assert client.get("/c/doesnotexist").status_code == 404
    assert client.get("/health").json() == {"status": "ok"}
