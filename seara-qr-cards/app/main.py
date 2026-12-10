import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from .config import settings
from .db import init_db
from .routes import auth, hr, portal, public
from .security import LoginRequired
from .services import directory_sync
from .templating import templates

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.is_production and settings.secret_key == "dev-only-change-me":
        raise RuntimeError("Set SECRET_KEY before running in production.")
    init_db()
    log.info("Started. Base URL: %s | SSO: %s | Mail: %s | Directory sync: %s | Wallet: apple=%s google=%s",
             settings.base_url, settings.sso_enabled, settings.mail_backend,
             settings.directory_sync_mode if settings.directory_sync_enabled else "off",
             settings.apple_wallet_enabled, settings.google_wallet_enabled)
    task = asyncio.create_task(directory_sync.sync_loop()) if settings.directory_sync_enabled else None
    yield
    if task:
        task.cancel()


app = FastAPI(title=f"{settings.company_name} digital business cards", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)

app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, session_cookie="seara_session",
                   max_age=8 * 3600, same_site="lax", https_only=settings.is_production)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if settings.is_production:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.url.path.startswith(("/hr", "/f/", "/me")):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.exception_handler(LoginRequired)
async def login_required_handler(request: Request, _exc: LoginRequired):
    return RedirectResponse("/hr/login", status_code=303)


@app.exception_handler(portal.EmployeeLoginRequired)
async def employee_login_required_handler(request: Request, _exc):
    return RedirectResponse("/me/login", status_code=303)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    messages = {404: "We couldn't find that page.", 403: "You don't have access to this page.",
                410: "This page is no longer available."}
    return templates.TemplateResponse(request, "public/error.html", {
        "code": exc.status_code, "message": exc.detail if exc.status_code in (400, 403, 429) and exc.detail
        else messages.get(exc.status_code, "Something went wrong."),
    }, status_code=exc.status_code)


app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
app.include_router(auth.router)
app.include_router(hr.router)
app.include_router(portal.router)
app.include_router(public.router)
