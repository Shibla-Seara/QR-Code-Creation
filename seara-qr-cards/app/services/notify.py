"""In-app notifications for the HR panel (team-wide) and the employee portal (per person)."""
from datetime import timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Notification, NotificationCursor, utcnow

HR, EMPLOYEE = "hr", "employee"


def hr(db: Session, title: str, body: str | None = None, link: str | None = None, kind: str = "info") -> None:
    db.add(Notification(audience=HR, title=title, body=body, link=link, kind=kind))


def employee(db: Session, email: str, title: str, body: str | None = None, link: str | None = "/me",
             kind: str = "info") -> None:
    db.add(Notification(audience=EMPLOYEE, recipient_email=email.lower(), title=title, body=body, link=link, kind=kind))


def _query(audience: str, email: str):
    stmt = select(Notification).where(Notification.audience == audience)
    if audience == EMPLOYEE:
        stmt = stmt.where(Notification.recipient_email == email.lower())
    return stmt


def _cursor(db: Session, audience: str, email: str) -> NotificationCursor | None:
    return db.scalar(select(NotificationCursor).where(NotificationCursor.audience == audience,
                                                      NotificationCursor.email == email.lower()))


def _aware(dt):
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def unread_count(db: Session, audience: str, email: str) -> int:
    cur = _cursor(db, audience, email)
    stmt = _query(audience, email).with_only_columns(func.count())
    if cur:
        stmt = stmt.where(Notification.created_at > cur.last_seen_at)
    return db.scalar(stmt) or 0


def latest(db: Session, audience: str, email: str, limit: int = 100) -> tuple[list[Notification], object]:
    """Return notifications (newest first) and the previous last-seen time, then mark all as read."""
    cur = _cursor(db, audience, email)
    previous = _aware(cur.last_seen_at) if cur else None
    items = db.scalars(_query(audience, email).order_by(Notification.created_at.desc()).limit(limit)).all()
    if cur is None:
        db.add(NotificationCursor(email=email.lower(), audience=audience, last_seen_at=utcnow()))
    else:
        cur.last_seen_at = utcnow()
    db.commit()
    return items, previous


def is_unread(n: Notification, previous) -> bool:
    return previous is None or _aware(n.created_at) > previous
