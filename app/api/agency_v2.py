"""Agency v2 routes. Authorization is the dependency, not a hidden button."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.tenancy.auth import get_v2_user, header_tenant_id, resolve_authorized_tenant
from app.tenancy.models import User
from database import get_db

router = APIRouter()


@router.get("/api/v2/agency/tenants/{tenant_id}/campaign-report")
def campaign_report(
    tenant_id: str,
    request: Request,
    user: User = Depends(get_v2_user),
    db: Session = Depends(get_db),
):
    authz = resolve_authorized_tenant(
        db,
        user,
        scope="agency",
        path_tenant_id=tenant_id,
        query_tenant_id=request.query_params.get("tenant_id"),
        header_tenant_id=header_tenant_id(request),
    )
    return {"tenant_id": str(authz.tenant.id), "report": "ok"}


@router.get("/api/v2/agency/tenants/{tenant_id}/analytics")
def tenant_analytics(
    tenant_id: str,
    request: Request,
    user: User = Depends(get_v2_user),
    db: Session = Depends(get_db),
):
    authz = resolve_authorized_tenant(
        db,
        user,
        scope="agency",
        path_tenant_id=tenant_id,
        query_tenant_id=request.query_params.get("tenant_id"),
        header_tenant_id=header_tenant_id(request),
    )
    return {"tenant_id": str(authz.tenant.id), "analytics": "ok"}
