import csv
import io

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import REJECTION_REASONS, AuditLog, CardRequest, Employee, Status
from ..security import ROLE_ADMIN, csrf_token, require_admin, require_user, verify_csrf
from ..services import notify, workflow
from ..services.cards import (QR_COLORS, PhotoError, design_of, employee_qr_card_png, frame_options,
                              employee_qr_svg, process_photo)
from ..templating import templates

router = APIRouter(prefix="/hr", dependencies=[Depends(verify_csrf)])


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session.setdefault("flash", []).append({"kind": kind, "message": message})


def _badges(user: dict) -> dict:
    from ..db import SessionLocal
    from ..models import CardRequest
    with SessionLocal() as db:
        return {
            "unread": notify.unread_count(db, notify.HR, user["email"]),
            "pending_requests": db.scalar(select(func.count()).select_from(CardRequest)
                                          .where(CardRequest.status == "pending")) or 0,
        }


def _ctx(request: Request, user: dict, **extra) -> dict:
    return {"user": user, "csrf": csrf_token(request), "flashes": request.session.pop("flash", []),
            "is_admin": user["role"] == ROLE_ADMIN, **_badges(user), **extra}


def _get(db: Session, emp_id: int) -> Employee:
    emp = db.get(Employee, emp_id)
    if not emp:
        from fastapi import HTTPException
        raise HTTPException(404, "Employee not found")
    return emp


def _back(emp_id: int) -> RedirectResponse:
    return RedirectResponse(f"/hr/employees/{emp_id}", status_code=303)


def _run(request: Request, fn, ok_message: str, *args, **kwargs) -> bool:
    try:
        fn(*args, **kwargs)
        flash(request, ok_message)
        return True
    except (workflow.WorkflowError, PhotoError) as exc:
        flash(request, str(exc), "error")
        return False


def _reactivate(request: Request, db: Session, emp: Employee, actor: str) -> bool:
    try:
        flash(request, workflow.reactivate(db, emp, actor))
        return True
    except workflow.WorkflowError as exc:
        flash(request, str(exc), "error")
        return False


# ---------------------------------------------------------------- dashboard

@router.get("", response_class=HTMLResponse)
def dashboard(request: Request, status: str | None = None, q: str | None = None,
              user: dict = Depends(require_user), db: Session = Depends(get_db)):
    counts = dict(db.execute(select(Employee.status, func.count()).group_by(Employee.status)).all())
    stmt = select(Employee).order_by(Employee.updated_at.desc())
    if status in {s.value for s in Status}:
        stmt = stmt.where(Employee.status == status)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Employee.full_name.ilike(like), Employee.email.ilike(like),
                              Employee.department.ilike(like), Employee.job_title.ilike(like)))
    employees = db.scalars(stmt.limit(500)).all()
    total_scans = db.scalar(select(func.coalesce(func.sum(Employee.scan_count), 0)))
    return templates.TemplateResponse(request, "hr/dashboard.html", _ctx(
        request, user, employees=employees, counts=counts, status=status, q=q or "", total_scans=total_scans))


# ---------------------------------------------------------------- invites

@router.get("/invite", response_class=HTMLResponse)
def invite_page(request: Request, user: dict = Depends(require_user)):
    return templates.TemplateResponse(request, "hr/invite.html", _ctx(request, user))


@router.post("/invite")
def invite_submit(request: Request, full_name: str = Form(...), email: str = Form(...),
                  department: str = Form(""), employee_code: str = Form(""), brand: str = Form(""),
                  user: dict = Depends(require_user), db: Session = Depends(get_db)):
    try:
        emp = workflow.invite_employee(db, user["email"], email=email, full_name=full_name,
                                       department=department, employee_code=employee_code, brand=brand)
    except workflow.WorkflowError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/hr/invite", status_code=303)
    flash(request, f"Invite sent to {emp.email}.")
    return _back(emp.id)


@router.post("/invite/bulk")
async def invite_bulk(request: Request, file: UploadFile = File(...),
                      user: dict = Depends(require_user), db: Session = Depends(get_db)):
    raw = (await file.read()).decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(raw))
    sent, errors = 0, []
    for i, row in enumerate(reader, start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        try:
            workflow.invite_employee(db, user["email"], email=row.get("email", ""),
                                     full_name=row.get("full_name") or row.get("name", ""),
                                     department=row.get("department"), employee_code=row.get("employee_code"),
                                     brand=row.get("brand"))
            sent += 1
        except workflow.WorkflowError as exc:
            db.rollback()
            errors.append(f"Row {i}: {exc}")
    flash(request, f"{sent} invite(s) sent.")
    for e in errors[:20]:
        flash(request, e, "error")
    return RedirectResponse("/hr", status_code=303)


@router.get("/invite/template.csv")
def invite_template(user: dict = Depends(require_user)):
    body = ("full_name,email,department,employee_code,brand\n"
            "Monique Oliveira,monique.oliveira@example.com,Marketing,EMP001,seara\n"
            "Blair Campbell,blair.campbell@example.com,Sales,EMP002,jbs\n")
    return Response(body, media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=invite_template.csv"})


# ---------------------------------------------------------------- employee detail

@router.get("/employees/{emp_id}", response_class=HTMLResponse)
def employee_detail(request: Request, emp_id: int, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    active_invite = next((i for i in sorted(emp.invites, key=lambda i: i.created_at, reverse=True)
                          if i.is_valid()), None)
    return templates.TemplateResponse(request, "hr/employee.html", _ctx(
        request, user, emp=emp, reasons=REJECTION_REASONS, active_invite=active_invite,
        invite_link=workflow.form_link(active_invite) if active_invite else None))


@router.get("/employees/{emp_id}/photo")
def employee_photo(emp_id: int, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    if not emp.photo:
        return Response(status_code=404)
    return Response(emp.photo, media_type=emp.photo_mime or "image/jpeg", headers={"Cache-Control": "private, no-store"})


@router.get("/employees/{emp_id}/qr.{fmt}")
def employee_qr(emp_id: int, fmt: str, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    name = emp.full_name.replace('"', "")
    if fmt == "svg":
        return Response(employee_qr_svg(emp), media_type="image/svg+xml",
                        headers={"Content-Disposition": f'attachment; filename="QR - {name}.svg"'})
    return Response(employee_qr_card_png(emp, scale=20), media_type="image/png",
                    headers={"Content-Disposition": f'attachment; filename="QR - {name}.png"'})


@router.post("/employees/{emp_id}/approve")
def approve(request: Request, emp_id: int, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    _run(request, workflow.approve, f"Approved. {emp.full_name} has been emailed their QR code.", db, emp, user["email"])
    return _back(emp_id)


@router.post("/employees/{emp_id}/reject")
async def reject(request: Request, emp_id: int, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    form = await request.form()
    _run(request, workflow.reject, "Rejected. The employee has been emailed the reason.", db, emp, user["email"],
         form.getlist("reasons"), str(form.get("comment", "")))
    return _back(emp_id)


@router.post("/employees/{emp_id}/resend-invite")
def resend_invite(request: Request, emp_id: int, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    _run(request, workflow.resend_invite, "A new link has been emailed.", db, emp, user["email"])
    return _back(emp_id)


@router.post("/employees/{emp_id}/resend-card")
def resend_card(request: Request, emp_id: int, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    if emp.status_enum != Status.APPROVED:
        flash(request, "Only active cards can be re-sent.", "error")
    else:
        workflow.send_card_email(emp)
        workflow.audit(db, emp, user["email"], "card_resent")
        db.commit()
        flash(request, "QR code email re-sent.")
    return _back(emp_id)


@router.post("/employees/{emp_id}/revoke")
def revoke(request: Request, emp_id: int, reason: str = Form(""),
           user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    _run(request, workflow.revoke, "Card revoked. The QR now shows a 'no longer with us' page.", db, emp,
         user["email"], reason)
    return _back(emp_id)


@router.post("/employees/{emp_id}/reactivate")
def reactivate(request: Request, emp_id: int, user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    _reactivate(request, db, emp, user["email"])
    return _back(emp_id)


@router.post("/employees/{emp_id}/reopen")
def reopen(request: Request, emp_id: int, user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    _run(request, workflow.reopen_escalated, "One more attempt granted and a new link emailed.", db, emp, user["email"])
    return _back(emp_id)


@router.get("/employees/{emp_id}/edit", response_class=HTMLResponse)
def edit_page(request: Request, emp_id: int, user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "hr/edit.html", _ctx(request, user, emp=_get(db, emp_id)))


@router.post("/employees/{emp_id}/edit")
async def edit_submit(request: Request, emp_id: int, photo: UploadFile | None = File(None),
                      user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    form = await request.form()
    data = {k: str(v) for k, v in form.items() if k in workflow.HR_EDITABLE or k in ("email", "brand")}
    try:
        processed = process_photo(await photo.read()) if photo and photo.filename else None
        workflow.hr_edit(db, emp, user["email"], data, processed)
        flash(request, "Card updated. The same QR code shows the new details.")
        return _back(emp_id)
    except (workflow.WorkflowError, PhotoError) as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return RedirectResponse(f"/hr/employees/{emp_id}/edit", status_code=303)


# ---------------------------------------------------------------- QR code library (Active / Archived)

QR_SORTS = {
    "first": ("First created", Employee.created_at.asc()),
    "created": ("Last created", Employee.created_at.desc()),
    "scans": ("Most scanned", Employee.scan_count.desc()),
}


def _qr_list(request: Request, user: dict, db: Session, archived: bool, q: str | None, sort: str | None,
             brand: str | None = None):
    from ..brands import BRANDS, DEFAULT_BRAND
    status = Status.REVOKED if archived else Status.APPROVED
    sort = sort if sort in QR_SORTS else "created"
    stmt = select(Employee).where(Employee.status == status.value)
    brand = brand if brand in BRANDS else ""
    if brand == DEFAULT_BRAND:
        stmt = stmt.where(or_(Employee.brand.is_(None), Employee.brand == DEFAULT_BRAND))
    elif brand:
        stmt = stmt.where(Employee.brand == brand)
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Employee.full_name.ilike(like), Employee.email.ilike(like),
                              Employee.department.ilike(like), Employee.job_title.ilike(like),
                              Employee.slug.ilike(like)))
    cards = db.scalars(stmt.order_by(QR_SORTS[sort][1]).limit(500)).all()
    counts = dict(db.execute(select(Employee.status, func.count())
                             .where(Employee.status.in_([Status.APPROVED.value, Status.REVOKED.value]))
                             .group_by(Employee.status)).all())
    return templates.TemplateResponse(request, "hr/qr_codes.html", _ctx(
        request, user, cards=cards, archived=archived, q=q or "", sort=sort, sorts=QR_SORTS, brand=brand,
        active_count=counts.get(Status.APPROVED.value, 0), archived_count=counts.get(Status.REVOKED.value, 0),
        total=len(cards)))


@router.get("/qr", response_class=HTMLResponse)
def qr_active(request: Request, q: str | None = None, sort: str | None = None, brand: str | None = None,
              user: dict = Depends(require_user), db: Session = Depends(get_db)):
    return _qr_list(request, user, db, archived=False, q=q, sort=sort, brand=brand)


@router.get("/qr/archived", response_class=HTMLResponse)
def qr_archived(request: Request, q: str | None = None, sort: str | None = None, brand: str | None = None,
                user: dict = Depends(require_user), db: Session = Depends(get_db)):
    return _qr_list(request, user, db, archived=True, q=q, sort=sort, brand=brand)


@router.get("/employees/{emp_id}/qr-preview.png")
def qr_preview(emp_id: int, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    """Small framed QR for the QR code library (shown inline, not downloaded)."""
    return Response(employee_qr_card_png(_get(db, emp_id), scale=5), media_type="image/png",
                    headers={"Cache-Control": "private, max-age=300"})


@router.post("/employees/{emp_id}/archive")
def archive(request: Request, emp_id: int, user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    _run(request, workflow.revoke, f"{emp.full_name}'s QR code was archived. Scanning it now shows a "
         "'no longer active' page.", db, emp, user["email"], "Archived from QR codes")
    return RedirectResponse("/hr/qr", status_code=303)


@router.post("/employees/{emp_id}/restore")
def restore(request: Request, emp_id: int, user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    if _reactivate(request, db, emp, user["email"]) and emp.status != Status.APPROVED.value:
        return _back(emp_id)  # restored to review / re-invited: HR's next step is on the employee page
    return RedirectResponse("/hr/qr/archived", status_code=303)


@router.get("/employees/{emp_id}/design", response_class=HTMLResponse)
def design_page(request: Request, emp_id: int, user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    dark, frame = design_of(emp)
    return templates.TemplateResponse(request, "hr/design.html", _ctx(
        request, user, emp=emp, dark=dark, frame=frame, qr_colors=QR_COLORS, frame_colors=frame_options(emp)))


@router.post("/employees/{emp_id}/design")
def design_submit(request: Request, emp_id: int, qr_color: str = Form(""), frame_color: str = Form(""),
                  user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    emp = _get(db, emp_id)
    qr_color, frame_color = qr_color.upper(), frame_color.upper()
    frames = frame_options(emp)
    if qr_color not in QR_COLORS or frame_color not in frames:
        flash(request, "Pick one of the colours shown.", "error")
        return RedirectResponse(f"/hr/employees/{emp_id}/design", status_code=303)
    emp.qr_color = None if qr_color == "#000000" else qr_color
    emp.frame_color = None if frame_color == emp.brand_info.color.upper() else frame_color
    workflow.audit(db, emp, user["email"], "design_changed", f"code {QR_COLORS[qr_color]}, frame {frames[frame_color]}")
    db.commit()
    flash(request, "Design saved. Downloads and emails use the new colours; the QR content is unchanged.")
    return RedirectResponse(f"/hr/employees/{emp_id}/design", status_code=303)


# ---------------------------------------------------------------- stats

@router.get("/stats", response_class=HTMLResponse)
def stats_page(request: Request, range_key: str = Query("30", alias="range"), user: dict = Depends(require_user), db: Session = Depends(get_db)):
    from ..services import scans
    from ..templating import _DUBAI
    data = scans.build(db, range_key, _DUBAI)
    peak = max([d["total"] for d in data["series"]] + [1])
    step = next(m * 10 ** e for e in range(0, 7) for m in (1, 2, 5) if m * 10 ** e * 4 >= peak)
    n = len(data["series"])
    label_every = max(1, -(-n // 6))
    return templates.TemplateResponse(request, "hr/stats.html", _ctx(
        request, user, s=data, y_max=step * 4, y_ticks=[step * i for i in range(5)], label_every=label_every))


@router.get("/stats/{kind}.csv")
def stats_csv(kind: str, range_key: str = Query("30", alias="range"), user: dict = Depends(require_user), db: Session = Depends(get_db)):
    from ..services import scans
    from ..templating import _DUBAI
    data = scans.build(db, range_key, _DUBAI)
    buf = io.StringIO()
    w = csv.writer(buf)
    if kind == "os":
        w.writerow(["#", "operating_system", "scans", "percent"])
        rows = [[r["rank"], r["key"], r["scans"], r["pct"]] for r in data["os"]]
    elif kind == "countries":
        w.writerow(["#", "country_code", "country", "scans", "percent"])
        rows = [[r["rank"], r["key"], r["name"], r["scans"], r["pct"]] for r in data["countries"]]
    elif kind == "cities":
        w.writerow(["#", "city", "scans", "percent"])
        rows = [[r["rank"], r["key"], r["scans"], r["pct"]] for r in data["cities"]]
    elif kind == "qr":
        w.writerow(["id", "name", "email", "card_url", "scans", "percent"])
        rows = [[r["emp"].slug, r["emp"].full_name, r["emp"].email, r["emp"].public_url, r["scans"], r["pct"]]
                for r in data["by_qr"]]
    elif kind == "daily":
        w.writerow(["date", "total_scans", "unique_scans"])
        rows = [[d["day"].isoformat(), d["total"], d["unique"]] for d in data["series"]]
    else:
        from fastapi import HTTPException
        raise HTTPException(404)
    w.writerows(rows)
    name = f"scans_{kind}_{data['range_key']}{'d' if data['range_key'] != 'all' else ''}.csv"
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename={name}"})


# ---------------------------------------------------------------- audit & export

@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    rows = db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(500)).all()
    return templates.TemplateResponse(request, "hr/audit.html", _ctx(request, user, rows=rows))


@router.post("/directory-sync")
def directory_sync_now(request: Request, mode: str = Form("report"),
                       user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    from ..services import directory_sync
    if not settings.azure_tenant_id or not settings.azure_client_id:
        flash(request, "Microsoft 365 isn't configured (AZURE_* variables), so the directory check can't run.", "error")
        return RedirectResponse("/hr/audit", status_code=303)
    result = directory_sync.run_sync(db, actor=user["email"], mode="revoke" if mode == "revoke" else "report")
    flash(request, result.summary() + ".", "ok" if not result.brake_applied else "error")
    for emp, state in result.leavers:
        if emp not in result.revoked:
            flash(request, f"Possible leaver: {emp.full_name} ({emp.email}) - Microsoft 365 account "
                           f"{'disabled' if state == 'disabled' else 'not found'}.", "warn")
    return RedirectResponse("/hr/audit", status_code=303)


@router.get("/export.csv")
def export_csv(user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["full_name", "email", "department", "job_title", "mobile", "status", "card_url",
                "rejections", "scans", "vcard_downloads", "approved_at"])
    for e in db.scalars(select(Employee).order_by(Employee.full_name)):
        w.writerow([e.full_name, e.email, e.department or "", e.job_title or "", e.mobile or "",
                    e.status_enum.label, e.public_url, e.rejection_count, e.scan_count, e.vcard_downloads,
                    e.approved_at.isoformat() if e.approved_at else ""])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=employee_cards.csv"})


# ---------------------------------------------------------------- employee requests

@router.get("/requests", response_class=HTMLResponse)
def requests_page(request: Request, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    pending = db.scalars(select(CardRequest).where(CardRequest.status == "pending")
                         .order_by(CardRequest.created_at)).all()
    recent = db.scalars(select(CardRequest).where(CardRequest.status != "pending")
                        .order_by(CardRequest.decided_at.desc()).limit(30)).all()
    # A "new card" request from someone whose card exists under another email (e.g. personal address):
    # show HR the likely match so they can move it instead of creating a duplicate.
    matches = {}
    for r in pending:
        if r.kind == "new" and r.full_name:
            matches[r.id] = db.scalars(select(Employee).where(
                func.lower(Employee.full_name) == r.full_name.strip().lower(),
                func.lower(Employee.email) != r.email.lower(),
                Employee.status != Status.REVOKED.value).limit(3)).all()
    return templates.TemplateResponse(request, "hr/requests.html", _ctx(request, user, pending=pending, recent=recent,
                                                                        matches=matches))


def _get_request(db: Session, req_id: int) -> CardRequest:
    req = db.get(CardRequest, req_id)
    if not req:
        from fastapi import HTTPException
        raise HTTPException(404, "Request not found")
    return req


@router.post("/requests/{req_id}/accept")
def accept_request(request: Request, req_id: int, note: str = Form(""),
                   user: dict = Depends(require_user), db: Session = Depends(get_db)):
    req = _get_request(db, req_id)
    try:
        emp = workflow.accept_request(db, req, user["email"], note)
        if emp:
            flash(request, f"Accepted. {req.full_name} has been sent the card form.")
            return _back(emp.id)
        flash(request, "Marked as done. The employee has been notified.")
    except workflow.WorkflowError as exc:
        db.rollback()
        flash(request, str(exc), "error")
    return RedirectResponse("/hr/requests", status_code=303)


@router.post("/requests/{req_id}/decline")
def decline_request(request: Request, req_id: int, note: str = Form(""),
                    user: dict = Depends(require_user), db: Session = Depends(get_db)):
    req = _get_request(db, req_id)
    try:
        workflow.decline_request(db, req, user["email"], note)
        flash(request, "Declined. The employee has been notified with your reason.")
    except workflow.WorkflowError as exc:
        db.rollback()
        flash(request, str(exc), "error")
    return RedirectResponse("/hr/requests", status_code=303)


# ---------------------------------------------------------------- notifications

@router.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request, user: dict = Depends(require_user), db: Session = Depends(get_db)):
    items, previous = notify.latest(db, notify.HR, user["email"])
    return templates.TemplateResponse(request, "hr/notifications.html", _ctx(
        request, user, items=items, previous=previous, is_unread=notify.is_unread))


@router.get("/notifications/count")
def notifications_count(request: Request, db: Session = Depends(get_db)):
    from ..security import current_user
    user = current_user(request)
    if not user:
        return JSONResponse({"unread": 0}, status_code=401)
    return {"unread": notify.unread_count(db, notify.HR, user["email"])}


# ---------------------------------------------------------------- email / mailbox connection

@router.get("/email", response_class=HTMLResponse)
def email_page(request: Request, user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    from ..services import mailbox
    return templates.TemplateResponse(request, "hr/email.html", _ctx(
        request, user, conn=mailbox.current(db), redirect_uri=mailbox.redirect_uri(),
        azure_ready=bool(settings.azure_tenant_id and settings.azure_client_id and settings.azure_client_secret)))


@router.post("/email/connect")
def email_connect(request: Request, login_hint: str = Form(""), user: dict = Depends(require_admin)):
    from ..services import mailbox
    try:
        flow = mailbox.start_connect(login_hint.strip() or settings.mail_sender)
    except mailbox.MailboxError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/hr/email", status_code=303)
    request.session["mailbox_flow"] = flow
    return RedirectResponse(flow["auth_uri"], status_code=303)


@router.post("/email/disconnect")
def email_disconnect(request: Request, user: dict = Depends(require_admin), db: Session = Depends(get_db)):
    from ..services import mailbox
    mailbox.disconnect(db)
    workflow.audit(db, None, user["email"], "mailbox_disconnected")
    db.commit()
    flash(request, "Mailbox disconnected. Emails won't be sent until a mailbox is connected again.")
    return RedirectResponse("/hr/email", status_code=303)


@router.post("/email/test")
def email_test(request: Request, to: str = Form(""), user: dict = Depends(require_admin)):
    from ..services import mailer
    from ..templating import render
    to = (to or user["email"]).strip()
    ok = mailer.send(mailer.Email(to=[to], subject=f"Test email from {settings.company_name} e-cards",
                                  html=render("emails/test.html", sender=settings.mail_sender,
                                              backend=settings.mail_backend)))
    if ok and settings.mail_backend == "console":
        flash(request, "Email is in test mode (MAIL_BACKEND=console): the email was only written to the logs.", "warn")
    elif ok:
        flash(request, f"Test email sent to {to}. Check the inbox (and Junk).")
    else:
        flash(request, "Sending failed. See the error below and the Deploy Logs.", "error")
    return RedirectResponse("/hr/email", status_code=303)
