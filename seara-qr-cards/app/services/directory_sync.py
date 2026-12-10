"""Leaver detection: check every active card against Microsoft Entra ID.

A card's owner counts as a leaver when their Microsoft 365 account is disabled or no longer exists.
Depending on DIRECTORY_SYNC_MODE the card is revoked automatically ("revoke") or HR is only
emailed a list ("report"). Lookup errors never revoke anything.

Safety brake: if one run would revoke more than 20% of active cards (and more than 5 cards),
nothing is revoked and HR gets a report instead. This guards against misconfiguration,
such as pointing at the wrong tenant.

Graph permission needed: User.Read.All (application, admin consent).
"""
import asyncio
import logging
from dataclasses import dataclass, field
from typing import Callable

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import SessionLocal
from ..models import Employee, Status
from ..templating import render
from . import mailer, workflow

log = logging.getLogger("directory_sync")

ACTIVE, DISABLED, MISSING, ERROR = "active", "disabled", "missing", "error"
SYSTEM_ACTOR = "system:directory-sync"
BRAKE_RATIO, BRAKE_MIN = 0.20, 5


@dataclass
class SyncResult:
    checked: int = 0
    leavers: list[tuple[Employee, str]] = field(default_factory=list)  # (employee, disabled|missing)
    revoked: list[Employee] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    brake_applied: bool = False
    mode: str = "report"

    def summary(self) -> str:
        return (f"Checked {self.checked} active card(s): {len(self.leavers)} leaver(s), "
                f"{len(self.revoked)} revoked, {len(self.errors)} lookup error(s)"
                + (" - safety brake applied, nothing revoked" if self.brake_applied else ""))


def graph_lookup(email: str) -> str:
    """Return active / disabled / missing / error for a work email (matches mail or UPN)."""
    try:
        token = mailer._graph_token()
        safe = email.replace("'", "''")
        resp = httpx.get(
            "https://graph.microsoft.com/v1.0/users",
            params={"$filter": f"mail eq '{safe}' or userPrincipalName eq '{safe}'",
                    "$select": "id,accountEnabled,userPrincipalName,mail"},
            headers={"Authorization": f"Bearer {token}", "ConsistencyLevel": "eventual"},
            timeout=20,
        )
        if resp.status_code != 200:
            log.warning("Graph lookup for %s failed: %s %s", email, resp.status_code, resp.text[:200])
            return ERROR
        users = resp.json().get("value", [])
        if not users:
            return MISSING
        return ACTIVE if any(u.get("accountEnabled") for u in users) else DISABLED
    except Exception as exc:  # noqa: BLE001
        log.warning("Graph lookup for %s errored: %s", email, exc)
        return ERROR


def run_sync(db: Session, actor: str = SYSTEM_ACTOR, mode: str | None = None,
             lookup: Callable[[str], str] = graph_lookup) -> SyncResult:
    mode = mode or (settings.directory_sync_mode if settings.directory_sync_mode in {"report", "revoke"} else "report")
    result = SyncResult(mode=mode)
    active = db.scalars(select(Employee).where(Employee.status == Status.APPROVED.value)).all()
    result.checked = len(active)
    for emp in active:
        state = lookup(emp.email)
        if state in (DISABLED, MISSING):
            result.leavers.append((emp, state))
        elif state == ERROR:
            result.errors.append(emp.email)

    would_revoke = len(result.leavers)
    if mode == "revoke" and would_revoke > BRAKE_MIN and would_revoke > BRAKE_RATIO * max(result.checked, 1):
        result.brake_applied = True
    elif mode == "revoke":
        for emp, state in result.leavers:
            reason = ("Microsoft 365 account disabled" if state == DISABLED
                      else "Microsoft 365 account not found") + " (automatic)"
            workflow.revoke(db, emp, actor, reason)
            result.revoked.append(emp)

    workflow.audit(db, None, actor, "directory_sync", result.summary())
    if result.leavers:
        from . import notify
        notify.hr(db, f"Leaver check: {len(result.leavers)} possible leaver(s), {len(result.revoked)} revoked",
                  result.summary(), "/hr/audit", "warning")
    db.commit()

    if (result.leavers or result.errors) and settings.hr_notify_email:
        html = render("emails/hr_directory_sync.html", result=result)
        subject = (f"Digital cards: {len(result.revoked)} card(s) revoked for leavers" if result.revoked
                   else f"Digital cards: {len(result.leavers)} possible leaver(s) to review")
        mailer.send(mailer.Email(to=[settings.hr_notify_email], subject=subject, html=html))
    log.info(result.summary())
    return result


async def sync_loop() -> None:
    """Background loop started at app startup when DIRECTORY_SYNC_MODE is report or revoke."""
    interval = max(settings.directory_sync_interval_hours, 1) * 3600
    await asyncio.sleep(120)  # let the app finish starting
    while True:
        try:
            def _job():
                with SessionLocal() as db:
                    run_sync(db)
            await asyncio.to_thread(_job)
        except Exception:  # noqa: BLE001
            log.exception("Directory sync run failed")
        await asyncio.sleep(interval)
