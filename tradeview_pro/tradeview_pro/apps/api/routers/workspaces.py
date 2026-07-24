"""
Workspace router: chart layout CRUD with optimistic concurrency control.

Endpoints:
- POST /workspaces — Create workspace (plan-limited)
- GET /workspaces — List workspaces
- GET /workspaces/{id} — Get single workspace
- PUT /workspaces/{id} — Update workspace (version-checked)
- DELETE /workspaces/{id} — Delete workspace

Concurrency model:
- Updates require `expected_version` matching current version
- On mismatch: 409 Conflict with current version (client retries)
- Previous state saved as WorkspaceRevision before each update
- Row-level lock (with_for_update) prevents race conditions
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.api.dependencies import require_csrf, require_session
from tradeview_pro.core.security import normalize_symbol
from tradeview_pro.infrastructure.database.models import Workspace, WorkspaceRevision
from tradeview_pro.infrastructure.database.session import get_db
from tradeview_pro.services.auth import AuthenticatedSession
from tradeview_pro.services.entitlements import EntitlementService

router = APIRouter(prefix="/workspaces", tags=["workspaces"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    symbol: str = "AAPL"
    interval: str = Field(default="1d", max_length=12)


class WorkspaceUpdate(BaseModel):
    expected_version: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=120)
    symbol: str
    interval: str = Field(max_length=12)
    layout: dict[str, Any] = Field(default_factory=dict)
    drawings: list[dict[str, Any]] = Field(default_factory=list, max_length=2000)
    indicators: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    is_public: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _serialize(item: Workspace) -> dict[str, object]:
    return {
        "id": item.id,
        "name": item.name,
        "symbol": item.symbol,
        "interval": item.interval,
        "layout": item.layout_json,
        "drawings": item.drawings_json,
        "indicators": item.indicators_json,
        "version": item.version,
        "is_public": item.is_public,
        "updated_at": item.updated_at,
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.post("", status_code=201)
def create_workspace(
    payload: WorkspaceCreate,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Create a new chart workspace (plan-limited)."""
    plan = EntitlementService(db, session.organization_id, session.user.id).current()

    count = int(
        db.scalar(
            select(func.count(Workspace.id)).where(
                Workspace.organization_id == session.organization_id
            )
        )
        or 0
    )
    if count >= plan.workspaces:
        raise HTTPException(
            status_code=403,
            detail=f"Workspace limit reached ({plan.workspaces})",
            headers={"X-Upgrade-Hint": f"You have {count}/{plan.workspaces} workspaces. Pro gets 25."},
        )

    item = Workspace(
        organization_id=session.organization_id,
        owner_user_id=session.user.id,
        name=payload.name,
        symbol=normalize_symbol(payload.symbol),
        interval=payload.interval,
    )
    db.add(item)
    db.flush()
    return _serialize(item)


@router.get("")
def list_workspaces(
    session: AuthenticatedSession = Depends(require_session),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """List all workspaces for the organization (most recently updated first)."""
    items = db.scalars(
        select(Workspace)
        .where(Workspace.organization_id == session.organization_id)
        .order_by(Workspace.updated_at.desc())
    )
    return {"items": [_serialize(item) for item in items]}


@router.get("/{workspace_id}")
def get_workspace(
    workspace_id: str,
    session: AuthenticatedSession = Depends(require_session),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Get a single workspace by ID."""
    item = db.scalar(
        select(Workspace).where(
            Workspace.id == workspace_id,
            Workspace.organization_id == session.organization_id,
        )
    )
    if not item:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return _serialize(item)


@router.put("/{workspace_id}")
def update_workspace(
    workspace_id: str,
    payload: WorkspaceUpdate,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """
    Update a workspace with optimistic concurrency control.

    The client must send `expected_version` matching the current version.
    If another user updated the workspace since the client last read it,
    the version won't match and a 409 Conflict is returned.
    """
    item = db.scalar(
        select(Workspace)
        .where(
            Workspace.id == workspace_id,
            Workspace.organization_id == session.organization_id,
        )
        .with_for_update()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Workspace not found")

    if item.version != payload.expected_version:
        raise HTTPException(
            status_code=409,
            detail={"message": "Workspace changed", "current_version": item.version},
        )

    # Save previous state as revision (undo history)
    db.add(
        WorkspaceRevision(
            workspace_id=item.id,
            version=item.version,
            snapshot_json=_serialize(item),
            author_user_id=session.user.id,
        )
    )

    # Apply update
    item.name = payload.name
    item.symbol = normalize_symbol(payload.symbol)
    item.interval = payload.interval
    item.layout_json = payload.layout
    item.drawings_json = payload.drawings
    item.indicators_json = payload.indicators
    item.is_public = payload.is_public
    item.version += 1

    return _serialize(item)


@router.delete("/{workspace_id}", status_code=204)
def delete_workspace(
    workspace_id: str,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> None:
    """Delete a workspace (cascades to revisions)."""
    item = db.scalar(
        select(Workspace).where(
            Workspace.id == workspace_id,
            Workspace.organization_id == session.organization_id,
        )
    )
    if not item:
        raise HTTPException(status_code=404, detail="Workspace not found")
    db.delete(item)