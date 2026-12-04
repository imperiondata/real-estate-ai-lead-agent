"""Phase 5 onboarding workflow.

``onboarding_workflows.tenant_id`` is NOT NULL. Revision ``0003`` is reserved
and not used; nothing here makes that column nullable and revision ``0001`` is
not edited. ``start_onboarding`` always creates the ``Tenant`` row first, in
the same transaction as the workflow, and the ``tenant_provisioning`` step
confirms that existing row; it never inserts another tenant. Do not "fix" this
with a migration.

The 13 states in ``ONBOARDING_STATES`` are used in that order, with no extras.
``start_onboarding`` creates the workflow in ``agency_registration`` and writes
the first step log under the caller's idempotency key. ``advance(...)`` is the
only mutator after start. No HTTP route is added here.
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Callable

from cryptography.fernet import Fernet
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session

from app.tenancy.models import (
    ONBOARDING_STATES,
    PLATFORM_ROLES,
    SECRET_KINDS,
    TENANT_MEMBER_ROLES,
    OnboardingStepLog,
    OnboardingWorkflow,
    Tenant,
    TenantMembership,
    TenantSecret,
    User,
)
from auth import get_password_hash

TENANT_SECRETS_KEY_ENV = "TENANT_SECRETS_KEY"

START_STATE = "agency_registration"
FIRST_STEP = "agency_registration"
TENANT_PROVISIONING = "tenant_provisioning"
USER_AND_ROLE_CREATION = "user_and_role_creation"
INTEGRATIONS = "integrations"
INDUSTRY_PROFILE_ASSIGNMENT = "industry_profile_assignment"
AUTOMATED_TESTING = "automated_testing"
GO_LIVE = "go_live"
HANDOVER = "handover"

TEST_RESULT_KEYS = ("tenant_isolation", "profile_load", "booking_gate")

Check = Callable[[], bool]


class OnboardingError(ValueError):
    """Domain error. Nothing is committed; state is unchanged."""


def start_onboarding(
    db: Session,
    *,
    idempotency_key: str,
    industry_key: str,
    industry_profile_version: int = 1,
    agency_id: uuid.UUID | None = None,
) -> OnboardingWorkflow:
    """Create one Tenant and one workflow in ``agency_registration``, atomically.

    Writes the first step log under ``idempotency_key``. A retry of that key
    returns the same workflow and inserts no second tenant. ``tenant_id`` is
    always set; there is no path that leaves it NULL.
    """
    if not idempotency_key or not str(idempotency_key).strip():
        raise OnboardingError("idempotency_key is required")
    if not industry_key or not str(industry_key).strip():
        raise OnboardingError("industry_key is required")

    existing = _log_by_key(db, idempotency_key)
    if existing is not None:
        workflow = db.query(OnboardingWorkflow).filter(OnboardingWorkflow.id == existing.workflow_id).one_or_none()
        if workflow is None:
            raise OnboardingError("stored first-step log references a missing workflow")
        return workflow

    try:
        tenant = Tenant(
            industry_key=industry_key,
            industry_profile_version=industry_profile_version,
            agency_id=agency_id,
        )
        db.add(tenant)
        db.flush()

        workflow = OnboardingWorkflow(
            tenant_id=tenant.id,
            industry_key=industry_key,
            industry_profile_version=industry_profile_version,
            state=START_STATE,
        )
        db.add(workflow)
        db.flush()

        log = OnboardingStepLog(
            workflow_id=workflow.id,
            step=FIRST_STEP,
            idempotency_key=idempotency_key,
            status="completed",
            result={
                "workflow_id": str(workflow.id),
                "tenant_id": str(tenant.id),
            },
        )
        db.add(log)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = _log_by_key(db, idempotency_key)
        if existing is not None:
            workflow = db.query(OnboardingWorkflow).filter(OnboardingWorkflow.id == existing.workflow_id).one_or_none()
            if workflow is not None:
                return workflow
        raise
    except Exception:
        db.rollback()
        raise

    db.refresh(workflow)
    return workflow


def advance(
    workflow: OnboardingWorkflow,
    step: str,
    idempotency_key: str,
    *,
    db: Session | None = None,
    email: str | None = None,
    password: str | None = None,
    role: str = "client_admin",
    kind: str | None = None,
    secret: str | None = None,
    industry_key: str | None = None,
    industry_profile_version: int | None = None,
    tenant_isolation_check: Check | None = None,
    profile_load_check: Check | None = None,
    booking_gate_check: Check | None = None,
) -> dict[str, Any]:
    """Advance ``workflow`` by one step. The only mutator after ``start_onboarding``.

    Look up ``idempotency_key`` first. If a log exists, return its stored
    result and insert nothing. Otherwise ``step`` must equal the current
    state. On success write one step log and set state to the next state;
    ``handover`` stays ``handover``.
    """
    if db is None:
        db = object_session(workflow)
    if db is None:
        raise OnboardingError("workflow is not attached to a session")
    if not idempotency_key or not str(idempotency_key).strip():
        raise OnboardingError("idempotency_key is required")

    existing = _log_by_key(db, idempotency_key)
    if existing is not None:
        return existing.result

    if step not in ONBOARDING_STATES:
        raise OnboardingError(f"unknown step {step!r}")
    if step != workflow.state:
        raise OnboardingError(f"requested step {step!r} is not the current state {workflow.state!r}")

    status = "completed"
    try:
        result, status = _apply_step(
            db,
            workflow,
            step,
            email=email,
            password=password,
            role=role,
            kind=kind,
            secret=secret,
            industry_key=industry_key,
            industry_profile_version=industry_profile_version,
            tenant_isolation_check=tenant_isolation_check,
            profile_load_check=profile_load_check,
            booking_gate_check=booking_gate_check,
        )

        log = OnboardingStepLog(
            workflow_id=workflow.id,
            step=step,
            idempotency_key=idempotency_key,
            status=status,
            result=result,
        )
        db.add(log)
        db.flush()

        if status == "completed":
            workflow.state = _next_state(step)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = _log_by_key(db, idempotency_key)
        if existing is not None:
            return existing.result
        raise
    except Exception:
        db.rollback()
        raise

    db.refresh(workflow)
    return result


def progress(workflow: OnboardingWorkflow, *, db: Session | None = None) -> dict[str, Any]:
    """Redacted progress. No ciphertext, plaintext, step blobs, or kind list."""
    if db is None:
        db = object_session(workflow)
    if db is None:
        raise OnboardingError("workflow is not attached to a session")
    rows = (
        db.query(TenantSecret.kind)
        .filter(TenantSecret.tenant_id == workflow.tenant_id, TenantSecret.configured.is_(True))
        .all()
    )
    configured_kinds = {row[0] for row in rows}
    return {
        "workflow_id": str(workflow.id),
        "tenant_id": str(workflow.tenant_id),
        "state": workflow.state,
        "credentials_configured": set(SECRET_KINDS) <= configured_kinds,
    }


def _apply_step(
    db: Session,
    workflow: OnboardingWorkflow,
    step: str,
    *,
    email: str | None,
    password: str | None,
    role: str,
    kind: str | None,
    secret: str | None,
    industry_key: str | None,
    industry_profile_version: int | None,
    tenant_isolation_check: Check | None,
    profile_load_check: Check | None,
    booking_gate_check: Check | None,
) -> tuple[dict[str, Any], str]:
    if step == TENANT_PROVISIONING:
        tenant = db.query(Tenant).filter(Tenant.id == workflow.tenant_id).one_or_none()
        if tenant is None:
            raise OnboardingError("tenant row to confirm does not exist; nothing is inserted")
        return {"tenant_id": str(tenant.id), "confirmed": True}, "completed"

    if step == USER_AND_ROLE_CREATION:
        return _user_and_role_creation(db, workflow, email=email, password=password, role=role), "completed"

    if step == INTEGRATIONS:
        return _integrations(db, workflow, kind=kind, secret=secret), "completed"

    if step == INDUSTRY_PROFILE_ASSIGNMENT:
        return _industry_profile_assignment(db, workflow, industry_key=industry_key, industry_profile_version=industry_profile_version), "completed"

    if step == AUTOMATED_TESTING:
        # tenant isolation: injected callable; missing -> fail closed.
        tenant_isolation = _run_check(tenant_isolation_check)
        # profile load: injected callable; when omitted, call his
        # app.industry.profile_store.DbProfileStore for healthcare v1.
        # A missing row is False. No FileProfileStore fallback. Not copied here.
        profile_ok, profile = _profile_load(db, profile_load_check)
        # booking gate: injected callable; when omitted, call his
        # app.industry.profile_guard.assert_booking_allowed. An exception is a
        # failure (_run_check-style). Not copied here.
        booking_gate = _booking_gate(booking_gate_check, profile, db)
        result = {
            "tenant_isolation": tenant_isolation,
            "profile_load": profile_ok,
            "booking_gate": booking_gate,
        }
        status = "completed" if all(result.values()) else "failed"
        return result, status

    if step == GO_LIVE:
        if not _automated_testing_passed(db, workflow):
            raise OnboardingError("go_live refused: automated_testing has no completed log with all three checks true")
        return {}, "completed"

    return {}, "completed"


def _user_and_role_creation(
    db: Session,
    workflow: OnboardingWorkflow,
    *,
    email: str | None,
    password: str | None,
    role: str,
) -> dict[str, Any]:
    if not email or not str(email).strip():
        raise OnboardingError("email is required")
    if password is None or password == "":
        raise OnboardingError("password is required")
    if role not in TENANT_MEMBER_ROLES:
        raise OnboardingError(f"role must be one of {TENANT_MEMBER_ROLES}; got {role!r}")
    if role not in PLATFORM_ROLES:  # pragma: no cover - TENANT_MEMBER_ROLES subset of PLATFORM_ROLES
        raise OnboardingError(f"role {role!r} is not a platform role")

    user = User(
        email=str(email).strip(),
        hashed_password=get_password_hash(password),
        role=role,
    )
    db.add(user)
    db.flush()
    db.add(TenantMembership(tenant_id=workflow.tenant_id, user_id=user.id, role=role))
    db.flush()
    # The password is hashed on the user row. It is not copied into result.
    return {"user_id": str(user.id)}


def _integrations(db: Session, workflow: OnboardingWorkflow, *, kind: str | None, secret: str | None) -> dict[str, Any]:
    if kind not in SECRET_KINDS:
        raise OnboardingError(f"kind must be one of {SECRET_KINDS}; got {kind!r}")
    if secret is None or secret == "":
        raise OnboardingError("secret is required")

    # Key comes from TENANT_SECRETS_KEY. Missing key: raise, insert nothing, do not advance.
    try:
        raw_key = os.environ[TENANT_SECRETS_KEY_ENV]
    except KeyError:
        raise OnboardingError(f"{TENANT_SECRETS_KEY_ENV} is not set; nothing is inserted") from None
    if not raw_key.strip():
        raise OnboardingError(f"{TENANT_SECRETS_KEY_ENV} is empty; nothing is inserted")
    try:
        fernet = Fernet(raw_key.strip().encode("utf-8"))
    except (ValueError, TypeError) as exc:
        raise OnboardingError(f"{TENANT_SECRETS_KEY_ENV} is not a valid Fernet key; nothing is inserted") from exc

    ciphertext = fernet.encrypt(secret.encode("utf-8")).decode("utf-8")

    row = (
        db.query(TenantSecret)
        .filter(TenantSecret.tenant_id == workflow.tenant_id, TenantSecret.kind == kind)
        .one_or_none()
    )
    if row is None:
        db.add(TenantSecret(tenant_id=workflow.tenant_id, kind=kind, ciphertext=ciphertext, configured=True))
    else:
        row.ciphertext = ciphertext
        row.configured = True
    db.flush()
    return {"kind": kind, "configured": True}


def _industry_profile_assignment(
    db: Session,
    workflow: OnboardingWorkflow,
    *,
    industry_key: str | None,
    industry_profile_version: int | None,
) -> dict[str, Any]:
    if not industry_key or not str(industry_key).strip():
        raise OnboardingError("industry_key is required")
    version = 1 if industry_profile_version is None else int(industry_profile_version)
    if version < 1:
        raise OnboardingError("industry_profile_version must be >= 1")

    workflow.industry_key = industry_key
    workflow.industry_profile_version = version
    tenant = db.query(Tenant).filter(Tenant.id == workflow.tenant_id).one_or_none()
    if tenant is None:
        raise OnboardingError("tenant row for industry assignment does not exist")
    tenant.industry_key = industry_key
    tenant.industry_profile_version = version
    db.flush()
    return {"industry_key": industry_key, "industry_profile_version": version}


def _automated_testing_passed(db: Session, workflow: OnboardingWorkflow) -> bool:
    log = (
        db.query(OnboardingStepLog)
        .filter(
            OnboardingStepLog.workflow_id == workflow.id,
            OnboardingStepLog.step == AUTOMATED_TESTING,
            OnboardingStepLog.status == "completed",
        )
        .order_by(OnboardingStepLog.created_at.desc())
        .first()
    )
    if log is None:
        return False
    result = log.result or {}
    return all(result.get(key) is True for key in TEST_RESULT_KEYS)


def _run_check(check: Check | None) -> bool:
    if not callable(check):
        return False  # missing callable: fail closed
    try:
        return bool(check())
    except Exception:
        return False  # a check that errors is not a pass


def _profile_load(db: Session, check: Check | None) -> tuple[bool, dict | None]:
    """profile_load check.

    Injected callable wins. When ``check`` is omitted, call his
    ``app.industry.profile_store.DbProfileStore`` for **healthcare version 1**;
    a missing/invalid row is ``False``. No ``FileProfileStore`` fallback.
    """
    if check is not None:
        return _run_check(check), None
    profile = _load_healthcare_profile(db)
    return profile is not None, profile


def _load_healthcare_profile(db: Session) -> dict | None:
    try:
        from sqlalchemy.orm import sessionmaker

        from app.industry.profile_store import DbProfileStore

        factory = sessionmaker(bind=db.get_bind())
        return DbProfileStore(factory).load("healthcare", 1)
    except Exception:
        return None


def _booking_gate(check: Check | None, profile: dict | None, db: Session) -> bool:
    """booking_gate check.

    Injected callable wins. When ``check`` is omitted, call his
    ``app.industry.profile_guard.assert_booking_allowed``. An exception stays
    a failure. Not copied into ``app.tenancy``.
    """
    if check is not None:
        return _run_check(check)
    try:
        from app.industry.profile_guard import assert_booking_allowed

        if profile is None:
            profile = _load_healthcare_profile(db)
        assert_booking_allowed(profile, {})  # no fields/score supplied -> not a pass
        return True
    except Exception:
        return False


def _next_state(step: str) -> str:
    index = ONBOARDING_STATES.index(step)
    if index + 1 >= len(ONBOARDING_STATES):
        return HANDOVER  # handover stays handover
    return ONBOARDING_STATES[index + 1]


def _log_by_key(db: Session, idempotency_key: str) -> OnboardingStepLog | None:
    return db.query(OnboardingStepLog).filter(OnboardingStepLog.idempotency_key == idempotency_key).one_or_none()
