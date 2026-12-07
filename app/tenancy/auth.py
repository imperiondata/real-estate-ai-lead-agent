"""V2 application RBAC.

This is not row-level security. Do not point ``SessionLocal`` at
``imperion_app``. Do not set ``app.current_tenant_id`` on this path.
``database.py`` never sets that GUC. Doing either here would hide rows under
the 0002 policies and fail the current suite. M-16 stays Target-only.

``users.role`` is not the allow decision. A revoked or invited membership is
denied even when that column still says ``agency_owner`` or ``client_admin``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import jwt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

import auth as v1_auth
from app.tenancy.models import (
    AGENCY_MEMBER_ROLES,
    TENANT_MEMBER_ROLES,
    AgencyMembership,
    TeamMemberTenantAssignment,
    Tenant,
    TenantMembership,
    User,
)
from database import apply_tenant_guc_to_session, get_db

CREDENTIALS_DETAIL = "Could not validate credentials"
LOGIN_FAILURE = "Incorrect email or password"
TENANT_REQUIRED = "tenant id is required"
TENANT_UUID = "tenant id must be a UUID"
TENANT_MISMATCH = "tenant target mismatch"
ACCESS_DENIED = "tenant access denied"
ACTIVE = "active"


@dataclass(frozen=True)
class AuthorizedTenant:
    """A tenant the caller may act on, plus the membership role that allowed it."""

    tenant: Tenant
    actor_role: str


def issue_v2_token(user: User) -> str:
    """Issue a v2 token. ``role`` is informational and is not a grant."""
    return v1_auth.create_access_token(
        {"sub": str(user.id), "v2": True, "role": user.role}
    )


def get_v2_user(request: Request, db: Session = Depends(get_db)) -> User:
    """Decode a v2 bearer token. A v1 token is 401, not a client lookup."""
    header = request.headers.get("authorization")
    if not header or not header.lower().startswith("bearer "):
        _unauthorized()
    token = header.split(" ", 1)[1].strip()
    if not token:
        _unauthorized()
    try:
        payload = jwt.decode(token, v1_auth.SECRET_KEY, algorithms=[v1_auth.ALGORITHM])
    except jwt.PyJWTError:
        _unauthorized()
    if payload.get("v2") is not True:
        _unauthorized()
    try:
        user_id = uuid.UUID(str(payload.get("sub")))
    except (TypeError, ValueError, AttributeError):
        _unauthorized()
    user = db.query(User).filter(User.id == user_id).one_or_none()
    if user is None or not user.is_active:
        _unauthorized()
    return user


def resolve_authorized_tenant(
    db: Session,
    user: User,
    *,
    scope: str,
    path_tenant_id: str | None = None,
    query_tenant_id: str | None = None,
    body_tenant_id: str | None = None,
    header_tenant_id: str | None = None,
) -> AuthorizedTenant:
    """Resolve the tenant target and load membership on this call.

    The target comes from the path, the query ``tenant_id``, or the JSON field
    ``tenant_id``. ``X-Active-Tenant`` is never the only source. A disagreement
    is 403. A non-UUID in any of the four places is 400.
    """
    explicit = [
        _parse_tenant_id(value)
        for value in (path_tenant_id, query_tenant_id, body_tenant_id)
        if value is not None
    ]
    header_id = _parse_tenant_id(header_tenant_id) if header_tenant_id is not None else None
    if not explicit:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=TENANT_REQUIRED)
    if len(set(explicit)) != 1 or (header_id is not None and header_id != explicit[0]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=TENANT_MISMATCH)

    if scope == "portal":
        apply_tenant_guc_to_session(db, str(explicit[0]))

    tenant = db.query(Tenant).filter(Tenant.id == explicit[0]).one_or_none()
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="tenant not found")
    if scope == "portal":
        actor_role = _portal_role(db, user, tenant)
    elif scope == "agency":
        actor_role = _agency_role(db, user, tenant)
    else:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=ACCESS_DENIED)
    return AuthorizedTenant(tenant=tenant, actor_role=actor_role)


def header_tenant_id(request: Request) -> str | None:
    return request.headers.get("X-Active-Tenant")


def _portal_role(db: Session, user: User, tenant: Tenant) -> str:
    row = (
        db.query(TenantMembership)
        .filter(
            TenantMembership.tenant_id == tenant.id,
            TenantMembership.user_id == user.id,
            TenantMembership.status == ACTIVE,
        )
        .one_or_none()
    )
    if row is None or row.role not in TENANT_MEMBER_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=ACCESS_DENIED)
    return row.role


def _agency_role(db: Session, user: User, tenant: Tenant) -> str:
    if tenant.agency_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=ACCESS_DENIED)
    row = (
        db.query(AgencyMembership)
        .filter(
            AgencyMembership.agency_id == tenant.agency_id,
            AgencyMembership.user_id == user.id,
            AgencyMembership.status == ACTIVE,
        )
        .one_or_none()
    )
    if row is None or row.role not in AGENCY_MEMBER_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=ACCESS_DENIED)
    if row.role == "agency_member":
        assigned = (
            db.query(TeamMemberTenantAssignment)
            .filter(
                TeamMemberTenantAssignment.agency_id == tenant.agency_id,
                TeamMemberTenantAssignment.user_id == user.id,
                TeamMemberTenantAssignment.tenant_id == tenant.id,
            )
            .one_or_none()
        )
        if assigned is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail=ACCESS_DENIED)
    return row.role


def _parse_tenant_id(value: str) -> uuid.UUID:
    text = value.strip()
    if not text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=TENANT_UUID)
    try:
        return uuid.UUID(text)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=TENANT_UUID) from None


def _unauthorized() -> None:
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=CREDENTIALS_DETAIL,
        headers={"WWW-Authenticate": "Bearer"},
    )
