"""Track A tenant / agency ORM models.

These tables are intentionally declared on a **separate** declarative base.
``scripts/ci_bootstrap_db.py`` calls ``models.Base.metadata.create_all`` for the
V1 CI schema. Attaching Track A tables to ``database.Base`` would silently
create them in the V1 database without RLS. Keep them isolated.

Table shape is owned by ``alembic/versions/0001_agency_tenant.py``. RLS roles,
policies, and ``get_agency_portfolio_metrics`` are owned by
``alembic/versions/0002_rls_portfolio.py``. The models here exist so tests,
routes, and migrations share one definition of the shape. RLS is not declared
on this base, and ``scripts/ci_bootstrap_db.py`` must not create these tables.
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import declarative_base

TenantBase = declarative_base()

ONBOARDING_STATES = (
    "agency_registration",
    "client_configuration_form",
    "tenant_provisioning",
    "industry_profile_assignment",
    "user_and_role_creation",
    "integrations",
    "knowledge_base_ingestion",
    "ai_configuration",
    "crm_configuration",
    "automated_testing",
    "technical_approval",
    "go_live",
    "handover",
)

PLATFORM_ROLES = (
    "platform_admin",
    "agency_owner",
    "agency_member",
    "client_admin",
    "client_user",
)

AGENCY_MEMBER_ROLES = ("agency_owner", "agency_member")
TENANT_MEMBER_ROLES = ("client_admin", "client_user")

SECRET_KINDS = ("whatsapp", "crm", "email")


def _uuid_pk() -> Column:
    return Column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )


def _created_at() -> Column:
    return Column(DateTime(timezone=True), server_default=text("now()"), nullable=False)


def _in_values(column: str, values: tuple[str, ...]) -> str:
    rendered = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({rendered})"


class Agency(TenantBase):
    __tablename__ = "agencies"

    id = _uuid_pk()
    name = Column(String, nullable=False)
    slug = Column(String, nullable=False, unique=True)
    status = Column(String, nullable=False, server_default="active")
    created_at = _created_at()

    __table_args__ = (
        CheckConstraint(_in_values("status", ("active", "suspended", "archived")), name="ck_agencies_status"),
    )


class Tenant(TenantBase):
    __tablename__ = "tenants"

    id = _uuid_pk()
    # NULL agency_id is a standalone business. Both shapes are supported.
    agency_id = Column(
        UUID(as_uuid=True),
        ForeignKey("agencies.id", ondelete="RESTRICT"),
        nullable=True,
    )
    # Bridge to the existing integer V1 clients table. Nullable so a tenant can
    # be provisioned before its legacy row exists. The DB-level FK is owned by
    # revision 0001. It is intentionally not declared here: ``clients`` lives on
    # the V1 metadata, and a cross-base FK breaks ORM mapper configuration.
    legacy_client_id = Column(Integer, nullable=True, unique=True)
    industry_key = Column(String, nullable=False)
    industry_profile_version = Column(Integer, nullable=False, server_default="1")
    status = Column(String, nullable=False, server_default="active")
    created_at = _created_at()

    __table_args__ = (
        UniqueConstraint("agency_id", "id", name="uq_tenants_agency_id_id"),
        CheckConstraint("industry_profile_version >= 1", name="ck_tenants_profile_version"),
        CheckConstraint(_in_values("status", ("active", "suspended", "archived")), name="ck_tenants_status"),
        Index("ix_tenants_agency_id", "agency_id"),
    )


class User(TenantBase):
    __tablename__ = "users"

    id = _uuid_pk()
    email = Column(String, nullable=False, unique=True)
    hashed_password = Column(String, nullable=False)
    role = Column(String, nullable=False)
    is_active = Column(Boolean, nullable=False, server_default=text("true"))
    created_at = _created_at()

    __table_args__ = (
        CheckConstraint(_in_values("role", PLATFORM_ROLES), name="ck_users_role"),
    )


class AgencyMembership(TenantBase):
    __tablename__ = "agency_memberships"

    agency_id = Column(UUID(as_uuid=True), ForeignKey("agencies.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    role = Column(String, nullable=False)
    status = Column(String, nullable=False, server_default="active")
    created_at = _created_at()

    __table_args__ = (
        CheckConstraint(_in_values("role", AGENCY_MEMBER_ROLES), name="ck_agency_memberships_role"),
        CheckConstraint(
            _in_values("status", ("active", "invited", "revoked")),
            name="ck_agency_memberships_status",
        ),
        Index("ix_agency_memberships_user_id", "user_id"),
    )


class TenantMembership(TenantBase):
    __tablename__ = "tenant_memberships"

    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    role = Column(String, nullable=False)
    status = Column(String, nullable=False, server_default="active")
    created_at = _created_at()

    __table_args__ = (
        CheckConstraint(_in_values("role", TENANT_MEMBER_ROLES), name="ck_tenant_memberships_role"),
        CheckConstraint(
            _in_values("status", ("active", "invited", "revoked")),
            name="ck_tenant_memberships_status",
        ),
        Index("ix_tenant_memberships_user_id", "user_id"),
    )


class TeamMemberTenantAssignment(TenantBase):
    __tablename__ = "team_member_tenant_assignments"

    agency_id = Column(UUID(as_uuid=True), nullable=False, primary_key=True)
    user_id = Column(UUID(as_uuid=True), nullable=False, primary_key=True)
    tenant_id = Column(UUID(as_uuid=True), nullable=False, primary_key=True)
    created_at = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["agency_id", "user_id"],
            ["agency_memberships.agency_id", "agency_memberships.user_id"],
            ondelete="CASCADE",
            name="fk_assignments_membership",
        ),
        # Composite FK: the tenant must belong to this agency.
        ForeignKeyConstraint(
            ["agency_id", "tenant_id"],
            ["tenants.agency_id", "tenants.id"],
            ondelete="CASCADE",
            name="fk_assignments_tenant_in_agency",
        ),
        Index("ix_assignments_tenant_id", "tenant_id"),
    )


class OnboardingWorkflow(TenantBase):
    __tablename__ = "onboarding_workflows"

    id = _uuid_pk()
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    industry_key = Column(String, nullable=False)
    industry_profile_version = Column(Integer, nullable=False, server_default="1")
    state = Column(String, nullable=False, server_default="agency_registration")
    created_at = _created_at()
    updated_at = Column(DateTime(timezone=True), server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint(_in_values("state", ONBOARDING_STATES), name="ck_onboarding_workflows_state"),
        Index("ix_onboarding_workflows_tenant_state", "tenant_id", "state"),
    )


class OnboardingStepLog(TenantBase):
    __tablename__ = "onboarding_step_logs"

    id = _uuid_pk()
    workflow_id = Column(
        UUID(as_uuid=True),
        ForeignKey("onboarding_workflows.id", ondelete="CASCADE"),
        nullable=False,
    )
    step = Column(String, nullable=False)
    idempotency_key = Column(String, nullable=False, unique=True)
    status = Column(String, nullable=False, server_default="completed")
    result = Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at = _created_at()

    __table_args__ = (
        CheckConstraint(_in_values("step", ONBOARDING_STATES), name="ck_onboarding_step_logs_step"),
        CheckConstraint(
            _in_values("status", ("completed", "failed", "skipped")),
            name="ck_onboarding_step_logs_status",
        ),
        Index("ix_onboarding_step_logs_workflow", "workflow_id"),
    )


class TenantSecret(TenantBase):
    __tablename__ = "tenant_secrets"

    id = _uuid_pk()
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    kind = Column(String, nullable=False)
    ciphertext = Column(Text, nullable=False)
    configured = Column(Boolean, nullable=False, server_default=text("true"))
    updated_at = Column(DateTime(timezone=True), server_default=text("now()"), nullable=False)

    __table_args__ = (
        UniqueConstraint("tenant_id", "kind", name="uq_tenant_secrets_tenant_kind"),
        CheckConstraint(_in_values("kind", SECRET_KINDS), name="ck_tenant_secrets_kind"),
    )


class ExportJob(TenantBase):
    __tablename__ = "export_jobs"

    id = _uuid_pk()
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    actor_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    actor_role = Column(String, nullable=False)
    status = Column(String, nullable=False, server_default="queued")
    object_key = Column(String, nullable=True)
    created_at = _created_at()
    completed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(_in_values("actor_role", PLATFORM_ROLES), name="ck_export_jobs_actor_role"),
        CheckConstraint(
            _in_values("status", ("queued", "running", "ready", "failed")),
            name="ck_export_jobs_status",
        ),
        Index("ix_export_jobs_tenant_status", "tenant_id", "status"),
    )


class WebhookDestination(TenantBase):
    __tablename__ = "webhook_destinations"

    phone_number_id = Column(String, primary_key=True)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    provider = Column(String, nullable=False, server_default="meta")
    created_at = _created_at()

    __table_args__ = (Index("ix_webhook_destinations_tenant", "tenant_id"),)


class TenantWebhookEvent(TenantBase):
    __tablename__ = "tenant_webhook_events"

    id = _uuid_pk()
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    provider = Column(String, nullable=False)
    external_id = Column(String, nullable=True)
    payload = Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at = _created_at()

    __table_args__ = (Index("ix_tenant_webhook_events_tenant", "tenant_id"),)
