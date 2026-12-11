"""Apple Wallet (.pkpass) and Google Wallet passes for employee business cards.

Each pass shows the employee's name, title and contact details, plus a QR code pointing to their
digital card. Employees open the pass at meetings and contacts scan it, so they don't need to find
the QR image in their photos.

Revocation: the QR always points to the live card URL, so a revoked card shows the
"no longer active" page whatever the wallet says. Google passes are also marked as expired
through the Google Wallet API on revoke, and set active again on reactivation.
"""
import base64
import hashlib
import io
import json
import logging
import time
import zipfile
from functools import lru_cache

import httpx
import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import Encoding, pkcs7, pkcs12
from PIL import Image, ImageDraw, ImageFont, ImageOps

from ..config import settings
from ..models import Employee

log = logging.getLogger("wallet")


class WalletError(RuntimeError):
    pass


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return 49, 65, 90


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _initial_icon(size: int, brand=None) -> bytes:
    img = Image.new("RGB", (size, size), _hex_to_rgb(brand.color if brand else settings.page_color))
    draw = ImageDraw.Draw(img)
    letter = ((brand.name if brand else settings.company_name) or "S")[0].upper()
    try:
        font = ImageFont.load_default(size=int(size * 0.6))
    except TypeError:  # very old Pillow
        font = ImageFont.load_default()
    draw.text((size / 2, size / 2), letter, fill=(255, 255, 255), font=font, anchor="mm")
    return _png(img)


def _brand_logo_png(height: int, brand=None) -> bytes:
    """Brand logo scaled to a height (Apple logo area is max 160x50 pt); falls back to an initial."""
    from .cards import _logo
    logo = _logo(brand.logo if brand else settings.brand_logo)
    if logo is None:
        return _initial_icon(height, brand)
    w = int(logo.width * height / logo.height)
    return _png(logo.resize((w, height), Image.Resampling.LANCZOS))


def _thumbnail(photo: bytes | None, size: int) -> bytes | None:
    if not photo:
        return None
    img = Image.open(io.BytesIO(photo)).convert("RGB")
    return _png(ImageOps.fit(img, (size, size), method=Image.Resampling.LANCZOS))


# ====================================================================== Apple Wallet

@lru_cache(maxsize=1)
def _apple_signing_material():
    try:
        p12 = base64.b64decode(settings.apple_pass_cert_p12_base64)
        password = settings.apple_pass_cert_password.encode() if settings.apple_pass_cert_password else None
        key, cert, _extra = pkcs12.load_key_and_certificates(p12, password)
        wwdr_raw = base64.b64decode(settings.apple_wwdr_cert_base64)
        wwdr = (x509.load_pem_x509_certificate(wwdr_raw) if wwdr_raw.lstrip().startswith(b"-----")
                else x509.load_der_x509_certificate(wwdr_raw))
    except Exception as exc:  # noqa: BLE001
        raise WalletError(f"Apple Wallet certificates could not be loaded: {exc}") from exc
    if key is None or cert is None:
        raise WalletError("The .p12 file must contain both the Pass Type ID certificate and its private key.")
    return key, cert, wwdr


def _apple_pass_json(emp: Employee) -> dict:
    r, g, b = _hex_to_rgb(emp.brand_info.color)
    website = emp.website or emp.brand_info.website
    address = emp.address or settings.company_address
    aux = []
    if emp.mobile:
        aux.append({"key": "mobile", "label": "MOBILE", "value": emp.mobile})
    aux.append({"key": "email", "label": "EMAIL", "value": emp.email})
    back = [{"key": "card", "label": "Digital business card", "value": emp.public_url}]
    if emp.phone:
        back.append({"key": "office", "label": "Office", "value": emp.phone})
    if website:
        back.append({"key": "website", "label": "Website", "value": website})
    if emp.linkedin:
        back.append({"key": "linkedin", "label": "LinkedIn", "value": emp.linkedin})
    if address:
        back.append({"key": "address", "label": "Address", "value": address})
    if emp.full_name_ar or emp.job_title_ar:
        back.append({"key": "arabic", "label": "Arabic",
                     "value": " - ".join(x for x in [emp.full_name_ar, emp.job_title_ar] if x)})
    secondary = [{"key": "company", "label": "COMPANY", "value": emp.brand_info.name}]
    if emp.department:
        secondary.append({"key": "dept", "label": "DEPARTMENT", "value": emp.department})
    return {
        "formatVersion": 1,
        "passTypeIdentifier": settings.apple_pass_type_id,
        "teamIdentifier": settings.apple_team_id,
        "serialNumber": emp.slug,
        "organizationName": emp.brand_info.name,
        "description": f"{emp.brand_info.name} business card - {emp.full_name}",
        "foregroundColor": "rgb(255,255,255)",
        "labelColor": "rgb(200,210,225)",
        "backgroundColor": f"rgb({r},{g},{b})",
        "sharingProhibited": False,
        "barcodes": [{"format": "PKBarcodeFormatQR", "message": emp.public_url,
                      "messageEncoding": "iso-8859-1", "altText": "Scan to save my contact"}],
        "generic": {
            "primaryFields": [{"key": "name", "label": (emp.job_title or "").upper(), "value": emp.full_name}],
            "secondaryFields": secondary,
            "auxiliaryFields": aux,
            "backFields": back,
        },
    }


def build_pkpass(emp: Employee) -> bytes:
    if not settings.apple_wallet_enabled:
        raise WalletError("Apple Wallet is not configured.")
    key, cert, wwdr = _apple_signing_material()
    files: dict[str, bytes] = {
        "pass.json": json.dumps(_apple_pass_json(emp), ensure_ascii=False).encode("utf-8"),
        "icon.png": _initial_icon(29), "icon@2x.png": _initial_icon(58), "icon@3x.png": _initial_icon(87),
        "logo.png": _brand_logo_png(40, emp.brand_info), "logo@2x.png": _brand_logo_png(80, emp.brand_info),
        "logo@3x.png": _brand_logo_png(120, emp.brand_info),
    }
    for name, size in (("thumbnail.png", 90), ("thumbnail@2x.png", 180)):
        thumb = _thumbnail(emp.photo, size)
        if thumb:
            files[name] = thumb
    manifest = json.dumps({n: hashlib.sha1(d).hexdigest() for n, d in files.items()}).encode("utf-8")
    signature = (pkcs7.PKCS7SignatureBuilder().set_data(manifest)
                 .add_signer(cert, key, hashes.SHA256()).add_certificate(wwdr)
                 .sign(Encoding.DER, [pkcs7.PKCS7Options.DetachedSignature, pkcs7.PKCS7Options.Binary]))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        zf.writestr("manifest.json", manifest)
        zf.writestr("signature", signature)
    return buf.getvalue()


# ====================================================================== Google Wallet

@lru_cache(maxsize=1)
def _google_sa() -> dict:
    try:
        return json.loads(base64.b64decode(settings.google_wallet_service_account_json_base64))
    except Exception as exc:  # noqa: BLE001
        raise WalletError(f"Google Wallet service account JSON could not be read: {exc}") from exc


def _google_ids(emp: Employee) -> tuple[str, str]:
    issuer = settings.google_wallet_issuer_id
    company = "".join(c for c in settings.company_name.lower() if c.isalnum()) or "company"
    return f"{issuer}.{company}_business_card", f"{issuer}.card_{emp.slug}"


def _localized(value: str) -> dict:
    return {"defaultValue": {"language": "en", "value": value}}


def _google_object(emp: Employee) -> dict:
    class_id, object_id = _google_ids(emp)
    text = []
    if emp.mobile:
        text.append({"id": "mobile", "header": "Mobile", "body": emp.mobile})
    if emp.phone:
        text.append({"id": "office", "header": "Office", "body": emp.phone})
    text.append({"id": "email", "header": "Email", "body": emp.email})
    if emp.department:
        text.append({"id": "dept", "header": "Department", "body": emp.department})
    links = [{"id": "card", "uri": emp.public_url, "description": "Digital business card"}]
    if emp.mobile:
        links.append({"id": "call", "uri": "tel:" + emp.mobile.replace(" ", ""), "description": "Call"})
    links.append({"id": "mail", "uri": f"mailto:{emp.email}", "description": "Email"})
    obj = {
        "id": object_id,
        "classId": class_id,
        "state": "ACTIVE",
        "cardTitle": _localized(emp.brand_info.name),
        "header": _localized(emp.full_name),
        "hexBackgroundColor": emp.brand_info.color,
        "barcode": {"type": "QR_CODE", "value": emp.public_url, "alternateText": "Scan to save my contact"},
        "textModulesData": text,
        "linksModuleData": {"uris": links},
    }
    if emp.job_title:
        obj["subheader"] = _localized(emp.job_title)
    if emp.photo:
        obj["logo"] = {"sourceUri": {"uri": f"{emp.public_url}/photo"},
                       "contentDescription": _localized(emp.full_name)}
    return obj


def google_save_url(emp: Employee) -> str:
    if not settings.google_wallet_enabled:
        raise WalletError("Google Wallet is not configured.")
    sa = _google_sa()
    class_id, _ = _google_ids(emp)
    claims = {
        "iss": sa["client_email"], "aud": "google", "typ": "savetowallet", "iat": int(time.time()),
        "origins": [settings.base_url],
        "payload": {"genericClasses": [{"id": class_id}], "genericObjects": [_google_object(emp)]},
    }
    token = jwt.encode(claims, sa["private_key"], algorithm="RS256")
    return f"https://pay.google.com/gp/v/save/{token}"


def _google_access_token() -> str:
    sa = _google_sa()
    now = int(time.time())
    assertion = jwt.encode({"iss": sa["client_email"], "scope": "https://www.googleapis.com/auth/wallet_object.issuer",
                            "aud": sa.get("token_uri", "https://oauth2.googleapis.com/token"),
                            "iat": now, "exp": now + 3600}, sa["private_key"], algorithm="RS256")
    resp = httpx.post(sa.get("token_uri", "https://oauth2.googleapis.com/token"), timeout=20,
                      data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
    resp.raise_for_status()
    return resp.json()["access_token"]


def set_google_pass_state(emp: Employee, active: bool) -> None:
    """Best effort: mark an already-saved Google pass as EXPIRED/ACTIVE. Never raises."""
    if not settings.google_wallet_enabled:
        return
    try:
        _, object_id = _google_ids(emp)
        resp = httpx.patch(f"https://walletobjects.googleapis.com/walletobjects/v1/genericObject/{object_id}",
                           json={"state": "ACTIVE" if active else "EXPIRED"}, timeout=20,
                           headers={"Authorization": f"Bearer {_google_access_token()}"})
        if resp.status_code not in (200, 404):  # 404 = employee never saved the pass
            log.warning("Google Wallet state update for %s failed: %s %s", emp.slug, resp.status_code, resp.text[:200])
    except Exception as exc:  # noqa: BLE001
        log.warning("Google Wallet state update for %s errored: %s", emp.slug, exc)
