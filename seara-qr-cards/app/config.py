"""Application settings, read from environment variables (see .env.example)."""
import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _list(name: str) -> list[str]:
    return [v.strip().lower() for v in os.getenv(name, "").split(",") if v.strip()]


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", "sqlite:///./seara_cards.db")
    # Railway provides postgres:// or postgresql:// - SQLAlchemy + psycopg3 needs postgresql+psycopg://
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


@dataclass
class Settings:
    # Core
    base_url: str = field(default_factory=lambda: os.getenv("BASE_URL", "http://localhost:8000").rstrip("/"))
    secret_key: str = field(default_factory=lambda: os.getenv("SECRET_KEY", "dev-only-change-me"))
    database_url: str = field(default_factory=_database_url)
    environment: str = field(default_factory=lambda: os.getenv("ENVIRONMENT", "development"))

    # Branding / company defaults shown on every card
    company_name: str = field(default_factory=lambda: os.getenv("COMPANY_NAME", "Seara"))
    company_website: str = field(default_factory=lambda: os.getenv("COMPANY_WEBSITE", "https://www.searafoodsme.com/"))
    company_address: str = field(default_factory=lambda: os.getenv(
        "COMPANY_ADDRESS", "725 Sheikh Zayed Rd AC01, Office 206-209, Dubai, United Arab Emirates"))
    brand_color: str = field(default_factory=lambda: os.getenv("BRAND_COLOR", "#E30613"))  # Seara red
    brand_accent: str = field(default_factory=lambda: os.getenv("BRAND_ACCENT", "#FFE600"))  # Seara yellow
    # Seara orange, Pantone 021 C (R255 G83 B0). Used for every generated business card:
    # the public card page background, the QR download frame and the wallet pass.
    # Set with CARD_COLOR. The older PAGE_COLOR variable is ignored on purpose, so a value left over
    # from an earlier deployment can't turn the cards red again.
    page_color: str = field(default_factory=lambda: os.getenv("CARD_COLOR", "#FF5300"))
    brand_logo: str = field(default_factory=lambda: os.getenv("BRAND_LOGO", "brand/seara-logo.png"))  # under app/static
    # Logo shown on the business card above the photo. Drop the bilingual Seara / سيارا logo in as
    # app/static/brand/seara-logo-card.png (transparent PNG) and it's used automatically.
    card_logo_override: str = field(default_factory=lambda: os.getenv("CARD_LOGO", ""))

    # Company social media, shown as "Follow <company>" on every card (leave blank to hide)
    company_linkedin: str = field(default_factory=lambda: os.getenv("COMPANY_LINKEDIN", ""))
    company_instagram: str = field(default_factory=lambda: os.getenv("COMPANY_INSTAGRAM", ""))
    company_facebook: str = field(default_factory=lambda: os.getenv("COMPANY_FACEBOOK", ""))
    company_x: str = field(default_factory=lambda: os.getenv("COMPANY_X", ""))
    company_youtube: str = field(default_factory=lambda: os.getenv("COMPANY_YOUTUBE", ""))
    company_tiktok: str = field(default_factory=lambda: os.getenv("COMPANY_TIKTOK", ""))
    company_contact_email: str = field(default_factory=lambda: os.getenv("COMPANY_CONTACT_EMAIL", ""))

    # Employee portal: who may sign in with an email code (comma-separated domains).
    # People who already have a card or request can always sign in with their own email.
    employee_email_domains: list[str] = field(default_factory=lambda: _list("EMPLOYEE_EMAIL_DOMAINS"))
    # Minimum length for employee account passwords (sign-up page)
    min_password_length: int = field(default_factory=lambda: int(os.getenv("MIN_PASSWORD_LENGTH", "8")))

    # Scan statistics: IP -> country/city lookup, done in the background after a card is opened.
    # "{ip}" is replaced by the visitor's IP. Set GEOIP_LOOKUP=off to disable (then only a Cloudflare
    # CF-IPCountry header, if present, gives the country). The IP itself is never stored.
    geoip_lookup: str = field(default_factory=lambda: os.getenv("GEOIP_LOOKUP", "https://ipwho.is/{ip}").strip())

    # Workflow rules
    invite_valid_hours: int = field(default_factory=lambda: int(os.getenv("INVITE_VALID_HOURS", "72")))
    max_rejections: int = field(default_factory=lambda: int(os.getenv("MAX_REJECTIONS", "3")))
    max_photo_mb: int = field(default_factory=lambda: int(os.getenv("MAX_PHOTO_MB", "5")))

    # HR access
    hr_admin_emails: list[str] = field(default_factory=lambda: _list("HR_ADMIN_EMAILS"))
    hr_approver_emails: list[str] = field(default_factory=lambda: _list("HR_APPROVER_EMAILS"))
    # HR team login: one shared email + one password for the whole HR team (HR_EMAIL / HR_PASSWORD).
    # LOCAL_ADMIN_EMAIL / LOCAL_ADMIN_PASSWORD are still read for older deployments.
    local_admin_email: str = field(default_factory=lambda: (
        os.getenv("HR_EMAIL") or os.getenv("LOCAL_ADMIN_EMAIL", "")).strip().lower())
    local_admin_password: str = field(default_factory=lambda: os.getenv("HR_PASSWORD") or os.getenv("LOCAL_ADMIN_PASSWORD", ""))

    # Microsoft Entra ID (SSO + Graph mail)
    azure_tenant_id: str = field(default_factory=lambda: os.getenv("AZURE_TENANT_ID", ""))
    azure_client_id: str = field(default_factory=lambda: os.getenv("AZURE_CLIENT_ID", ""))
    azure_client_secret: str = field(default_factory=lambda: os.getenv("AZURE_CLIENT_SECRET", ""))

    # Email
    mail_backend: str = field(default_factory=lambda: os.getenv("MAIL_BACKEND", "console").strip().lower())  # console | graph | smtp | resend
    mail_sender: str = field(default_factory=lambda: os.getenv("MAIL_SENDER", ""))  # shared mailbox UPN
    hr_notify_email: str = field(default_factory=lambda: os.getenv("HR_NOTIFY_EMAIL", ""))
    mail_sender_name: str = field(default_factory=lambda: os.getenv("MAIL_SENDER_NAME", ""))

    # SMTP (e.g. Gmail with an App Password). NOTE: Railway blocks SMTP on Trial/Hobby plans.
    smtp_host: str = field(default_factory=lambda: os.getenv("SMTP_HOST", ""))
    smtp_port: int = field(default_factory=lambda: int(os.getenv("SMTP_PORT", "587")))
    smtp_username: str = field(default_factory=lambda: os.getenv("SMTP_USERNAME", ""))
    smtp_password: str = field(default_factory=lambda: os.getenv("SMTP_PASSWORD", ""))

    # Resend (HTTPS email API, works on every Railway plan)
    resend_api_key: str = field(default_factory=lambda: os.getenv("RESEND_API_KEY", ""))

    # Leaver detection via Microsoft Entra ID (needs Graph application permission User.Read.All)
    # off = disabled | report = email HR a list only | revoke = revoke automatically and email HR
    directory_sync_mode: str = field(default_factory=lambda: os.getenv("DIRECTORY_SYNC_MODE", "off").strip().lower())
    directory_sync_interval_hours: float = field(
        default_factory=lambda: float(os.getenv("DIRECTORY_SYNC_INTERVAL_HOURS", "24")))

    # Apple Wallet (requires Apple Developer Program membership + Pass Type ID certificate)
    apple_pass_type_id: str = field(default_factory=lambda: os.getenv("APPLE_PASS_TYPE_ID", ""))
    apple_team_id: str = field(default_factory=lambda: os.getenv("APPLE_TEAM_ID", ""))
    apple_pass_cert_p12_base64: str = field(default_factory=lambda: os.getenv("APPLE_PASS_CERT_P12_BASE64", ""))
    apple_pass_cert_password: str = field(default_factory=lambda: os.getenv("APPLE_PASS_CERT_PASSWORD", ""))
    apple_wwdr_cert_base64: str = field(default_factory=lambda: os.getenv("APPLE_WWDR_CERT_BASE64", ""))

    # Google Wallet (Google Pay & Wallet Console issuer + service account)
    google_wallet_issuer_id: str = field(default_factory=lambda: os.getenv("GOOGLE_WALLET_ISSUER_ID", ""))
    google_wallet_service_account_json_base64: str = field(
        default_factory=lambda: os.getenv("GOOGLE_WALLET_SERVICE_ACCOUNT_JSON_BASE64", ""))

    @property
    def card_logo(self) -> str:
        from pathlib import Path
        static = Path(__file__).parent / "static"
        for candidate in (self.card_logo_override, "brand/seara-logo-card.png"):
            if candidate and (static / candidate).is_file():
                return candidate
        return self.brand_logo

    @property
    def apple_wallet_enabled(self) -> bool:
        return bool(self.apple_pass_type_id and self.apple_team_id and self.apple_pass_cert_p12_base64
                    and self.apple_wwdr_cert_base64)

    @property
    def google_wallet_enabled(self) -> bool:
        return bool(self.google_wallet_issuer_id and self.google_wallet_service_account_json_base64)

    @property
    def directory_sync_enabled(self) -> bool:
        return self.directory_sync_mode in {"report", "revoke"} and bool(
            self.azure_tenant_id and self.azure_client_id and self.azure_client_secret)

    @property
    def company_socials(self) -> list[tuple[str, str]]:
        pairs = [("linkedin", self.company_linkedin), ("instagram", self.company_instagram),
                 ("facebook", self.company_facebook), ("x", self.company_x),
                 ("youtube", self.company_youtube), ("tiktok", self.company_tiktok)]
        return [(k, v) for k, v in pairs if v]

    @property
    def sso_enabled(self) -> bool:
        return bool(self.azure_tenant_id and self.azure_client_id and self.azure_client_secret)

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"


settings = Settings()
