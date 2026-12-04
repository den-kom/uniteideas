"""Submitting ideas, proofs, voting, sealed reveal, and POC requests."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import ALLOWED_UPLOAD_TYPES, MAX_UPLOAD_BYTES, get_settings
from app.db import get_db
from app.models import (
    Attachment,
    Idea,
    IdeaProof,
    STATUS_PENDING,
    STATUS_PUBLISHED,
    TeamMember,
    User,
    Vote,
    short_id,
    utc_now,
)
from app.proof import build_receipt, sign_receipt, compute_content_hash, sha256_bytes, sha256_text
from app import audit, postlimit, screening, timestamping
from app.permissions import can
from app.sealing import seal, unseal
from app.verification import canonical_for
from app.security import current_user, require_user
from app.templating import render

router = APIRouter()

SUGGESTED_CATEGORIES = [
    "home",
    "health",
    "pets",
    "productivity",
    "developer tools",
    "education",
    "sustainability",
    "accessibility",
]


@router.get("/submit")
def submit_form(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    wait = postlimit.wait_seconds(db, user)
    return render(
        request,
        "submit.html",
        {
            "categories": SUGGESTED_CATEGORIES,
            "draft": {},
            "wait": wait,
            "wait_text": postlimit.describe(wait) if wait else "",
        },
        user=user,
    )


@router.post("/submit")
async def submit_idea(
    request: Request,
    title: str = Form(...),
    summary: str = Form(...),
    category: str = Form(default="general"),
    idea_type: str = Form(default="digital"),
    ai_generated: str = Form(default=""),
    public_body: str = Form(default=""),
    sealed_detail: str = Form(default=""),
    attachment: UploadFile | None = File(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    settings = get_settings()
    title = title.strip()
    summary = summary.strip()
    wait = postlimit.wait_seconds(db, user)
    if wait:
        # Keep what they typed so a long write-up is not lost. Attachments must be chosen again.
        return render(
            request,
            "submit.html",
            {
                "categories": SUGGESTED_CATEGORIES,
                "draft": {
                    "title": title,
                    "summary": summary,
                    "category": category,
                    "idea_type": idea_type,
                    "ai_generated": bool(ai_generated),
                    "public_body": public_body,
                    "sealed_detail": sealed_detail,
                },
                "wait": wait,
                "wait_text": postlimit.describe(wait),
            },
            user=user,
            status_code=429,
        )
    if len(title) < 3:
        return RedirectResponse("/submit?err=Title+is+too+short", status_code=303)
    if len(summary) < 10:
        return RedirectResponse(
            "/submit?err=Write+a+one-line+summary+of+at+least+10+characters",
            status_code=303,
        )
    if idea_type not in {"digital", "physical"}:
        idea_type = "digital"

    idea_id = short_id("idea")
    stored_files: list[tuple[str, str, str, int, str]] = []

    if attachment is not None and attachment.filename:
        raw = await attachment.read()
        if len(raw) > MAX_UPLOAD_BYTES:
            return RedirectResponse("/submit?err=Attachment+is+larger+than+10MB", status_code=303)
        suffix = ALLOWED_UPLOAD_TYPES.get(attachment.content_type or "")
        if suffix is None:
            return RedirectResponse(
                "/submit?err=Attachment+must+be+PDF,+PNG+or+JPEG", status_code=303
            )
        target_dir = settings.upload_dir / idea_id
        target_dir.mkdir(parents=True, exist_ok=True)
        safe_name = "".join(
            c for c in (attachment.filename or "upload") if c.isalnum() or c in "-_. "
        )[:120]
        path = target_dir / (safe_name or f"upload{suffix}")
        path.write_bytes(raw)
        stored_files.append(
            (
                safe_name or f"upload{suffix}",
                str(path),
                attachment.content_type or "application/octet-stream",
                len(raw),
                sha256_bytes(raw),
            )
        )

    content_hash, canonical = compute_content_hash(
        title=title,
        summary=summary,
        category=category,
        idea_type=idea_type,
        public_body=public_body,
        sealed_detail=sealed_detail,
        attachment_hashes=[f[4] for f in stored_files],
    )

    # Ideas go live straight away. The word check holds anything that touches a blocked topic
    # for a moderator, and AgentBob takes a second look afterwards.
    status = STATUS_PENDING

    idea = Idea(
        id=idea_id,
        owner_id=user.id,
        title=title,
        summary=summary,
        category=(category.strip().lower() or "general")[:80],
        idea_type=idea_type,
        ai_generated=bool(ai_generated),
        public_body=public_body.strip(),
        sealed_blob=seal(sealed_detail),
        status=status,
    )
    db.add(idea)
    screen = screening.queue_idea(db, idea, extra_text=sealed_detail)
    status = idea.status
    proof = IdeaProof(
        idea_id=idea_id,
        content_hash=content_hash,
        author_email_hash=sha256_text(user.email.lower()),
    )
    timestamping.queue_for_timestamp(proof)
    db.add(proof)
    for name, path_str, ctype, size, digest in stored_files:
        db.add(
            Attachment(
                idea_id=idea_id,
                filename=name,
                stored_path=path_str,
                content_type=ctype,
                size_bytes=size,
                sha256=digest,
            )
        )
    db.commit()
    if status == STATUS_PUBLISHED:
        note = "Idea+submitted+and+timestamped"
    elif screen.status == "escalated":
        note = "Idea+submitted+and+timestamped.+A+moderator+will+check+it+before+it+goes+live"
    else:
        note = "Idea+submitted+and+timestamped"
    return RedirectResponse(f"/ideas/{idea_id}?msg={note}", status_code=303)


def _safe_next(value: str, fallback: str) -> str:
    """Only allow redirects to a path on this site."""
    if value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return fallback


@router.post("/ideas/{idea_id}/vote")
def vote(
    request: Request,
    idea_id: str,
    direction: str = Form(default="up"),
    next: str = Form(default=""),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    """Up- or down-vote an idea. Voting the same way again takes the vote back."""
    wants_json = "application/json" in (request.headers.get("accept") or "")
    idea = db.get(Idea, idea_id)
    if idea is None or idea.status != "published":
        if wants_json:
            return JSONResponse({"error": "not found"}, status_code=404)
        return RedirectResponse("/ideas?err=Idea+not+found", status_code=303)

    wanted = 1 if direction != "down" else -1
    existing = db.scalar(
        select(Vote).where(Vote.idea_id == idea_id, Vote.user_id == user.id)
    )
    if existing is not None and existing.value == wanted:
        db.delete(existing)
        my_vote = None
        note = "Vote+removed"
    elif existing is not None:
        existing.value = wanted
        my_vote = direction
        note = "Vote+changed"
    else:
        db.add(Vote(idea_id=idea_id, user_id=user.id, value=wanted))
        my_vote = direction
        note = "Thanks+for+voting"
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        my_vote = direction
        note = "Vote+already+recorded"
    # The score is derived from the votes themselves, so it cannot drift.
    idea.score = db.scalar(select(func.coalesce(func.sum(Vote.value), 0)).where(Vote.idea_id == idea_id)) or 0
    idea.updated_at = utc_now()
    db.add(idea)
    db.commit()

    if wants_json:
        return JSONResponse({"score": idea.score, "my_vote": my_vote})
    target = _safe_next(next, f"/ideas/{idea_id}").split("#")[0]
    path, _, query = target.partition("?")
    kept = [
        pair for pair in query.split("&") if pair and pair.split("=")[0] not in {"msg", "err"}
    ]
    kept.append(f"msg={note}")
    return RedirectResponse(f"{path}?{'&'.join(kept)}#idea-{idea_id}", status_code=303)


@router.post("/ideas/{idea_id}/reveal")
def reveal_sealed(
    idea_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    idea = db.get(Idea, idea_id)
    if idea is None or idea.owner_id != user.id:
        return RedirectResponse("/profile?err=Not+your+idea", status_code=303)
    if not idea.sealed_blob:
        return RedirectResponse(f"/ideas/{idea_id}?err=Nothing+sealed+to+reveal", status_code=303)
    idea.sealed_revealed_at = utc_now()
    db.add(idea)
    db.commit()
    return RedirectResponse(
        f"/ideas/{idea_id}?msg=Sealed+detail+is+now+public", status_code=303
    )


@router.get("/ideas/{idea_id}/proof-bundle.json")
def proof_bundle(idea_id: str, db: Session = Depends(get_db)):
    idea = db.get(Idea, idea_id)
    if idea is None or idea.proof is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    settings = get_settings()
    owner = db.get(User, idea.owner_id)
    sealed_plain = unseal(idea.sealed_blob) if idea.sealed_blob else ""
    _, canonical = compute_content_hash(
        title=idea.title,
        summary=idea.summary,
        category=idea.category,
        idea_type=idea.idea_type,
        public_body=idea.public_body,
        sealed_detail=sealed_plain,
        attachment_hashes=[a.sha256 for a in idea.attachments],
    )
    receipt = build_receipt(
        idea_id=idea.id,
        content_hash=idea.proof.content_hash,
        author_display=owner.display_name if owner else "unknown",
        author_email_hash=idea.proof.author_email_hash,
        created_at=idea.proof.created_at,
        anchor_provider=idea.proof.anchor_provider,
        anchor_reference=idea.proof.anchor_reference,
        verify_url=f"{settings.public_base_url}/verify",
    )
    anchor = {
        "provider": idea.proof.anchor_provider,
        "status": idea.proof.anchor_status,
        "reference": idea.proof.anchor_reference,
        "confirmed_at_utc": idea.proof.anchored_at.replace(microsecond=0).isoformat()
        if idea.proof.anchored_at
        else None,
        "opentimestamps_file_base64": idea.proof.anchor_proof or None,
        "how_to_check": (
            "Save canonical_payload to a file exactly as written, then run "
            "`ots verify <file>.ots <file>` with the OpenTimestamps client."
        ),
    }
    return JSONResponse(
        {
            "receipt": receipt,
            "receipt_signature": sign_receipt(receipt, settings.secret_key),
            "canonical_payload": canonical,
            "public_timestamp": anchor,
        },
        headers={
            "Content-Disposition": f'attachment; filename="{idea.id}-proof-bundle.json"'
        },
    )


def _proof_visible(idea: Idea | None, user: User | None) -> bool:
    if idea is None or idea.proof is None:
        return False
    if idea.status == "published":
        return True
    return bool(user and (user.is_staff or user.id == idea.owner_id))


@router.get("/ideas/{idea_id}/proof.ots")
def proof_ots(
    idea_id: str,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """The OpenTimestamps file for this idea's fingerprint."""
    idea = db.get(Idea, idea_id)
    if not _proof_visible(idea, user) or not idea.proof.anchor_proof:
        return JSONResponse({"error": "not found"}, status_code=404)
    return Response(
        timestamping.decode(idea.proof.anchor_proof),
        media_type="application/vnd.opentimestamps.v1",
        headers={"Content-Disposition": f'attachment; filename="{idea.id}.json.ots"'},
    )


@router.get("/ideas/{idea_id}/canonical.json")
def canonical_json(
    idea_id: str,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """The exact bytes whose SHA-256 is the fingerprint, for checking the .ots file."""
    idea = db.get(Idea, idea_id)
    if not _proof_visible(idea, user):
        return JSONResponse({"error": "not found"}, status_code=404)
    _, canonical = canonical_for(idea)
    return Response(
        canonical.encode("utf-8"),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{idea.id}.json"'},
    )


@router.get("/files/{attachment_id}")
def download_attachment(
    attachment_id: str,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    att = db.get(Attachment, attachment_id)
    if att is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    idea = db.get(Idea, att.idea_id)
    if idea is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    allowed = att.is_public or idea.sealed_is_public
    if not allowed and user is not None:
        allowed = (
            user.id == idea.owner_id
            or db.scalar(
                select(TeamMember).where(
                    TeamMember.idea_id == idea.id, TeamMember.user_id == user.id
                )
            )
            is not None
        )
        if not allowed and can(user, "sealed.review"):
            # Staff may open a private attachment to judge it, and it is always recorded.
            audit.record(db, user, "attachment.viewed", "attachment", att.id, att.filename)
            db.commit()
            allowed = True
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return FileResponse(att.stored_path, media_type=att.content_type, filename=att.filename)
