"""Photo processing, QR code generation and vCard building."""
import base64
import io
import re

import segno
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

from ..config import settings
from ..models import Employee

ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}
PHOTO_SIZE = 600  # px, square
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class PhotoError(ValueError):
    pass


def process_photo(raw: bytes) -> tuple[bytes, str]:
    """Validate an uploaded image, fix orientation, crop to a centred square, re-encode as JPEG.

    Re-encoding strips EXIF/GPS metadata and any embedded payloads.
    """
    if not raw:
        raise PhotoError("Please upload a photo.")
    if len(raw) > settings.max_photo_mb * 1024 * 1024:
        raise PhotoError(f"Photo is larger than {settings.max_photo_mb} MB.")
    try:
        img = Image.open(io.BytesIO(raw))
        fmt = img.format
        img.verify()
        img = Image.open(io.BytesIO(raw))
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise PhotoError("The file is not a valid image. Use JPG, PNG or WEBP.")
    if fmt not in ALLOWED_IMAGE_FORMATS:
        raise PhotoError("Only JPG, PNG or WEBP photos are accepted.")
    if min(img.size) < 300:
        raise PhotoError("Photo is too small. Please use an image at least 300 x 300 px.")
    img = ImageOps.exif_transpose(img).convert("RGB")
    img = ImageOps.fit(img, (PHOTO_SIZE, PHOTO_SIZE), method=Image.Resampling.LANCZOS, centering=(0.5, 0.35))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=88, optimize=True)
    return out.getvalue(), "image/jpeg"


@lru_cache(maxsize=4)
def _logo(path: str) -> Image.Image | None:
    f = STATIC_DIR / path
    if not path or not f.is_file():
        return None
    return Image.open(f).convert("RGBA")


def _hex(color: str) -> tuple[int, int, int]:
    h = color.lstrip("#")
    h = "".join(c * 2 for c in h) if len(h) == 3 else h
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return 0, 0, 0


def _qr_image(url: str, scale: int, dark: str, with_logo: bool, logo_path: str | None = None) -> Image.Image:
    """QR as a PIL image, with the company logo on a white badge in the centre.

    Error correction level H recovers up to ~30% damaged modules; the logo badge covers
    about 7% of the code, so it scans reliably.
    """
    qr = segno.make(url, error="h")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=scale, border=4, dark=dark, light="#ffffff")
    img = Image.open(io.BytesIO(buf.getvalue())).convert("RGBA")
    logo = _logo(logo_path or settings.brand_logo) if with_logo else None
    if logo:
        qr_w = img.width - 2 * 4 * scale  # code area without the quiet zone
        target_w = int(qr_w * 0.26)
        ratio = target_w / logo.width
        lg = logo.resize((target_w, max(1, int(logo.height * ratio))), Image.Resampling.LANCZOS)
        pad = max(4, scale)
        bw, bh = lg.width + 2 * pad, lg.height + 2 * pad
        badge = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        ImageDraw.Draw(badge).rounded_rectangle((0, 0, bw - 1, bh - 1), radius=pad * 2, fill=(255, 255, 255, 255))
        badge.alpha_composite(lg, (pad, pad))
        img.alpha_composite(badge, ((img.width - bw) // 2, (img.height - bh) // 2))
    return img.convert("RGB")


def _to_png(img: Image.Image) -> bytes:
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def qr_png(url: str, scale: int = 12, dark: str | None = None, with_logo: bool = True,
           logo_path: str | None = None) -> bytes:
    return _to_png(_qr_image(url, scale, dark or "#000000", with_logo, logo_path))


# QR design choices offered on the HR "Edit design" page. Code colours are all dark enough
# (contrast >= 7:1 on white) to scan reliably; frames are Seara brand colours.
QR_COLORS = {"#000000": "Black", "#1F2A44": "Navy", "#7A1E00": "Dark orange", "#B4000D": "Seara red"}
FRAME_COLORS = {"#FF5300": "Seara orange", "#E30613": "Seara red", "#1D2433": "Charcoal", "#00A46C": "Green"}


def frame_options(emp: Employee) -> dict[str, str]:
    """Frame colours offered for this card: its brand colour first, then the standard ones."""
    brand = emp.brand_info
    opts = {brand.color.upper(): f"{brand.name} colour"}
    for k, v in FRAME_COLORS.items():
        opts.setdefault(k, v)
    return opts


def design_of(emp: Employee) -> tuple[str, str]:
    """(code colour, frame colour) for an employee, falling back to the defaults (frame = brand colour)."""
    dark = emp.qr_color if emp.qr_color in QR_COLORS else "#000000"
    frame = emp.frame_color if emp.frame_color in frame_options(emp) else emp.brand_info.color
    return dark, frame


def employee_qr_card_png(emp: Employee, scale: int = 16) -> bytes:
    dark, frame = design_of(emp)
    return qr_card_png(emp.public_url, emp.full_name, scale=scale, dark=dark, frame_color=frame,
                       logo_path=emp.brand_info.logo)


def employee_qr_svg(emp: Employee) -> bytes:
    return qr_svg(emp.public_url, dark=design_of(emp)[0], logo_path=emp.brand_info.logo)


def employee_qr_png(emp: Employee, scale: int = 12) -> bytes:
    return qr_png(emp.public_url, scale=scale, dark=design_of(emp)[0], logo_path=emp.brand_info.logo)


def qr_card_png(url: str, name: str, scale: int = 16, dark: str = "#000000", frame_color: str | None = None,
                logo_path: str | None = None) -> bytes:
    """Print/share-ready QR: brand logo in the centre, framed in the brand colour, name underneath."""
    code = _qr_image(url, scale, dark, True, logo_path)
    frame = max(24, scale * 3)
    caption_h = scale * 9
    w, h = code.width + 2 * frame, code.height + 2 * frame + caption_h
    card = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=frame * 2, fill=_hex(frame_color or settings.page_color))
    draw.rounded_rectangle((frame, frame, frame + code.width, frame + code.height), radius=frame,
                           fill=(255, 255, 255))
    card.paste(code, (frame, frame))
    size = int(scale * 3.6)
    try:
        font = ImageFont.load_default(size=size)
    except TypeError:
        font = ImageFont.load_default()
    text = name.strip()
    while draw.textlength(text, font=font) > w - 2 * frame and len(text) > 4:
        text = text[:-2].rstrip() + "…" if not text.endswith("…") else text[:-2] + "…"
    draw.text((w / 2, frame + code.height + (caption_h + frame) / 2), text, fill=(255, 255, 255),
              font=font, anchor="mm")
    return _to_png(card)


def qr_svg(url: str, dark: str | None = None, with_logo: bool = True, logo_path: str | None = None) -> bytes:
    """Vector QR for print shops, with the logo embedded in the centre."""
    qr = segno.make(url, error="h")
    scale, border = 10, 4
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=scale, border=border, dark=dark or "#000000", light="#ffffff", xmldecl=False)
    svg = buf.getvalue().decode("utf-8")
    logo = _logo(logo_path or settings.brand_logo) if with_logo else None
    if logo:
        size = (qr.symbol_size(scale=scale, border=border))[0]
        qr_w = size - 2 * border * scale
        lw = qr_w * 0.26
        lh = lw * logo.height / logo.width
        pad = scale
        bw, bh = lw + 2 * pad, lh + 2 * pad
        x, y = (size - bw) / 2, (size - bh) / 2
        b64 = base64.b64encode(_to_png(logo)).decode("ascii")
        overlay = (f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="{pad * 2}" fill="#ffffff"/>'
                   f'<image x="{x + pad:.1f}" y="{y + pad:.1f}" width="{lw:.1f}" height="{lh:.1f}" '
                   f'href="data:image/png;base64,{b64}"/>')
        svg = svg.replace("</svg>", overlay + "</svg>")
    return svg.encode("utf-8")


def _esc(value: str | None) -> str:
    """Escape text per vCard 3.0 (RFC 2426)."""
    if not value:
        return ""
    return (value.replace("\\", "\\\\").replace("\n", "\\n").replace(";", "\\;").replace(",", "\\,"))


def _fold(line: str) -> str:
    """Fold lines longer than 75 octets (RFC 2425)."""
    data = line.encode("utf-8")
    if len(data) <= 75:
        return line
    parts, current = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(current) + len(b) > (75 if not parts else 74):
            parts.append(current.decode("utf-8"))
            current = b""
        current += b
    parts.append(current.decode("utf-8"))
    return "\r\n ".join(parts)


def _split_name(full_name: str) -> tuple[str, str]:
    bits = full_name.strip().split()
    if len(bits) <= 1:
        return full_name.strip(), ""
    return " ".join(bits[:-1]), bits[-1]


def build_vcard(emp: Employee) -> str:
    first, last = _split_name(emp.full_name)
    website = emp.website or emp.brand_info.website
    address = emp.address or settings.company_address
    lines = [
        "BEGIN:VCARD",
        "VERSION:3.0",
        f"N:{_esc(last)};{_esc(first)};;;",
        f"FN:{_esc(emp.full_name)}",
        f"ORG:{_esc(emp.brand_info.name)}" + (f";{_esc(emp.department)}" if emp.department else ""),
    ]
    if emp.job_title:
        lines.append(f"TITLE:{_esc(emp.job_title)}")
    if emp.mobile:
        lines.append(f"TEL;TYPE=CELL,VOICE:{_esc(emp.mobile)}")
    if emp.phone:
        lines.append(f"TEL;TYPE=WORK,VOICE:{_esc(emp.phone)}")
    lines.append(f"EMAIL;TYPE=INTERNET,WORK:{_esc(emp.email)}")
    if website:
        lines.append(f"URL:{_esc(website)}")
    for platform, url in emp.socials:
        lines.append(f"X-SOCIALPROFILE;TYPE={'twitter' if platform == 'x' else platform}:{_esc(url)}")
    if address:
        lines.append(f"ADR;TYPE=WORK:;;{_esc(address)};;;;")
    if emp.full_name_ar or emp.job_title_ar:
        lines.append(f"NOTE:{_esc(' - '.join(x for x in [emp.full_name_ar, emp.job_title_ar] if x))}")
    if emp.photo:
        lines.append("PHOTO;ENCODING=b;TYPE=JPEG:" + base64.b64encode(emp.photo).decode("ascii"))
    lines.append(f"SOURCE:{emp.public_url}")
    lines.append("END:VCARD")
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"


def vcard_filename(emp: Employee) -> str:
    safe = re.sub(r"[^A-Za-z0-9]+", "_", emp.full_name).strip("_") or "contact"
    return f"{safe}.vcf"


def whatsapp_link(number: str | None) -> str | None:
    if not number:
        return None
    digits = re.sub(r"\D", "", number)
    return f"https://wa.me/{digits}" if digits else None
