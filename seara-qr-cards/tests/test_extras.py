"""Tests for leaver auto-revocation and Apple / Google Wallet passes."""
import base64
import datetime as dt
import io
import json
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from PIL import Image

from app.config import settings
from app.db import SessionLocal, init_db
from app.models import Employee, Status
from app.services import directory_sync, wallet, workflow
from app.services.mailer import OUTBOX


def _photo() -> tuple[bytes, str]:
    from app.services.cards import process_photo
    buf = io.BytesIO()
    Image.new("RGB", (600, 600), (120, 90, 80)).save(buf, format="JPEG")
    return process_photo(buf.getvalue())


def _approved(db, email: str, name: str = "Test Person") -> Employee:
    emp = workflow.invite_employee(db, "hr", email=email, full_name=name, department="Sales")
    inv = [i for i in emp.invites if i.is_valid()][0]
    workflow.submit(db, inv, {"job_title": "Key Account Manager", "mobile": "+971 55 000 0000"}, _photo())
    workflow.approve(db, emp, "hr")
    return emp


@pytest.fixture()
def db():
    init_db()
    with SessionLocal() as s:
        yield s


# ------------------------------------------------------------------ directory sync

def test_directory_sync_report_does_not_revoke(db):
    a = _approved(db, "ds.active@example.com")
    b = _approved(db, "ds.disabled@example.com")
    states = {a.email: "active", b.email: "disabled"}
    OUTBOX.clear()
    res = directory_sync.run_sync(db, mode="report", lookup=lambda e: states.get(e, "active"))
    assert [e.email for e, _ in res.leavers] == [b.email]
    assert res.revoked == []
    db.refresh(b)
    assert b.status == Status.APPROVED.value
    assert OUTBOX and "possible leaver" in OUTBOX[-1].subject.lower()


def test_directory_sync_revoke_and_errors_are_safe(db):
    c = _approved(db, "ds.gone@example.com")
    d = _approved(db, "ds.err@example.com")
    states = {c.email: "missing", d.email: "error"}
    res = directory_sync.run_sync(db, mode="revoke", lookup=lambda e: states.get(e, "active"))
    db.refresh(c)
    db.refresh(d)
    assert c.status == Status.REVOKED.value and "not found" in c.revoke_reason
    assert d.status == Status.APPROVED.value  # lookup error never revokes
    assert d.email in res.errors


def test_directory_sync_safety_brake(db):
    for i in range(7):
        _approved(db, f"ds.brake{i}@example.com")
    res = directory_sync.run_sync(db, mode="revoke", lookup=lambda e: "missing" if "brake" in e else "active")
    assert res.brake_applied and res.revoked == []
    assert db.query(Employee).filter(Employee.email.like("ds.brake%"),
                                     Employee.status == Status.APPROVED.value).count() == 7
    # tidy up so later tests aren't affected
    for e in db.query(Employee).filter(Employee.email.like("ds.brake%")):
        workflow.revoke(db, e, "test", "cleanup")


# ------------------------------------------------------------------ Apple Wallet

def _self_signed(cn: str, key):
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = dt.datetime.now(dt.timezone.utc)
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=30)).sign(key, hashes.SHA256()))


@pytest.fixture()
def apple_config(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cert = _self_signed("Pass Type ID: pass.com.example.cards", key)
    wkey = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    wwdr = _self_signed("Test WWDR", wkey)
    p12 = pkcs12.serialize_key_and_certificates(b"pass", key, cert, None,
                                                serialization.BestAvailableEncryption(b"secret"))
    monkeypatch.setattr(settings, "apple_pass_type_id", "pass.com.example.cards")
    monkeypatch.setattr(settings, "apple_team_id", "ABCDE12345")
    monkeypatch.setattr(settings, "apple_pass_cert_p12_base64", base64.b64encode(p12).decode())
    monkeypatch.setattr(settings, "apple_pass_cert_password", "secret")
    monkeypatch.setattr(settings, "apple_wwdr_cert_base64",
                        base64.b64encode(wwdr.public_bytes(serialization.Encoding.PEM)).decode())
    wallet._apple_signing_material.cache_clear()
    yield cert
    wallet._apple_signing_material.cache_clear()


def test_pkpass_structure_and_signature(db, apple_config):
    emp = _approved(db, "wallet.apple@example.com", "Monique Oliveira")
    data = wallet.build_pkpass(emp)
    zf = zipfile.ZipFile(io.BytesIO(data))
    names = set(zf.namelist())
    assert {"pass.json", "manifest.json", "signature", "icon.png", "icon@2x.png", "logo.png", "thumbnail.png"} <= names
    pj = json.loads(zf.read("pass.json"))
    assert pj["barcodes"][0]["message"] == emp.public_url
    assert pj["generic"]["primaryFields"][0]["value"] == "Monique Oliveira"
    manifest = json.loads(zf.read("manifest.json"))
    import hashlib
    for n, h in manifest.items():
        assert hashlib.sha1(zf.read(n)).hexdigest() == h
    if shutil.which("openssl"):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "manifest.json").write_bytes(zf.read("manifest.json"))
            Path(tmp, "signature").write_bytes(zf.read("signature"))
            r = subprocess.run(["openssl", "cms", "-verify", "-binary", "-inform", "DER", "-noverify",
                                "-in", f"{tmp}/signature", "-content", f"{tmp}/manifest.json", "-out", "/dev/null"],
                               capture_output=True, text=True)
            assert r.returncode == 0, r.stderr


def test_approval_email_attaches_pkpass(db, apple_config):
    OUTBOX.clear()
    _approved(db, "wallet.mail@example.com")
    mail = [m for m in OUTBOX if m.to == ["wallet.mail@example.com"] and "ready" in m.subject][-1]
    assert any(a.filename.endswith(".pkpass") for a in mail.attachments)
    assert "Add to Apple Wallet" in mail.html


# ------------------------------------------------------------------ Google Wallet

@pytest.fixture()
def google_config(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    sa = {"client_email": "wallet@test-project.iam.gserviceaccount.com", "private_key": pem,
          "token_uri": "https://oauth2.googleapis.com/token"}
    monkeypatch.setattr(settings, "google_wallet_issuer_id", "3388000000012345678")
    monkeypatch.setattr(settings, "google_wallet_service_account_json_base64",
                        base64.b64encode(json.dumps(sa).encode()).decode())
    calls = []
    monkeypatch.setattr(wallet, "set_google_pass_state", lambda emp, active: calls.append((emp.slug, active)))
    wallet._google_sa.cache_clear()
    yield key, calls
    wallet._google_sa.cache_clear()


def test_google_save_link(db, google_config):
    key, calls = google_config
    emp = _approved(db, "wallet.google@example.com", "Ahmed Al Mansoori")
    url = wallet.google_save_url(emp)
    assert url.startswith("https://pay.google.com/gp/v/save/")
    claims = jwt.decode(url.rsplit("/", 1)[1], key.public_key(), algorithms=["RS256"], audience="google")
    obj = claims["payload"]["genericObjects"][0]
    assert obj["barcode"]["value"] == emp.public_url
    assert obj["header"]["defaultValue"]["value"] == "Ahmed Al Mansoori"
    assert obj["id"] == f"3388000000012345678.card_{emp.slug}"

    workflow.revoke(db, emp, "hr", "left")
    workflow.reactivate(db, emp, "hr")
    assert calls == [(emp.slug, False), (emp.slug, True)]


def test_wallet_routes_hidden_when_not_configured(db):
    from fastapi.testclient import TestClient
    from app.main import app
    emp = _approved(db, "wallet.none@example.com")
    with TestClient(app) as c:
        assert c.get(f"/c/{emp.slug}/wallet/apple.pkpass").status_code == 404
        assert c.get(f"/c/{emp.slug}/wallet/google", follow_redirects=False).status_code == 404
