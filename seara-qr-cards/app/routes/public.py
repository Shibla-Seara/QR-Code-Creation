from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import Employee, Status
from ..security import client_ip, csrf_token, form_limiter, verify_csrf
from ..services import scans, wallet, workflow
from ..services.cards import (PhotoError, build_vcard, employee_qr_png, employee_qr_svg, process_photo,
                              vcard_filename, whatsapp_link)
from ..templating import templates

router = APIRouter()


# ---------------------------------------------------------------- employee form

@router.get("/f/{token}", response_class=HTMLResponse)
def form_page(request: Request, token: str, db: Session = Depends(get_db)):
    inv = workflow.find_invite(db, token)
    if not inv or not inv.is_valid():
        return templates.TemplateResponse(request, "public/link_invalid.html", status_code=410)
    return templates.TemplateResponse(request, "public/form.html", {
        "emp": inv.employee, "inv": inv, "csrf": csrf_token(request),
        "errors": request.session.pop("form_errors", []), "values": request.session.pop("form_values", {}),
    })


@router.get("/f/{token}/photo")
def form_photo(token: str, db: Session = Depends(get_db)):
    inv = workflow.find_invite(db, token)
    if not inv or not inv.is_valid() or not inv.employee.photo:
        raise HTTPException(404)
    return Response(inv.employee.photo, media_type=inv.employee.photo_mime or "image/jpeg",
                    headers={"Cache-Control": "no-store"})


@router.post("/f/{token}", dependencies=[Depends(verify_csrf)])
async def form_submit(request: Request, token: str, photo: UploadFile | None = File(None),
                      db: Session = Depends(get_db)):
    form_limiter.check(client_ip(request))
    inv = workflow.find_invite(db, token)
    if not inv or not inv.is_valid():
        return templates.TemplateResponse(request, "public/link_invalid.html", status_code=410)
    form = await request.form()
    data = {k: str(form.get(k, "")) for k in workflow.EMPLOYEE_FIELDS}
    errors = []
    if not form.get("consent"):
        errors.append("Please confirm that your details can be shown on your public business card.")
    processed = None
    if photo and photo.filename:
        try:
            processed = process_photo(await photo.read())
        except PhotoError as exc:
            errors.append(str(exc))
    if not errors:
        try:
            workflow.submit(db, inv, data, processed)
            return RedirectResponse("/submitted", status_code=303)
        except workflow.WorkflowError as exc:
            db.rollback()
            errors.append(str(exc))
    request.session["form_errors"] = errors
    request.session["form_values"] = data
    return RedirectResponse(f"/f/{token}", status_code=303)


@router.get("/submitted", response_class=HTMLResponse)
def form_done(request: Request):
    return templates.TemplateResponse(request, "public/submitted.html")


# ---------------------------------------------------------------- public card

def _card(db: Session, slug: str) -> Employee:
    emp = db.scalar(select(Employee).where(Employee.slug == slug))
    if not emp:
        raise HTTPException(404)
    return emp


@router.get("/c/{slug}", response_class=HTMLResponse)
def card_page(request: Request, slug: str, background: BackgroundTasks, db: Session = Depends(get_db)):
    emp = _card(db, slug)
    if emp.status_enum == Status.REVOKED:
        return templates.TemplateResponse(request, "public/card_revoked.html", {"emp": emp}, status_code=410)
    if emp.status_enum != Status.APPROVED:
        raise HTTPException(404)
    ip = client_ip(request)
    event_id = scans.record(db, emp, ip, request.headers.get("user-agent", ""), request.headers)
    if event_id:
        background.add_task(scans.locate_event, event_id, ip)  # runs after the page is sent
    return templates.TemplateResponse(request, "public/card.html", {
        "emp": emp, "photo_url": f"/c/{emp.slug}/photo", "whatsapp": whatsapp_link(emp.whatsapp or emp.mobile),
        "preview": False,
    })


@router.get("/c/{slug}/photo")
def card_photo(slug: str, db: Session = Depends(get_db)):
    emp = _card(db, slug)
    if emp.status_enum != Status.APPROVED or not emp.photo:
        raise HTTPException(404)
    return Response(emp.photo, media_type=emp.photo_mime or "image/jpeg", headers={"Cache-Control": "public, max-age=3600"})


@router.get("/c/{slug}/contact.vcf")
def card_vcard(slug: str, db: Session = Depends(get_db)):
    emp = _card(db, slug)
    if emp.status_enum != Status.APPROVED:
        raise HTTPException(404)
    db.execute(update(Employee).where(Employee.id == emp.id).values(vcard_downloads=Employee.vcard_downloads + 1))
    db.commit()
    return Response(build_vcard(emp), media_type="text/vcard; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{vcard_filename(emp)}"'})


@router.get("/c/{slug}/qr.{fmt}")
def card_qr(slug: str, fmt: str, db: Session = Depends(get_db)):
    emp = _card(db, slug)
    if emp.status_enum != Status.APPROVED:
        raise HTTPException(404)
    if fmt == "svg":
        return Response(employee_qr_svg(emp), media_type="image/svg+xml")
    return Response(employee_qr_png(emp), media_type="image/png")


@router.get("/c/{slug}/wallet/apple.pkpass")
def card_apple_wallet(slug: str, db: Session = Depends(get_db)):
    emp = _card(db, slug)
    if emp.status_enum != Status.APPROVED or not settings.apple_wallet_enabled:
        raise HTTPException(404)
    try:
        data = wallet.build_pkpass(emp)
    except wallet.WalletError as exc:
        raise HTTPException(503, "Apple Wallet is temporarily unavailable.") from exc
    return Response(data, media_type="application/vnd.apple.pkpass",
                    headers={"Content-Disposition": 'attachment; filename="BusinessCard.pkpass"',
                             "Cache-Control": "no-store"})


@router.get("/c/{slug}/wallet/google")
def card_google_wallet(slug: str, db: Session = Depends(get_db)):
    emp = _card(db, slug)
    if emp.status_enum != Status.APPROVED or not settings.google_wallet_enabled:
        raise HTTPException(404)
    try:
        return RedirectResponse(wallet.google_save_url(emp), status_code=303)
    except wallet.WalletError as exc:
        raise HTTPException(503, "Google Wallet is temporarily unavailable.") from exc


@router.get("/", include_in_schema=False, response_class=HTMLResponse)
def root(request: Request):
    return templates.TemplateResponse(request, "public/landing.html")


@router.get("/health", include_in_schema=False)
def health(db: Session = Depends(get_db)):
    db.execute(select(1))
    return {"status": "ok"}
