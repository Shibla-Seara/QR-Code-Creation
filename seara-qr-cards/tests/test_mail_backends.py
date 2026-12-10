"""SMTP and Resend backends, tested without a network."""
import json

import httpx
import pytest

from app.config import settings
from app.services import mailer


def _email():
    return mailer.Email(to=["someone@example.com"], subject="Hello",
                        html='<img src="cid:qrcode"><p>Hi</p>',
                        attachments=[mailer.Attachment("qr.png", b"\x89PNG", "image/png", content_id="qrcode"),
                                     mailer.Attachment("card.vcf", b"BEGIN:VCARD", "text/vcard")])


def test_smtp_backend_builds_inline_and_attachments(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            sent["host"], sent["port"] = host, port
        def starttls(self, context=None): sent["tls"] = True
        def login(self, u, p): sent["login"] = u
        def send_message(self, msg): sent["msg"] = msg
        def __enter__(self): return self
        def __exit__(self, *a): return False

    import smtplib
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    for k, v in {"mail_backend": "smtp", "smtp_host": "smtp.gmail.com", "smtp_port": 587,
                 "smtp_username": "tester@gmail.com", "smtp_password": "app-pass", "mail_sender": ""}.items():
        monkeypatch.setattr(settings, k, v)
    assert mailer.send(_email()) is True
    msg = sent["msg"]
    assert sent["tls"] and sent["login"] == "tester@gmail.com"
    assert "tester@gmail.com" in msg["From"] and msg["To"] == "someone@example.com"
    raw = msg.as_string()
    assert "Content-ID: <qrcode>" in raw and 'filename="card.vcf"' in raw


def test_resend_backend_payload(monkeypatch):
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.update(url=url, json=json, headers=headers)
        return httpx.Response(200, json={"id": "abc"})

    monkeypatch.setattr(mailer.httpx, "post", fake_post)
    for k, v in {"mail_backend": "resend", "resend_api_key": "re_test", "mail_sender": "onboarding@resend.dev"}.items():
        monkeypatch.setattr(settings, k, v)
    assert mailer.send(_email()) is True
    assert captured["url"] == "https://api.resend.com/emails"
    assert captured["headers"]["Authorization"] == "Bearer re_test"
    atts = captured["json"]["attachments"]
    assert any(a.get("content_id") == "qrcode" for a in atts)
    assert "onboarding@resend.dev" in captured["json"]["from"]


def test_failed_send_does_not_raise(monkeypatch):
    monkeypatch.setattr(settings, "mail_backend", "resend")
    monkeypatch.setattr(settings, "resend_api_key", "")
    assert mailer.send(_email()) is False
