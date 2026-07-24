"""
Team collaboration router: invites, member management, role enforcement.

Endpoints:
- GET /team/members — List organization members
- POST /team/invites — Send collaboration invite (owner/admin only)
- POST /team/invites/accept — Accept an invite (must match email + verified)
- DELETE /team/members/{user_id} — Remove member (owner/admin only, cannot remove owner)

Security:
- Role enforcement: only owner/admin can invite or remove members
- Invite acceptance requires matching verified email
- Owner cannot be removed (organization integrity)
- Collaborator limit enforced (current members + pending invites)
- Debug invite tokens gated behind settings.debug_tokens
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, EmailStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.api.dependencies import require_csrf, require_session
from tradeview_pro.core.config import get_settings
from tradeview_pro.core.security import new_token, token_digest
from tradeview_pro.infrastructure.database.models import CollaborationInvite, Membership, User
from tradeview_pro.infrastructure.database.session import get_db
from tradeview_pro.services.auth import AuthenticatedSession
from tradeview_pro.services.email import send_email
from tradeview_pro.services.entitlements import EntitlementService

router = APIRouter(prefix="/team", tags=["collaboration"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class InviteRequest(BaseModel):
    email: EmailStr
    role: str = "member"


class AcceptRequest(BaseModel):
    token: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _role(db: Session, session: AuthenticatedSession) -> str:
    """Get the current user's role in the organization."""
    role = db.scalar(
        select(Membership.role).where(
            Membership.organization_id == session.organization_id,
            Membership.user_id == session.user.id,
        )
    )
    return role or ""


def _send_invite(recipient: str, token: str) -> None:
    """Send collaboration invite email."""
    settings = get_settings()
    smtp = settings.smtp_url.get_secret_value()
    if smtp:
        send_email(
            smtp,
            recipient,
            f"Join a {settings.app_name} workspace",
            f"{settings.web_origin}/team/accept?token={token}",
        )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("/members")
def members(
    session: AuthenticatedSession = Depends(require_session),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """List all members of the organization."""
    rows = db.execute(
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.organization_id == session.organization_id)
        .order_by(Membership.created_at)
    )
    return {
        "items": [
            {
                "user_id": user.id,
                "username": user.username,
                "email": user.email,
                "role": membership.role,
            }
            for membership, user in rows
        ]
    }


@router.post("/invites", status_code=201)
def invite(
    payload: InviteRequest,
    background: BackgroundTasks,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """
    Send a collaboration invite. Owner or admin only.

    Enforces collaborator limit: current members + pending invites <= plan limit.
    """
    # FIXED: was `role(db, session)` — missing underscore prefix
    if _role(db, session) not in {"owner", "admin"}:
        raise HTTPException(status_code=403, detail="Owner or admin role required")

    if payload.role not in {"member", "editor", "admin"}:
        raise HTTPException(status_code=422, detail="Unsupported collaboration role")

    plan = EntitlementService(db, session.organization_id, session.user.id).current()

    # Count current collaborators (excluding owner)
    current = int(
        db.scalar(
            select(func.count(Membership.id)).where(
                # FIXED: was `= =` (assignment + space) instead of `==`
                Membership.organization_id == session.organization_id,
                Membership.role != "owner",
            )
        )
        or 0
    )

    # Count pending invites (not yet accepted, not expired)
    pending = int(
        db.scalar(
            select(func.count(CollaborationInvite.id)).where(
                CollaborationInvite.organization_id == session.organization_id,
                # FIXED: was `accept ed_at` (space in attribute name)
                CollaborationInvite.accepted_at.is_(None),
                CollaborationInvite.expires_at > datetime.now(UTC),
            )
        )
        or 0
    )

    if current + pending >= plan.collaborators:
        raise HTTPException(
            status_code=403,
            detail=f"Collaborator limit reached ({plan.collaborators})",
            headers={"X-Upgrade-Hint": f"Collaborator limit reached. Pro gets {plan.collaborators}."},
        )

    email = str(payload.email).lower()
    raw = new_token()

    item = CollaborationInvite(
        organization_id=session.organization_id,
        invited_by_user_id=session.user.id,
        email=email,
        role=payload.role,
        token_hash=token_digest(raw, get_settings().app_secret.get_secret_value()),
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )
    db.add(item)
    db.flush()

    # FIXED: was `background.add _task` (space in method name)
    background.add_task(_send_invite, email, raw)

    response: dict[str, object] = {"id": item.id, "expires_at": item.expires_at}

    # Gate debug token behind explicit flag (not just app_env)
    settings = get_settings()
    if settings.app_env in {"development", "test"} and settings.debug_tokens:
        response["development_invite_token"] = raw

    return response


@router.post("/invites/accept", status_code=204)
def accept_invite(
    payload: AcceptRequest,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> None:
    """
    Accept a collaboration invite.

    Requirements:
    - Token must be valid and not expired
    - User's email must match the invite's email
    - User's email must be verified
    - User must not already be a member
    """
    digest = token_digest(payload.token, get_settings().app_secret.get_secret_value())
    item = db.scalar(
        select(CollaborationInvite)
        .where(CollaborationInvite.token_hash == digest)
        .with_for_update()
    )
    now = datetime.now(UTC)

    if (
        not item
        or item.accepted_at
        or item.expires_at.replace(tzinfo=item.expires_at.tzinfo or UTC) <= now
    ):
        raise HTTPException(status_code=400, detail="Invite is invalid or expired")

    if session.user.email.lower() != item.email.lower() or not session.user.email_verified_at:
        raise HTTPException(status_code=403, detail="Invite requires the matching verified email")

    # Check if already a member
    exists = db.scalar(
        select(Membership.id).where(
            Membership.organization_id == item.organization_id,
            Membership.user_id == session.user.id,
        )
    )
    if not exists:
        db.add(
            Membership(
                organization_id=item.organization_id,
                user_id=session.user.id,
                role=item.role,
            )
        )

    item.accepted_at = now


@router.delete("/members/{user_id}", status_code=204)
def remove_member(
    user_id: str,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> None:
    """
    Remove a member from the organization. Owner or admin only.
    The organization owner cannot be removed.
    """
    if _role(db, session) not in {"owner", "admin"}:
        raise HTTPException(status_code=403, detail="Owner or admin role required")

    membership = db.scalar(
        select(Membership).where(
            Membership.organization_id == session.organization_id,
            Membership.user_id == user_id,
        )
    )
    if not membership:
        # FIXED: was `HTTPExceptio n` (space in class name)
        raise HTTPException(status_code=404, detail="Member not found")

    if membership.role == "owner":
        raise HTTPException(status_code=409, detail="Organization owner cannot be removed")

    db.delete(membership)