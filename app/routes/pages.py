"""Public pages: home, feed, one-pager, verification, profile, onboarding."""

from __future__ import annotations

import json

from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import (
    Idea,
    IdeaProof,
    JoinRequest,
    TeamMember,
    User,
    Vote,
)
from app.config import get_settings
from app.proof import check_receipt_signature, sha256_text
from app.sealing import unseal
from app.security import current_user, require_user
from app.seo import absolute, idea_schema
from app.verification import Check, Verification, find_proof, verify
from app.templating import render

router = APIRouter()


def _published(stmt):
    return stmt.where(Idea.status == "published")


def _my_votes(db: Session, user: User | None, ideas) -> dict[str, str]:
    """Idea id -> "up"/"down" for ideas this signed-in user has voted on."""
    if user is None or not ideas:
        return {}
    rows = db.execute(
        select(Vote.idea_id, Vote.value).where(
            Vote.user_id == user.id, Vote.idea_id.in_([i.id for i in ideas])
        )
    ).all()
    return {idea_id: ("up" if value > 0 else "down") for idea_id, value in rows}


@router.get("/")
def home(
    request: Request,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    top = db.scalars(
        _published(select(Idea)).order_by(desc(Idea.score), desc(Idea.created_at)).limit(4)
    ).all()
    recent = db.scalars(
        _published(select(Idea)).order_by(desc(Idea.created_at)).limit(4)
    ).all()
    my_votes = _my_votes(db, user, list(top) + list(recent))
    return render(
        request, "index.html", {"top": top, "recent": recent, "my_votes": my_votes}, user=user
    )


PAGE_SIZE = 20


@router.get("/ideas")
def feed(
    request: Request,
    type: str = "all",
    category: str = "",
    sort: str = "top",
    ai: str = "show",
    page: int = 1,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    stmt = _published(select(Idea))
    if type in {"digital", "physical"}:
        stmt = stmt.where(Idea.idea_type == type)
    if category.strip():
        stmt = stmt.where(Idea.category == category.strip().lower())
    if ai == "hide":
        stmt = stmt.where(Idea.ai_generated.is_(False))
    elif ai == "only":
        stmt = stmt.where(Idea.ai_generated.is_(True))
    stmt = (
        stmt.order_by(desc(Idea.created_at))
        if sort == "new"
        else stmt.order_by(desc(Idea.score), desc(Idea.created_at))
    )
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    pages = max(1, -(-total // PAGE_SIZE))
    page = max(1, min(page, pages))
    ideas = db.scalars(stmt.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)).all()
    categories = sorted(
        {c for c in db.scalars(_published(select(Idea.category))).all() if c}
    )

    # Search engines: list the plain feed and each category once; keep other views out of results.
    cat = category.strip().lower()
    base = "/ideas" + (f"?category={quote(cat)}" if cat else "")
    joiner = "&" if "?" in base else "?"
    canonical = absolute(base + (f"{joiner}page={page}" if page > 1 else ""))
    robots = "noindex,follow" if (type != "all" or sort != "top" or ai in {"hide", "only"}) else None
    title = f"{cat.title()} ideas - UniteIdeas" if cat else "Browse ideas - UniteIdeas"

    return render(
        request,
        "feed.html",
        {
            "ideas": ideas,
            "filter_type": type,
            "filter_category": category,
            "sort": sort,
            "filter_ai": ai,
            "categories": categories,
            "my_votes": _my_votes(db, user, ideas),
            "page": page,
            "pages": pages,
            "canonical_url": canonical,
            "robots": robots,
            "page_title": title,
            "page_base": base,
            "prev_url": absolute(base + (f"{joiner}page={page - 1}" if page > 2 else "")) if page > 1 else None,
            "next_url": absolute(base + f"{joiner}page={page + 1}") if page < pages else None,
        },
        user=user,
    )


@router.get("/ideas/{idea_id}")
def idea_detail(
    request: Request,
    idea_id: str,
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    idea = db.get(Idea, idea_id)
    if idea is None:
        return render(request, "not_found.html", {}, user=user, status_code=404)
    if idea.status != "published" and not (
        user and (user.is_staff or user.id == idea.owner_id)
    ):
        return render(request, "not_found.html", {}, user=user, status_code=404)

    is_owner = bool(user and user.id == idea.owner_id)
    member = None
    join_request = None
    if user:
        member = db.scalar(
            select(TeamMember).where(
                TeamMember.idea_id == idea.id, TeamMember.user_id == user.id
            )
        )
        join_request = db.scalar(
            select(JoinRequest).where(
                JoinRequest.idea_id == idea.id, JoinRequest.user_id == user.id
            )
        )

    # Staff do not get sealed text just by browsing. They use the logged review page.
    can_see_sealed = idea.sealed_is_public or is_owner or bool(member)
    sealed_text = unseal(idea.sealed_blob) if (can_see_sealed and idea.sealed_blob) else ""

    pending_joins = []
    if is_owner:
        pending_joins = db.scalars(
            select(JoinRequest).where(
                JoinRequest.idea_id == idea.id, JoinRequest.status == "pending"
            )
        ).all()

    my_vote = None
    if user:
        own_vote = db.scalar(
            select(Vote).where(Vote.idea_id == idea.id, Vote.user_id == user.id)
        )
        if own_vote is not None:
            my_vote = "up" if own_vote.value > 0 else "down"

    members = db.scalars(select(TeamMember).where(TeamMember.idea_id == idea.id)).all()
    member_users = {
        m.user_id: db.get(User, m.user_id) for m in members
    }
    join_users = {j.user_id: db.get(User, j.user_id) for j in pending_joins}

    return render(
        request,
        "idea.html",
        {
            "idea": idea,
            "proof": idea.proof,
            "is_owner": is_owner,
            "is_member": bool(member),
            "sealed_text": sealed_text,
            "can_see_sealed": can_see_sealed,
            "join_request": join_request,
            "pending_joins": pending_joins,
            "join_users": join_users,
            "members": members,
            "member_users": member_users,
            "my_vote": my_vote,
            "idea_jsonld": idea_schema(idea, idea.owner.display_name),
        },
        user=user,
    )


@router.get("/verify")
def verify_form(
    request: Request,
    q: str = "",
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Look up an idea's proof by its link, id or fingerprint."""
    if not q.strip():
        return render(request, "verify.html", {"q": "", "verification": None}, user=user)
    proof = find_proof(db, q)
    if proof is None:
        return render(
            request,
            "verify.html",
            {"q": q, "verification": None, "not_found": True},
            user=user,
        )
    return render(
        request, "verify.html", {"q": q, "verification": verify(db, proof)}, user=user
    )


@router.post("/verify")
async def verify_bundle(
    request: Request,
    bundle: UploadFile | None = File(default=None),
    db: Session = Depends(get_db),
    user: User | None = Depends(current_user),
):
    """Advanced: check a proof bundle that someone downloaded earlier."""
    if bundle is None or not bundle.filename:
        return RedirectResponse("/verify?err=Choose+a+proof+bundle+to+check", status_code=303)
    raw = await bundle.read()
    try:
        parsed = json.loads(raw.decode("utf-8"))
        receipt = parsed["receipt"]
        canonical = parsed["canonical_payload"]
        claimed = receipt["content_hash"]
        idea_id = receipt.get("idea_id", "")
    except (json.JSONDecodeError, KeyError, UnicodeDecodeError, TypeError):
        return render(
            request,
            "verify.html",
            {
                "q": "",
                "verification": Verification(
                    ok=False,
                    checks=[Check("Bundle is readable", "fail", "This is not a valid proof bundle.")],
                ),
            },
            user=user,
        )

    recomputed = sha256_text(canonical)
    checks = [
        Check(
            "Content matches its fingerprint",
            "pass" if recomputed == claimed else "fail",
            f"recomputed {recomputed[:16]}… and the bundle claims {claimed[:16]}…",
        )
    ]
    if "receipt_signature" in parsed:
        sig_ok = check_receipt_signature(receipt, parsed["receipt_signature"], get_settings().secret_key)
        checks.append(
            Check(
                "UniteIdeas signature on the receipt",
                "pass" if sig_ok else "fail",
                "Issued by this site at submission and not altered."
                if sig_ok
                else "The receipt was changed or was not issued by this site.",
            )
        )
    stored = db.scalar(select(IdeaProof).where(IdeaProof.idea_id == idea_id))
    if stored is not None and stored.content_hash == claimed:
        result = verify(db, stored)
        result.checks = checks + result.checks
        result.ok = result.ok and all(c.state == "pass" for c in checks)
        return render(request, "verify.html", {"q": "", "verification": result}, user=user)
    checks.append(Check("Registered on UniteIdeas", "fail", "No matching record on this site."))
    return render(
        request,
        "verify.html",
        {"q": "", "verification": Verification(ok=False, checks=checks)},
        user=user,
    )


@router.get("/profile")
def profile(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    my_ideas = db.scalars(
        select(Idea).where(Idea.owner_id == user.id).order_by(desc(Idea.created_at))
    ).all()
    my_joins = db.scalars(
        select(JoinRequest).where(JoinRequest.user_id == user.id)
    ).all()
    my_memberships = db.scalars(
        select(TeamMember).where(TeamMember.user_id == user.id)
    ).all()
    join_ideas = {j.idea_id: db.get(Idea, j.idea_id) for j in my_joins}
    member_ideas = {m.idea_id: db.get(Idea, m.idea_id) for m in my_memberships}
    pledged = sum(m.pledged_hours_per_week for m in my_memberships)
    return render(
        request,
        "profile.html",
        {
            "my_ideas": my_ideas,
            "my_joins": my_joins,
            "my_memberships": my_memberships,
            "join_ideas": join_ideas,
            "member_ideas": member_ideas,
            "pledged_total": pledged,
        },
        user=user,
    )


@router.get("/onboarding")
def onboarding(request: Request, user: User = Depends(require_user)):
    return render(request, "onboarding.html", {}, user=user)


@router.post("/onboarding/complete")
def onboarding_complete(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    user.onboarding_done = True
    db.add(user)
    db.commit()
    return RedirectResponse("/?msg=Welcome+aboard", status_code=303)
