"""Company brands a business card can belong to (Seara, Friboi, JBS).

Each brand has a display name, a colour (card background, QR frame, wallet pass), a logo shown on the
card and in the centre of the QR code, and a default website. Logos live in app/static/brand/:

    seara-logo.png    (seara-logo-card.png, if present, is used on the card itself)
    friboi-logo.png
    jbs-logo.png

Replace a PNG with the real logo (transparent background, about 600 px wide) and redeploy.
Values can also be changed without code through environment variables, e.g.
BRAND_FRIBOI_COLOR=#C8102E, BRAND_JBS_WEBSITE=https://jbs.com.br/, BRAND_JBS_NAME=JBS.
"""
import os
from dataclasses import dataclass
from pathlib import Path

from .config import settings

STATIC = Path(__file__).parent / "static"
DEFAULT_BRAND = "seara"


@dataclass(frozen=True)
class Brand:
    key: str
    name: str
    color: str
    logo: str        # used in the QR centre, emails and wallet
    card_logo: str   # used on the card above the photo
    website: str


def _env(key: str, field: str, default: str) -> str:
    return (os.getenv(f"BRAND_{key.upper()}_{field}") or default).strip()


def _build() -> dict[str, Brand]:
    raw = {
        "seara": (settings.company_name, settings.page_color, settings.brand_logo, settings.card_logo,
                  settings.company_website),
        "friboi": ("Friboi", "#C8102E", "brand/friboi-logo.png", "", "https://www.friboi.com.br/"),
        "jbs": ("JBS", "#2E3192", "brand/jbs-logo.png", "", "https://jbs.com.br/"),
    }
    out = {}
    for key, (name, color, logo, card_logo, website) in raw.items():
        logo = _env(key, "LOGO", logo)
        card_logo = _env(key, "CARD_LOGO", card_logo) or logo
        if not (STATIC / card_logo).is_file():
            card_logo = logo
        out[key] = Brand(key=key, name=_env(key, "NAME", name), color=_env(key, "COLOR", color).upper(),
                         logo=logo, card_logo=card_logo, website=_env(key, "WEBSITE", website))
    return out


BRANDS = _build()


def get(key: str | None) -> Brand:
    return BRANDS.get((key or "").strip().lower(), BRANDS[DEFAULT_BRAND])


def clean_key(key: str | None) -> str | None:
    """Validated brand key to store (None = default brand)."""
    key = (key or "").strip().lower()
    if not key or key == DEFAULT_BRAND:
        return None
    if key not in BRANDS:
        from .services.workflow import WorkflowError
        raise WorkflowError(f"Unknown brand '{key}'. Use one of: {', '.join(BRANDS)}.")
    return key
