from datetime import timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi.templating import Jinja2Templates

from .config import settings
from .models import REJECTION_REASONS, SOCIAL_PLATFORMS, Status

TEMPLATE_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

try:
    _DUBAI = ZoneInfo("Asia/Dubai")
except ZoneInfoNotFoundError:  # Windows without the tzdata package: Dubai is UTC+4 all year (no DST)
    _DUBAI = timezone(timedelta(hours=4), "GST")


def fmt_dt(value) -> str:
    """DD/MM/YYYY HH:MM in Dubai time."""
    if not value:
        return "-"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_DUBAI).strftime("%d/%m/%Y %H:%M")


templates.env.filters["dt"] = fmt_dt
from .brands import BRANDS  # noqa: E402

templates.env.globals.update(settings=settings, BRANDS=BRANDS, Status=Status, REJECTION_REASONS=REJECTION_REASONS,
                             SOCIAL_PLATFORMS=SOCIAL_PLATFORMS)


def render(name: str, **ctx) -> str:
    return templates.env.get_template(name).render(**ctx)
