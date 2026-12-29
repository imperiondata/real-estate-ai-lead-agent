"""Portal v2 routes, including v2 login.

Login is JSON, not the v1 form. The v1 login route is unchanged.
"""

from __future__ import annotations

import csv
import io
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

import auth as v1_auth
import models
from app.tenancy.exports import export_object_key
from app.tenancy.auth import (
    ACCESS_DENIED,
    LOGIN_FAILURE,
    TENANT_MISMATCH,
    get_v2_user,
    header_tenant_id,
    issue_v2_token,
    resolve_authorized_tenant,
)
from app.tenancy.models import PLATFORM_ROLES, TENANT_MEMBER_ROLES, ExportJob, TenantMembership, User
from app.utils.redaction import sanitize_csv_cell
from database import get_db

router = APIRouter()

# Generated only after the download ownership check. A 403 must not contain it.
EXPORT_MARKER = "phase3-export-marker"


class LoginBody(BaseModel):
    email: str
    password: str


class ExportBody(BaseModel):
    tenant_id: str | None = None


@router.post("/api/v2/auth/login")
def login_v2(body: LoginBody, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == body.email).one_or_none()
    if user is None or not user.is_active or not _password_ok(body.password, user.hashed_password):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail=LOGIN_FAILURE)
    return {"access_token": issue_v2_token(user), "token_type": "bearer"}


@router.get("/api/v2/portal/leads/{lead_id}")
def get_portal_lead(
    lead_id: int,
    request: Request,
    tenant_id: str | None = None,
    user: User = Depends(get_v2_user),
    db: Session = Depends(get_db),
):
    authz = resolve_authorized_tenant(
        db,
        user,
        scope="portal",
        query_tenant_id=tenant_id,
        header_tenant_id=header_tenant_id(request),
    )
    lead = db.query(models.Lead).filter(models.Lead.id == lead_id).one_or_none()
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="lead not found")
    if authz.tenant.legacy_client_id is None or lead.client_id != authz.tenant.legacy_client_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=ACCESS_DENIED)
    return {"id": lead.id, "name": lead.name}


@router.post("/api/v2/portal/exports")
def create_portal_export(
    body: ExportBody,
    request: Request,
    user: User = Depends(get_v2_user),
    db: Session = Depends(get_db),
):
    authz = resolve_authorized_tenant(
        db,
        user,
        scope="portal",
        body_tenant_id=body.tenant_id,
        header_tenant_id=header_tenant_id(request),
    )
    job = ExportJob(
        tenant_id=authz.tenant.id,
        actor_user_id=user.id,
        actor_role=authz.actor_role,
        status="queued",
    )
    db.add(job)
    db.flush()
    job.object_key = export_object_key(job.tenant_id, job.id)
    db.commit()
    db.refresh(job)
    return {"job_id": str(job.id), "tenant_id": str(job.tenant_id), "status": job.status}


@router.get("/api/v2/portal/exports/{job_id}/download")
def download_portal_export(
    job_id: str,
    request: Request,
    tenant_id: str | None = None,
    user: User = Depends(get_v2_user),
    db: Session = Depends(get_db),
):
    """Re-read actor_user_id, actor_role, and tenant_id before returning bytes.

    ``actor_role`` is recorded at enqueue time. It is not a grant. The live
    membership is. CSV bytes are built only after that check, and nothing is
    written under the repo.
    """
    try:
        parsed_job_id = uuid.UUID(job_id)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="export job id must be a UUID") from None

    header_id = _optional_uuid(header_tenant_id(request))
    query_id = _optional_uuid(tenant_id) if tenant_id is not None else None
    job = db.query(ExportJob).filter(ExportJob.id == parsed_job_id).one_or_none()
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="export job not found")

    actor_user_id = job.actor_user_id
    actor_role = job.actor_role
    job_tenant_id = job.tenant_id
    if header_id is not None and header_id != job_tenant_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=TENANT_MISMATCH)
    if query_id is not None and query_id != job_tenant_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=TENANT_MISMATCH)
    if actor_user_id != user.id or actor_role not in PLATFORM_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=ACCESS_DENIED)

    membership = (
        db.query(TenantMembership)
        .filter(
            TenantMembership.tenant_id == job_tenant_id,
            TenantMembership.user_id == actor_user_id,
            TenantMembership.status == "active",
        )
        .one_or_none()
    )
    if (
        membership is None
        or membership.role not in TENANT_MEMBER_ROLES
        or membership.role != actor_role
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=ACCESS_DENIED)

    stream = io.StringIO()
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow([sanitize_csv_cell(EXPORT_MARKER), sanitize_csv_cell(job.id)])
    return Response(content=stream.getvalue(), media_type="text/csv")


def _optional_uuid(value: str | None) -> uuid.UUID | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="tenant id must be a UUID")
    try:
        return uuid.UUID(text)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="tenant id must be a UUID") from None


def _password_ok(password: str, hashed: str) -> bool:
    try:
        return v1_auth.verify_password(password, hashed)
    except ValueError:
        return False
