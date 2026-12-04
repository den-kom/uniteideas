"""Feedback form for visitors and members, and the admin list to work through it."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app import audit, feedback as fb, mailer, ratelimit
from app.config import base_url_for, get_settings
from app.db import get_db
from app.models import Feedback, User
from app.permissions import require_permission
from app.security import current_user
from app.templating import render

router = APIRouter()


@router.get("/feedback")
def feedback_form(request: Request, kind: str = "", page: str = "", user: User | None = Depends(current_user)):
    return render(
        request,
        "feedback.html",
        {"kinds": fb.KINDS, "selected": kind if kind in fb.KINDS else "", "from_page": page[:300]},
        user=user,
    )


@router.post("/feedback")
def feedback_submit(
    request: Request,
    kind: str = Form(...),
    message: str = Form(...),
    reply_email: str = Form(default=""),
    from_page: str = Form(default=""),
    website: str = Form(default=""),  # hidden field for simple bots
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    if website.strip():
        return render(request, "feedback_done.html", {}, user=user)
    text = message.strip()
    if kind not in fb.KINDS:
        return RedirectResponse("/feedback?err=Choose+what+kind+of+feedback+this+is", status_code=303)
    if len(text) < 5:
        return RedirectResponse(f"/feedback?kind={kind}&err=Write+a+few+words+so+we+can+help", status_code=303)
    ip = ratelimit.client_ip(request)
    wait = ratelimit.retry_after(db, "feedback_ip", ip)
    if wait:
        return RedirectResponse(
            f"/feedback?kind={kind}&err=Too+much+feedback+too+quickly.+Try+again+in+{quote(ratelimit.human_wait(wait))}",
            status_code=303,
        )
    ratelimit.record(db, "feedback_ip", ip)
    reply = reply_email.strip().lower()[:320]
    if reply and "@" not in reply:
        reply = ""
    if not reply and user is not None:
        reply = user.email  # members are reachable through their account
    row = Feedback(
        kind=kind,
        message=text[:4000],
        reply_email=reply,
        user_id=user.id if user else None,
        page=from_page.strip()[:300],
    )
    db.add(row)
    db.flush()
    first_line = text.splitlines()[0][:70]
    mailer.send(
        get_settings().contact_email,
        f"[{fb.tag(kind)}] {first_line}",
        f"Category: {fb.KINDS[kind][0]}\n"
        f"From: {(user.display_name + ' <' + user.email + '>') if user else (reply or 'anonymous visitor')}\n"
        f"Reply to: {reply or 'not given'}\n"
        f"Page: {row.page or '-'}\n\n{text[:4000]}\n\n"
        f"Manage: {base_url_for(request)}/admin/feedback",
    )
    db.commit()
    return render(request, "feedback_done.html", {}, user=user)


@router.get("/admin/feedback")
def feedback_admin(
    request: Request,
    kind: str = "",
    status: str = "open",
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("users.manage")),
):
    stmt = select(Feedback)
    if kind in fb.KINDS:
        stmt = stmt.where(Feedback.kind == kind)
    if status == "open":
        stmt = stmt.where(Feedback.status.in_(("new", "seen", "planned")))
    elif status in fb.STATUSES:
        stmt = stmt.where(Feedback.status == status)
    rows = db.scalars(stmt.order_by(desc(Feedback.created_at)).limit(200)).all()
    counts = dict(db.execute(select(Feedback.kind, func.count(Feedback.id)).where(Feedback.status == "new").group_by(Feedback.kind)).all())
    return render(
        request,
        "admin_feedback.html",
        {"rows": rows, "kinds": fb.KINDS, "statuses": fb.STATUSES, "kind": kind, "status": status, "new_counts": counts},
        user=user,
    )


@router.post("/admin/feedback/{fid}")
def feedback_update(
    fid: int,
    status: str = Form(...),
    admin_note: str = Form(default=""),
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission("users.manage")),
):
    row = db.get(Feedback, fid)
    if row is None or status not in fb.STATUSES:
        return RedirectResponse("/admin/feedback?err=Could+not+update+that+item", status_code=303)
    row.status = status
    row.admin_note = admin_note.strip()[:1000]
    audit.record(db, admin, "feedback.update", "feedback", str(row.id), f"{status}")
    db.commit()
    return RedirectResponse("/admin/feedback?msg=Saved", status_code=303)
