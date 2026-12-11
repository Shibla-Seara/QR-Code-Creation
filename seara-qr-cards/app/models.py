"""Database models.

Card status lifecycle (state machine):

    invited -> submitted -> approved -> revoked
                  |   ^         |          |
                  v   |         +-> (edit) +-> approved (reactivate)
               rejected --(max rejections)--> escalated
"""
import enum
import secrets
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Integer, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_slug() -> str:
    # Short, unguessable public id used in the QR URL, e.g. /c/k3J9xQ2mPa
    return secrets.token_urlsafe(8).replace("-", "x").replace("_", "y")[:10]


class Status(str, enum.Enum):
    INVITED = "invited"
    SUBMITTED = "submitted"
    REJECTED = "rejected"
    ESCALATED = "escalated"
    APPROVED = "approved"
    REVOKED = "revoked"

    @property
    def label(self) -> str:
        return {
            "invited": "Invited",
            "submitted": "Pending review",
            "rejected": "Rejected - awaiting fix",
            "escalated": "Escalated",
            "approved": "Active",
            "revoked": "Revoked",
        }[self.value]


class Employee(Base):
    __tablename__ = "employees"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(16), unique=True, index=True, default=new_slug)
    status: Mapped[str] = mapped_column(String(20), default=Status.INVITED.value, index=True)

    # Set by HR at invite time (trusted)
    email: Mapped[str] = mapped_column(String(255), index=True)
    full_name: Mapped[str] = mapped_column(String(150))
    employee_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    department: Mapped[str | None] = mapped_column(String(120), nullable=True)
    brand: Mapped[str | None] = mapped_column(String(20), nullable=True)  # seara (empty) | friboi | jbs

    # Filled by employee
    full_name_ar: Mapped[str | None] = mapped_column(String(150), nullable=True)
    job_title: Mapped[str | None] = mapped_column(String(150), nullable=True)
    job_title_ar: Mapped[str | None] = mapped_column(String(150), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    mobile: Mapped[str | None] = mapped_column(String(40), nullable=True)
    whatsapp: Mapped[str | None] = mapped_column(String(40), nullable=True)
    linkedin: Mapped[str | None] = mapped_column(String(255), nullable=True)
    instagram: Mapped[str | None] = mapped_column(String(255), nullable=True)
    facebook: Mapped[str | None] = mapped_column(String(255), nullable=True)
    x_profile: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tiktok: Mapped[str | None] = mapped_column(String(255), nullable=True)
    youtube: Mapped[str | None] = mapped_column(String(255), nullable=True)
    photo: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    photo_mime: Mapped[str | None] = mapped_column(String(40), nullable=True)

    # Overrides of company defaults (optional, HR-editable)
    website: Mapped[str | None] = mapped_column(String(255), nullable=True)
    address: Mapped[str | None] = mapped_column(String(300), nullable=True)

    # Workflow
    rejection_count: Mapped[int] = mapped_column(Integer, default=0)
    last_rejection_reasons: Mapped[str | None] = mapped_column(Text, nullable=True)  # newline separated
    last_rejection_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    flagged_fields: Mapped[str | None] = mapped_column(String(300), nullable=True)  # comma separated
    revoke_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)

    # QR design (HR "Edit design"); empty = defaults (black code, Seara orange frame)
    qr_color: Mapped[str | None] = mapped_column(String(9), nullable=True)
    frame_color: Mapped[str | None] = mapped_column(String(9), nullable=True)

    scan_count: Mapped[int] = mapped_column(Integer, default=0)
    vcard_downloads: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    invites: Mapped[list["Invite"]] = relationship(back_populates="employee", cascade="all, delete-orphan")
    audit: Mapped[list["AuditLog"]] = relationship(back_populates="employee", cascade="all, delete-orphan",
                                                    order_by="AuditLog.created_at.desc()")

    @property
    def status_enum(self) -> Status:
        return Status(self.status)

    @property
    def brand_info(self):
        from .brands import get
        return get(self.brand)

    @property
    def flagged(self) -> set[str]:
        return {f for f in (self.flagged_fields or "").split(",") if f}

    @property
    def socials(self) -> list[tuple[str, str]]:
        """(platform, url) pairs this employee filled in, in display order."""
        # Only LinkedIn is shown. Older values in the other columns are kept in the database but not shown.
        return [("linkedin", self.linkedin)] if self.linkedin else []

    @property
    def public_url(self) -> str:
        from .config import settings
        return f"{settings.base_url}/c/{self.slug}"


class Invite(Base):
    """Single-use, expiring link that lets an employee fill or fix their card."""
    __tablename__ = "invites"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True,
                                       default=lambda: secrets.token_urlsafe(32))
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), index=True)
    purpose: Mapped[str] = mapped_column(String(20), default="initial")  # initial | resubmit | update
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    employee: Mapped[Employee] = relationship(back_populates="invites")

    def is_valid(self) -> bool:
        exp = self.expires_at if self.expires_at.tzinfo else self.expires_at.replace(tzinfo=timezone.utc)
        return self.used_at is None and self.cancelled_at is None and exp > utcnow()


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"),
                                                     nullable=True, index=True)
    actor: Mapped[str] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(50))
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    employee: Mapped[Employee | None] = relationship(back_populates="audit")


# Rejection reason codes shown to HR (and echoed to the employee)
REJECTION_REASONS = {
    "photo_quality": ("Photo is not professional or not clear", "photo"),
    "photo_background": ("Photo background is not suitable", "photo"),
    "job_title": ("Job title does not match HR records", "job_title"),
    "name_format": ("Name format is incorrect", "full_name_ar"),
    "phone_invalid": ("Phone number is invalid or incomplete", "mobile"),
    "linkedin_invalid": ("LinkedIn link is invalid", "linkedin"),
    "other": ("Other (see comment)", ""),
}


SOCIAL_PLATFORMS = {
    # key: (label, base URL used when the employee types only a username)
    "linkedin": ("LinkedIn", "https://www.linkedin.com/in/"),
    "instagram": ("Instagram", "https://www.instagram.com/"),
    "facebook": ("Facebook", "https://www.facebook.com/"),
    "x": ("X", "https://x.com/"),
    "youtube": ("YouTube", "https://www.youtube.com/@"),
    "tiktok": ("TikTok", "https://www.tiktok.com/@"),
}
SOCIAL_FIELD = {"linkedin": "linkedin", "instagram": "instagram", "facebook": "facebook", "x": "x_profile",
                "youtube": "youtube", "tiktok": "tiktok"}


# ====================================================================== portal, requests, notifications

class CardRequest(Base):
    """An employee asking HR for a new e-business card, or for a change to their card."""
    __tablename__ = "card_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    full_name: Mapped[str] = mapped_column(String(150))
    department: Mapped[str | None] = mapped_column(String(120), nullable=True)
    employee_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    brand: Mapped[str | None] = mapped_column(String(20), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), default="new")  # new | change
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending | accepted | declined
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    employee_id: Mapped[int | None] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    @property
    def kind_label(self) -> str:
        return "New card" if self.kind == "new" else "Change to card"


class Notification(Base):
    """In-app notification. audience 'hr' = whole HR team; 'employee' = one person (recipient_email)."""
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    audience: Mapped[str] = mapped_column(String(10), index=True)  # hr | employee
    recipient_email: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(30), default="info")  # info | success | warning | action
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    link: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class NotificationCursor(Base):
    """When each person last opened their notifications (everything newer is unread)."""
    __tablename__ = "notification_cursors"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    audience: Mapped[str] = mapped_column(String(10))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LoginCode(Base):
    """One-time 6-digit sign-in code for the employee portal (stored hashed)."""
    __tablename__ = "login_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    code_hash: Mapped[str] = mapped_column(String(128))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ScanEvent(Base):
    """One view of a public card (a QR scan or a tap on the link). Used by the HR Stats page.

    No IP address is stored: "visitor" is a keyed hash of IP + browser, used only to count unique scans.
    Country and city come from a Cloudflare header or an IP lookup done after the page is served.
    """
    __tablename__ = "scan_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    visitor: Mapped[str] = mapped_column(String(64), index=True)
    os: Mapped[str | None] = mapped_column(String(40), nullable=True)
    country_code: Mapped[str | None] = mapped_column(String(2), nullable=True)
    country: Mapped[str | None] = mapped_column(String(80), nullable=True)
    city: Mapped[str | None] = mapped_column(String(120), nullable=True)


class EmployeeAccount(Base):
    """Employee portal account: organization email + password (created on the sign-up page).

    The password is stored only as a salted scrypt hash. The account can be used once the
    employee has proved they own the mailbox with a one-time email code (verified_at).
    """
    __tablename__ = "employee_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(150))
    password_hash: Mapped[str] = mapped_column(String(255))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MailboxConnection(Base):
    """Delegated Microsoft 365 connection used to send email (MAIL_BACKEND=mailbox).

    Holds an encrypted MSAL token cache (refresh token), never a password.
    """
    __tablename__ = "mailbox_connections"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_email: Mapped[str] = mapped_column(String(255))
    token_cache_encrypted: Mapped[str] = mapped_column(Text)
    connected_by: Mapped[str] = mapped_column(String(255))
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
