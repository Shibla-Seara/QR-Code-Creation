"""Scan tracking (who opened a card: device OS, country, city) and the numbers for the HR Stats page."""
import hashlib
import hmac
import ipaddress
import logging
import threading
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Employee, ScanEvent, utcnow

log = logging.getLogger("scans")

RANGES = {"7": ("Last 7 days", 7), "30": ("Last 30 days", 30), "90": ("Last 90 days", 90), "all": ("All time", None)}

_BOTS = ("bot", "crawler", "spider", "facebookexternalhit", "whatsapp", "slackbot", "telegrambot", "preview",
         "linkedinbot", "skypeuripreview", "headless")


def is_bot(ua: str) -> bool:
    ua = (ua or "").lower()
    return any(b in ua for b in _BOTS)


def detect_os(ua: str) -> str:
    u = (ua or "").lower()
    if "iphone" in u or "ipod" in u:
        return "iPhone"
    if "ipad" in u:
        return "iPad"
    if "android" in u:
        return "Android"
    if "cros" in u:
        return "ChromeOS"
    if "windows" in u:
        return "Windows"
    if "mac os x" in u or "macintosh" in u:
        return "Mac OS X"
    if "linux" in u:
        return "Linux"
    return "Other"


def _visitor(ip: str, ua: str) -> str:
    return hmac.new(settings.secret_key.encode(), f"{ip}|{ua}".encode(), hashlib.sha256).hexdigest()[:32]


def _public_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_global


# ---------------------------------------------------------------- recording

def record(db: Session, emp: Employee, ip: str, ua: str, headers) -> int | None:
    """Count a card view. Returns the event id when a background location lookup is wanted."""
    if is_bot(ua):
        return None
    db.execute(update(Employee).where(Employee.id == emp.id).values(scan_count=Employee.scan_count + 1))
    cc = (headers.get("cf-ipcountry") or "").upper()
    ev = ScanEvent(employee_id=emp.id, visitor=_visitor(ip, ua), os=detect_os(ua),
                   country_code=cc if len(cc) == 2 and cc not in ("XX", "T1") else None)
    db.add(ev)
    db.commit()
    if settings.geoip_lookup.lower() in ("", "off", "none", "0") or not _public_ip(ip):
        return None
    return ev.id


_cache: dict[str, tuple[str | None, str | None, str | None]] = {}
_lock = threading.Lock()


def lookup(ip: str) -> tuple[str | None, str | None, str | None]:
    """(country_code, country, city) for an IP, or Nones. Cached in memory."""
    with _lock:
        if ip in _cache:
            return _cache[ip]
    result = (None, None, None)
    try:
        r = httpx.get(settings.geoip_lookup.replace("{ip}", ip), timeout=4)
        d = r.json() if r.status_code == 200 else {}
        if d.get("success", True) is not False and d.get("status", "success") != "fail":
            cc = d.get("country_code") or d.get("countryCode")
            result = ((cc or "").upper()[:2] or None, (d.get("country") or d.get("country_name") or None),
                      d.get("city") or None)
    except Exception as exc:  # network errors must never break a card view
        log.info("Location lookup failed: %s", exc)
    with _lock:
        if len(_cache) > 5000:
            _cache.clear()
        _cache[ip] = result
    return result


def locate_event(event_id: int, ip: str) -> None:
    """Background task: fill in country/city for one scan."""
    from ..db import SessionLocal
    cc, country, city = lookup(ip)
    if not (cc or country or city):
        return
    with SessionLocal() as db:
        ev = db.get(ScanEvent, event_id)
        if ev:
            ev.country_code = ev.country_code or cc
            ev.country, ev.city = country, city
            db.commit()


# ---------------------------------------------------------------- stats

def flag(cc: str | None) -> str:
    if not cc or len(cc) != 2 or not cc.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in cc.upper())


def _table(counter: Counter, total: int, limit: int = 100) -> list[dict]:
    rows = []
    for i, (key, n) in enumerate(counter.most_common(limit), start=1):
        rows.append({"rank": i, "key": key, "scans": n, "pct": round(100 * n / total) if total else 0})
    return rows


def build(db: Session, range_key: str, tz) -> dict:
    label, days = RANGES.get(range_key, RANGES["30"])
    now = utcnow()
    since = now - timedelta(days=days) if days else None
    stmt = select(ScanEvent.employee_id, ScanEvent.created_at, ScanEvent.visitor, ScanEvent.os,
                  ScanEvent.country_code, ScanEvent.country, ScanEvent.city)
    if since:
        stmt = stmt.where(ScanEvent.created_at >= since)
    rows = db.execute(stmt).all()

    total = len(rows)
    unique = len({(r.employee_id, r.visitor) for r in rows})

    # Daily buckets in local (Dubai) time
    def local_day(dt: datetime) -> date:
        dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(tz).date()

    today = now.astimezone(tz).date()
    first = today - timedelta(days=days - 1) if days else (min((local_day(r.created_at) for r in rows), default=today))
    per_day: dict[date, list] = {}
    for r in rows:
        per_day.setdefault(local_day(r.created_at), []).append(r)
    span = (today - first).days + 1
    step = 1 if span <= 120 else 7  # long ranges: weekly bars
    series = []
    d = first
    while d <= today:
        bucket = [r for k in range(step) for r in per_day.get(d + timedelta(days=k), [])]
        series.append({"day": d, "total": len(bucket), "unique": len({(r.employee_id, r.visitor) for r in bucket})})
        d += timedelta(days=step)

    os_c = Counter(r.os or "Other" for r in rows)
    country_c, names = Counter(), {}
    for r in rows:
        key = r.country_code or "??"
        country_c[key] += 1
        if r.country:
            names[key] = r.country
    city_c = Counter(r.city for r in rows if r.city)
    emp_c = Counter(r.employee_id for r in rows)
    emps = {e.id: e for e in db.scalars(select(Employee).where(Employee.id.in_(list(emp_c)))).all()} if emp_c else {}

    countries = _table(country_c, total)
    for row in countries:
        row["flag"] = flag(row["key"])
        row["name"] = names.get(row["key"]) or ("Unknown" if row["key"] == "??" else row["key"])
    by_qr = _table(emp_c, total)
    for row in by_qr:
        e = emps.get(row["key"])
        row["emp"] = e
    located = sum(1 for r in rows if r.city or r.country)

    from sqlalchemy import func
    from ..models import Status
    return {
        "range_key": range_key if range_key in RANGES else "30", "range_label": label, "ranges": RANGES,
        "total": total, "unique": unique, "series": series, "step": step,
        "active_qr": db.scalar(select(func.count()).select_from(Employee).where(Employee.status == Status.APPROVED.value)) or 0,
        "all_time_views": db.scalar(select(func.coalesce(func.sum(Employee.scan_count), 0))) or 0,
        "tracked_since": db.scalar(select(func.min(ScanEvent.created_at))),
        "os": _table(os_c, total), "countries": countries, "cities": _table(city_c, total),
        "by_qr": [r for r in by_qr if r["emp"]], "located": located,
    }
