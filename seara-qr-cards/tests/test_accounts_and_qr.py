"""Employee sign-up / password sign-in, HR shared login, QR library pages and orange branding."""
import re

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services import accounts
from app.services.mailer import OUTBOX
from tests.test_portal import _csrf, _photo, _post, hr_client


@pytest.fixture(autouse=True, scope="module")
def _tables():
    from app.db import init_db
    init_db()


@pytest.fixture()
def domains(monkeypatch):
    monkeypatch.setattr(settings, "employee_email_domains", ["seara.example.com"])


def _code():
    return re.search(r"sign-in code: (\d{6})", OUTBOX[-1].subject).group(1)


def signup(c, email, password="Orange2026!", name="Sara Example"):
    OUTBOX.clear()
    r = _post(c, "/me/signup", "/me/signup", full_name=name, email=email, password=password,
              confirm_password=password)
    assert r.headers["location"] == "/me/signup/verify", r.text
    return _post(c, "/me/signup/verify", "/me/signup/verify", code=_code())


def test_password_hashing():
    h = accounts.hash_password("Secret123")
    assert h.startswith("scrypt$") and "Secret123" not in h
    assert accounts.check_password("Secret123", h)
    assert not accounts.check_password("secret123", h)


def test_signup_verify_then_password_login(domains):
    c = TestClient(app)
    r = signup(c, "sara@seara.example.com")
    assert r.headers["location"] == "/me"
    assert "Sara Example" in c.get("/me").text
    _post(c, "/me/logout", "/me")

    # wrong password: generic error
    r = _post(c, "/me/login/password", "/me/login", email="sara@seara.example.com", password="nope12345")
    assert r.headers["location"] == "/me/login"
    assert "Wrong email or password" in c.get("/me/login").text
    # right password
    r = _post(c, "/me/login/password", "/me/login", email="SARA@seara.example.com", password="Orange2026!")
    assert r.headers["location"] == "/me"


def test_signup_rejects_non_org_email_and_weak_password(domains):
    c = TestClient(app)
    _post(c, "/me/signup", "/me/signup", full_name="X", email="x@gmail.com", password="Orange2026!",
          confirm_password="Orange2026!")
    assert "organization email" in c.get("/me/signup").text
    _post(c, "/me/signup", "/me/signup", full_name="X", email="x@seara.example.com", password="short",
          confirm_password="short")
    assert "at least 8 characters" in c.get("/me/signup").text
    _post(c, "/me/signup", "/me/signup", full_name="X", email="x@seara.example.com", password="Orange2026!",
          confirm_password="Different1!")
    assert "don&#39;t match" in c.get("/me/signup").text or "don't match" in c.get("/me/signup").text


def test_unverified_account_cannot_sign_in(domains):
    c = TestClient(app)
    _post(c, "/me/signup", "/me/signup", full_name="Un Verified", email="unv@seara.example.com",
          password="Orange2026!", confirm_password="Orange2026!")
    c2 = TestClient(app)
    r = _post(c2, "/me/login/password", "/me/login", email="unv@seara.example.com", password="Orange2026!")
    assert r.headers["location"] == "/me/login"
    assert "confirm your email" in c2.get("/me/login").text


def test_lockout_after_5_wrong_passwords(domains):
    c = TestClient(app)
    signup(c, "lock2@seara.example.com")
    c = TestClient(app)
    for _ in range(5):
        _post(c, "/me/login/password", "/me/login", email="lock2@seara.example.com", password="wrong-pass1")
    _post(c, "/me/login/password", "/me/login", email="lock2@seara.example.com", password="Orange2026!")
    assert "Too many wrong passwords" in c.get("/me/login").text


def test_forgot_password_reset(domains):
    c = TestClient(app)
    signup(c, "forgot@seara.example.com")
    c = TestClient(app)
    OUTBOX.clear()
    r = _post(c, "/me/forgot", "/me/forgot", email="forgot@seara.example.com")
    assert r.headers["location"] == "/me/reset"
    r = _post(c, "/me/reset", "/me/reset", code=_code(), password="NewOrange99", confirm_password="NewOrange99")
    assert r.headers["location"] == "/me"
    c = TestClient(app)
    r = _post(c, "/me/login/password", "/me/login", email="forgot@seara.example.com", password="NewOrange99")
    assert r.headers["location"] == "/me"


def test_login_page_shows_password_signup_and_code_option():
    c = TestClient(app)
    html = c.get("/me/login").text
    assert 'action="/me/login/password"' in html and 'href="/me/signup"' in html and "/me/forgot" in html
    assert 'action="/me/login"' in c.get("/me/login?mode=code").text


def test_hr_single_email_password_login():
    c = TestClient(app)
    html = c.get("/hr/login").text
    assert "HR team sign in" in html and 'name="password"' in html
    r = _post(c, "/hr/login", "/hr/login", email="hr.admin@example.com", password="wrong")
    assert "Invalid" in r.headers["location"]
    r = _post(c, "/hr/login", "/hr/login", email="hr.admin@example.com", password="test-password-123")
    assert r.headers["location"] == "/hr"


def _approved_card(hr, email, name):
    r = _post(hr, "/hr/invite", "/hr/invite", full_name=name, email=email)
    emp_url = r.headers["location"]
    link = re.search(r"http://testserver(/f/[A-Za-z0-9_\-]+)", OUTBOX[-1].html).group(1)
    form = hr.get(link)
    hr.post(link, data={"csrf_token": _csrf(form.text), "job_title": "Buyer", "mobile": "+971500000009",
                        "consent": "1"}, files={"photo": ("p.jpg", _photo(), "image/jpeg")})
    _post(hr, emp_url + "/approve", emp_url)
    return emp_url


def test_active_and_archived_qr_pages():
    hr = hr_client()
    emp_url = _approved_card(hr, "qrlib@example.com", "Qr Library Person")
    emp_id = emp_url.rsplit("/", 1)[-1]
    page = hr.get("/hr/qr").text
    assert "Active QR codes (" in page and "Qr Library Person" in page
    assert f"/hr/employees/{emp_id}/design" in page and "Edit content" in page and "Download" in page
    assert hr.get(f"/hr/employees/{emp_id}/qr-preview.png").headers["content-type"] == "image/png"
    assert "Qr Library Person" in hr.get("/hr/qr?q=Library").text
    assert "Qr Library Person" not in hr.get("/hr/qr?q=nobody-matches-this").text

    # archive -> moves to Archived, public card deactivated
    _post(hr, f"/hr/employees/{emp_id}/archive", "/hr/qr")
    hr.get("/hr/qr")  # consume the flash message
    assert "Qr Library Person" not in hr.get("/hr/qr").text
    assert "Qr Library Person" in hr.get("/hr/qr/archived").text
    # restore
    _post(hr, f"/hr/employees/{emp_id}/restore", "/hr/qr/archived")
    assert "Qr Library Person" in hr.get("/hr/qr").text


def test_edit_design_changes_colours_only():
    hr = hr_client()
    emp_url = _approved_card(hr, "design@example.com", "Design Person")
    emp_id = emp_url.rsplit("/", 1)[-1]
    before = hr.get(f"/hr/employees/{emp_id}/qr.png").content
    r = _post(hr, f"/hr/employees/{emp_id}/design", f"/hr/employees/{emp_id}/design",
              qr_color="#1F2A44", frame_color="#1D2433")
    assert r.status_code == 303
    assert hr.get(f"/hr/employees/{emp_id}/qr.png").content != before
    _post(hr, f"/hr/employees/{emp_id}/design", f"/hr/employees/{emp_id}/design",
          qr_color="#ABCDEF", frame_color="#1D2433")
    assert "Pick one of the colours" in hr.get(f"/hr/employees/{emp_id}/design").text


def test_card_is_orange_with_logo_above_photo():
    from PIL import Image
    import io
    hr = hr_client()
    _approved_card(hr, "orange@example.com", "Orange Person")
    card_url = re.search(r"http://testserver(/c/[A-Za-z0-9]+)", OUTBOX[-1].html).group(1)
    html = TestClient(app).get(card_url).text
    assert "--page: #FF5300" in html
    logo, photo = html.find('class="card-logo"'), html.find('class="photo"')
    assert 0 < logo < photo
    # QR card download frame is Seara orange
    from app.services.cards import qr_card_png
    img = Image.open(io.BytesIO(qr_card_png("https://x.example/c/abc", "A B"))).convert("RGB")
    assert img.getpixel((img.width // 2, 5)) == (255, 83, 0)


def test_existing_card_under_other_email_can_be_moved_to_org_account(domains):
    hr = hr_client()
    emp_url = _approved_card(hr, "personal.person@gmail.example", "Moved Person")
    # employee signs up with the organization email: no card yet, with a hint
    emp = TestClient(app)
    signup(emp, "moved.person@seara.example.com", name="Moved Person")
    page = emp.get("/me").text
    assert "different email" in page
    # employee asks HR; HR sees the likely match on the Requests page
    _post(emp, "/me/request", "/me", full_name="Moved Person", message="I already have a card")
    assert "Possible existing card" in hr.get("/hr/requests").text
    # HR moves the card to the org email; QR link unchanged
    slug_before = re.search(r"/c/([A-Za-z0-9]+)", hr.get(emp_url).text).group(1)
    edit = emp_url + "/edit"
    r = _post(hr, edit, edit, full_name="Moved Person", email="Moved.Person@seara.example.com")
    assert r.headers["location"] == emp_url
    page = emp.get("/me").text
    assert "You don't have an e-business card yet" not in page and "Moved Person" in page
    assert slug_before in hr.get(emp_url).text
    # tidy up: decline the now-unneeded request so other tests see a clean queue
    rid = re.search(r"/hr/requests/(\d+)/decline", hr.get("/hr/requests").text).group(1)
    _post(hr, f"/hr/requests/{rid}/decline", "/hr/requests", note="Moved your existing card")


def test_change_email_rejects_clash():
    hr = hr_client()
    a = _approved_card(hr, "clash.a@example.com", "Clash A")
    _approved_card(hr, "clash.b@example.com", "Clash B")
    _post(hr, a + "/edit", a + "/edit", full_name="Clash A", email="clash.b@example.com")
    assert "already has another card" in hr.get(a + "/edit").text


def _submitted_card(hr, email, name):
    r = _post(hr, "/hr/invite", "/hr/invite", full_name=name, email=email)
    emp_url = r.headers["location"]
    link = re.search(r"http://testserver(/f/[A-Za-z0-9_\-]+)", OUTBOX[-1].html).group(1)
    form = hr.get(link)
    hr.post(link, data={"csrf_token": _csrf(form.text), "job_title": "Analyst", "mobile": "+971500000010",
                        "consent": "1"}, files={"photo": ("p.jpg", _photo(), "image/jpeg")})
    return emp_url


def test_card_revoked_before_approval_can_be_restored_and_approved():
    hr = hr_client()
    emp_url = _submitted_card(hr, "stuck@example.com", "Stuck Person")
    emp_id = emp_url.rsplit("/", 1)[-1]
    _post(hr, emp_url + "/revoke", emp_url, reason="add office phone")
    assert "Stuck Person" in hr.get("/hr/qr/archived").text
    assert "Restore for review" in hr.get(emp_url).text
    # restore from the Archived page -> back to Pending review, lands on the employee page
    r = _post(hr, f"/hr/employees/{emp_id}/restore", "/hr/qr/archived")
    assert r.headers["location"] == emp_url
    page = hr.get(emp_url).text
    assert "Pending review" in page and "Card restored" in page
    _post(hr, emp_url + "/approve", emp_url)
    assert "Stuck Person" in hr.get("/hr/qr").text


def test_invited_card_revoked_then_restored_gets_new_link():
    hr = hr_client()
    r = _post(hr, "/hr/invite", "/hr/invite", full_name="Never Filled", email="neverfilled@example.com")
    emp_url = r.headers["location"]
    _post(hr, emp_url + "/revoke", emp_url, reason="oops")
    OUTBOX.clear()
    _post(hr, emp_url + "/reactivate", emp_url)
    assert OUTBOX and OUTBOX[-1].to == ["neverfilled@example.com"] and "/f/" in OUTBOX[-1].html


def test_every_link_on_hr_and_portal_pages_works(domains):
    """Click-check: every same-site link and button target on the key pages answers without an error."""
    hr = hr_client()
    approved = _approved_card(hr, "links@seara.example.com", "Link Checker")
    submitted = _submitted_card(hr, "links2@example.com", "Link Pending")
    archived = _approved_card(hr, "links3@example.com", "Link Archived")
    _post(hr, archived + "/revoke", archived, reason="left")
    emp = TestClient(app)
    signup(emp, "links@seara.example.com", name="Link Checker")
    skip = ("/hr/logout", "/me/logout", "/static/", "/hr/login/microsoft", "/me/login/microsoft")
    for client, pages in ((hr, ["/hr", "/hr/qr", "/hr/qr/archived", approved, submitted, archived,
                                approved + "/edit", approved + "/design", "/hr/requests", "/hr/audit"]),
                          (emp, ["/me", "/me/notifications"])):
        for page in pages:
            html = client.get(page).text
            hrefs = set(re.findall(r'href="(/[^"#]*)"', html))
            for href in sorted(h for h in hrefs if not h.startswith(skip)):
                r = client.get(href.replace("&amp;", "&"), follow_redirects=True)
                assert r.status_code < 400, (page, href, r.status_code)
            # every POST form on the page points at a route that exists
            # (posted without a CSRF token, so nothing changes: an existing route answers 400, a missing one 404/405)
            for action in set(re.findall(r'<form[^>]*method="post"[^>]*action="(/[^"]+)"', html)):
                r = TestClient(app).post(action, data={}, follow_redirects=False)
                assert r.status_code not in (404, 405), (page, action, r.status_code)


def test_scan_tracking_and_stats_page(monkeypatch):
    from app.services import scans
    assert scans.detect_os("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)") == "iPhone"
    assert scans.detect_os("Mozilla/5.0 (Linux; Android 14; Pixel 8)") == "Android"
    assert scans.detect_os("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)") == "Mac OS X"
    assert scans.detect_os("Mozilla/5.0 (Windows NT 10.0; Win64; x64)") == "Windows"
    assert scans.flag("AE") == "🇦🇪"
    monkeypatch.setattr(scans, "lookup", lambda ip: ("AE", "United Arab Emirates", "Dubai"))

    hr = hr_client()
    _approved_card(hr, "stats@example.com", "Stats Person")
    card_url = re.search(r"http://testserver(/c/[A-Za-z0-9]+)", OUTBOX[-1].html).group(1)
    pub = TestClient(app)
    iphone = {"user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)", "x-forwarded-for": "5.5.5.5"}
    android = {"user-agent": "Mozilla/5.0 (Linux; Android 14)", "x-forwarded-for": "6.6.6.6"}
    pub.get(card_url, headers=iphone)
    pub.get(card_url, headers=iphone)          # same visitor again: counts as a scan, not a new unique
    pub.get(card_url, headers=android)
    pub.get(card_url, headers={"user-agent": "WhatsApp/2.23 preview bot"})  # link previews are ignored

    page = hr.get("/hr/stats?range=7").text
    assert "Stats Person" in page and "iPhone" in page and "Android" in page
    assert "United Arab Emirates" in page and "Dubai" in page and "🇦🇪" in page
    for kind in ("os", "countries", "cities", "qr", "daily"):
        r = hr.get(f"/hr/stats/{kind}.csv?range=all")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv"), kind
    qr_csv = hr.get("/hr/stats/qr.csv?range=7").text
    row = next(l for l in qr_csv.splitlines() if "Stats Person" in l)
    assert ",3," in row  # 3 scans (bot excluded)
    assert "Most scanned" in hr.get("/hr/qr").text and "First created" in hr.get("/hr/qr").text
    assert hr.get("/hr/stats?range=all").status_code == 200 and hr.get("/hr/stats?range=junk").status_code == 200


def test_brands_on_invite_card_qr_and_filters():
    from app.brands import BRANDS
    hr = hr_client()
    assert 'name="brand"' in hr.get("/hr/invite").text and "Friboi" in hr.get("/hr/invite").text
    r = _post(hr, "/hr/invite", "/hr/invite", full_name="Blair Campbell", email="blair@jbs.example", brand="jbs")
    emp_url = r.headers["location"]
    assert "JBS digital business card" in OUTBOX[-1].subject
    link = re.search(r"http://testserver(/f/[A-Za-z0-9_\-]+)", OUTBOX[-1].html).group(1)
    form = hr.get(link)
    assert "jbs-logo.png" in form.text
    hr.post(link, data={"csrf_token": _csrf(form.text), "job_title": "Sales", "mobile": "+971500000011", "consent": "1"},
            files={"photo": ("p.jpg", _photo(), "image/jpeg")})
    _post(hr, emp_url + "/approve", emp_url)
    card_url = re.search(r"http://testserver(/c/[A-Za-z0-9]+)", OUTBOX[-1].html).group(1)
    card = TestClient(app).get(card_url).text
    assert f"--page: {BRANDS['jbs'].color}" in card and "jbs-logo.png" in card and "at JBS" in card
    assert "ORG:JBS" in TestClient(app).get(card_url + "/contact.vcf").text
    # QR frame uses the brand colour
    import io
    from PIL import Image
    img = Image.open(io.BytesIO(hr.get(emp_url + "/qr.png").content)).convert("RGB")
    assert "#%02X%02X%02X" % img.getpixel((img.width // 2, 5)) == BRANDS["jbs"].color
    # brand filter on QR pages
    assert "Blair Campbell" in hr.get("/hr/qr?brand=jbs").text
    assert "Blair Campbell" not in hr.get("/hr/qr?brand=friboi").text
    # HR can switch the brand on the edit page
    _post(hr, emp_url + "/edit", emp_url + "/edit", full_name="Blair Campbell", email="blair@jbs.example", brand="friboi")
    assert "at Friboi" in TestClient(app).get(card_url).text
    # unknown brand is refused
    _post(hr, emp_url + "/edit", emp_url + "/edit", full_name="Blair Campbell", email="blair@jbs.example", brand="nope")
    assert "Unknown brand" in hr.get(emp_url + "/edit").text
