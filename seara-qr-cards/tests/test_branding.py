"""Branding, social media links, QR logo and database auto-migration."""
import io
import re
import sqlite3
import tempfile

import pytest
from PIL import Image
from fastapi.testclient import TestClient

from app.main import app
from app.services import mailer, workflow
from app.services.cards import build_vcard, qr_card_png, qr_png, qr_svg


@pytest.mark.parametrize("field,value,expected", [
    ("instagram", "@seara_me", "https://www.instagram.com/seara_me"),
    ("instagram", "instagram.com/seara_me", "https://instagram.com/seara_me"),
    ("x_profile", "searabrasil", "https://x.com/searabrasil"),
    ("linkedin", "http://www.linkedin.com/in/monique", "https://www.linkedin.com/in/monique"),
    ("youtube", "@Seara", "https://www.youtube.com/@Seara"),
    ("tiktok", "", None),
])
def test_normalize_social(field, value, expected):
    assert workflow.normalize_social(field, value) == expected


def test_normalize_social_rejects_spaces():
    with pytest.raises(workflow.WorkflowError):
        workflow.normalize_social("facebook", "my page name")


def _photo():
    buf = io.BytesIO()
    Image.new("RGB", (700, 700), (200, 80, 80)).save(buf, format="JPEG")
    return buf.getvalue()


def _csrf(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def test_social_links_on_card_and_vcard(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "company_instagram", "https://www.instagram.com/seara.example")
    with TestClient(app) as c:
        page = c.get("/hr/login")
        c.post("/hr/login", data={"email": "hr.admin@example.com", "password": "test-password-123",
                                  "csrf_token": _csrf(page.text)})
        tok = _csrf(c.get("/hr").text)
        r = c.post("/hr/invite", data={"csrf_token": tok, "full_name": "Social Person", "email": "social@example.com"},
                   follow_redirects=False)
        emp_url = r.headers["location"]
        link = re.search(r"http://testserver(/f/[A-Za-z0-9_\-]+)", mailer.OUTBOX[-1].html).group(1)
        assert 'src="cid:brandlogo"' in mailer.OUTBOX[-1].html
        assert mailer.OUTBOX[-1].attachments[0].content_id == "brandlogo"

        form = c.get(link)
        assert "LinkedIn" in form.text and "Instagram" not in form.text and "TikTok" not in form.text
        c.post(link, data={"csrf_token": _csrf(form.text), "job_title": "Brand Manager", "mobile": "+971500000001",
                           "consent": "1", "instagram": "@social.person", "x_profile": "socialperson",
                           "linkedin": "linkedin.com/in/socialperson"},
               files={"photo": ("p.jpg", _photo(), "image/jpeg")})
        c.post(emp_url + "/approve", data={"csrf_token": _csrf(c.get(emp_url).text)})
        card_url = re.search(r"http://testserver(/c/[A-Za-z0-9]+)", mailer.OUTBOX[-1].html).group(1)
        card = c.get(card_url).text
        # only LinkedIn is kept, shown in the contact list just above the address
        assert "https://linkedin.com/in/socialperson" in card
        assert card.index("https://linkedin.com/in/socialperson") < card.index('class="addr"')
        assert "social.person" not in card and "x.com/socialperson" not in card
        assert "Follow Seara" in card and "seara-logo.png" in card
        vcf = c.get(card_url + "/contact.vcf").text
        assert "X-SOCIALPROFILE;TYPE=linkedin:https://linkedin.com/in/socialperson" in vcf
        assert "instagram" not in vcf and "twitter" not in vcf
        # downloads are branded
        assert c.get(emp_url + "/qr.png").headers["content-type"] == "image/png"
        assert b"data:image/png;base64" in c.get(emp_url + "/qr.svg").content


def test_qr_with_logo_still_decodes():
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    url = "https://cards.example.com/c/AbCdEf1234"
    det = cv2.QRCodeDetector()
    for data in (qr_png(url), qr_card_png(url, "Monique Oliveira")):
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        assert det.detectAndDecode(img)[0] == url
    assert b"<image" in qr_svg(url)


def test_auto_migration_adds_new_columns(tmp_path):
    """An old database without the social columns gets them added on startup."""
    from sqlalchemy import create_engine, inspect
    import app.db as dbmod
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE employees (id INTEGER PRIMARY KEY, slug VARCHAR(16), status VARCHAR(20), "
                "email VARCHAR(255), full_name VARCHAR(150), linkedin VARCHAR(255))")
    con.commit()
    con.close()
    old_engine = dbmod.engine
    dbmod.engine = create_engine(f"sqlite:///{path}")
    try:
        dbmod._add_missing_columns()
        cols = {c["name"] for c in inspect(dbmod.engine).get_columns("employees")}
        assert {"instagram", "facebook", "x_profile", "tiktok", "youtube", "photo"} <= cols
    finally:
        dbmod.engine = old_engine
