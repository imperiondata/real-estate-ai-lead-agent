"""Agency / tenant schema (Track A revision 0001).

Creates the new tenant-owned tables only. It does not alter the V1 ``public``
tables the existing suite depends on, and it does not enable RLS. RLS roles,
policies, and ``get_agency_portfolio_metrics`` land in a later revision once
the staging database exists.

Revision ID: 0001_agency_tenant
Revises:
Create Date: 2026-12-03
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "0001_agency_tenant"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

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


def _in_values(column: str, values: Sequence[str]) -> str:
    rendered = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({rendered})"


def _uuid_pk() -> sa.Column:
    return sa.Column(
        "id",
        UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        "agencies",
        _uuid_pk(),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="active"),
        _created_at(),
        sa.CheckConstraint(
            _in_values("status", ("active", "suspended", "archived")),
            name="ck_agencies_status",
        ),
        sa.UniqueConstraint("slug", name="uq_agencies_slug"),
    )

    op.create_table(
        "tenants",
        _uuid_pk(),
        sa.Column(
            "agency_id",
            UUID(as_uuid=True),
            sa.ForeignKey("agencies.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "legacy_client_id",
            sa.Integer(),
            sa.ForeignKey("clients.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("industry_key", sa.String(), nullable=False),
        sa.Column(
            "industry_profile_version",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
        sa.Column("status", sa.String(), nullable=False, server_default="active"),
        _created_at(),
        sa.CheckConstraint(
            "industry_profile_version >= 1",
            name="ck_tenants_profile_version",
        ),
        sa.CheckConstraint(
            _in_values("status", ("active", "suspended", "archived")),
            name="ck_tenants_status",
        ),
        sa.UniqueConstraint("agency_id", "id", name="uq_tenants_agency_id_id"),
        sa.UniqueConstraint("legacy_client_id", name="uq_tenants_legacy_client_id"),
    )
    op.create_index("ix_tenants_agency_id", "tenants", ["agency_id"])

    op.create_table(
        "users",
        _uuid_pk(),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("hashed_password", sa.String(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        _created_at(),
        sa.CheckConstraint(_in_values("role", PLATFORM_ROLES), name="ck_users_role"),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )

    op.create_table(
        "agency_memberships",
        sa.Column(
            "agency_id",
            UUID(as_uuid=True),
            sa.ForeignKey("agencies.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="active"),
        _created_at(),
        sa.CheckConstraint(
            _in_values("role", ("agency_owner", "agency_member")),
            name="ck_agency_memberships_role",
        ),
        sa.CheckConstraint(
            _in_values("status", ("active", "invited", "revoked")),
            name="ck_agency_memberships_status",
        ),
    )
    op.create_index("ix_agency_memberships_user_id", "agency_memberships", ["user_id"])

    op.create_table(
        "tenant_memberships",
        sa.Column(
            "tenant_id",
            UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="active"),
        _created_at(),
        sa.CheckConstraint(
            _in_values("role", ("client_admin", "client_user")),
            name="ck_tenant_memberships_role",
        ),
        sa.CheckConstraint(
            _in_values("status", ("active", "invited", "revoked")),
            name="ck_tenant_memberships_status",
        ),
    )
    op.create_index("ix_tenant_memberships_user_id", "tenant_memberships", ["user_id"])

    op.create_table(
        "team_member_tenant_assignments",
        sa.Column("agency_id", UUID(as_uuid=True), nullable=False, primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False, primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False, primary_key=True),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["agency_id", "user_id"],
            ["agency_memberships.agency_id", "agency_memberships.user_id"],
            ondelete="CASCADE",
            name="fk_assignments_membership",
        ),
        sa.ForeignKeyConstraint(
            ["agency_id", "tenant_id"],
            ["tenants.agency_id", "tenants.id"],
            ondelete="CASCADE",
            name="fk_assignments_tenant_in_agency",
        ),
    )
    op.create_index(
        "ix_assignments_tenant_id",
        "team_member_tenant_assignments",
        ["tenant_id"],
    )

    op.create_table(
        "onboarding_workflows",
        _uuid_pk(),
        sa.Column(
            "tenant_id",
            UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("industry_key", sa.String(), nullable=False),
        sa.Column(
            "industry_profile_version",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
        sa.Column("state", sa.String(), nullable=False, server_default="agency_registration"),
        _created_at(),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            _in_values("state", ONBOARDING_STATES),
            name="ck_onboarding_workflows_state",
        ),
    )
    op.create_index(
        "ix_onboarding_workflows_tenant_state",
        "onboarding_workflows",
        ["tenant_id", "state"],
    )

    op.create_table(
        "onboarding_step_logs",
        _uuid_pk(),
        sa.Column(
            "workflow_id",
            UUID(as_uuid=True),
            sa.ForeignKey("onboarding_workflows.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("step", sa.String(), nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="completed"),
        sa.Column("result", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        _created_at(),
        sa.CheckConstraint(
            _in_values("step", ONBOARDING_STATES),
            name="ck_onboarding_step_logs_step",
        ),
        sa.CheckConstraint(
            _in_values("status", ("completed", "failed", "skipped")),
            name="ck_onboarding_step_logs_status",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_onboarding_step_logs_idempotency_key"),
    )
    op.create_index(
        "ix_onboarding_step_logs_workflow",
        "onboarding_step_logs",
        ["workflow_id"],
    )

    op.create_table(
        "tenant_secrets",
        _uuid_pk(),
        sa.Column(
            "tenant_id",
            UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column(
            "configured",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            _in_values("kind", ("whatsapp", "crm", "email")),
            name="ck_tenant_secrets_kind",
        ),
        sa.UniqueConstraint("tenant_id", "kind", name="uq_tenant_secrets_tenant_kind"),
    )

    op.create_table(
        "export_jobs",
        _uuid_pk(),
        sa.Column(
            "tenant_id",
            UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "actor_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("actor_role", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="queued"),
        sa.Column("object_key", sa.String(), nullable=True),
        _created_at(),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            _in_values("actor_role", PLATFORM_ROLES),
            name="ck_export_jobs_actor_role",
        ),
        sa.CheckConstraint(
            _in_values("status", ("queued", "running", "ready", "failed")),
            name="ck_export_jobs_status",
        ),
    )
    op.create_index(
        "ix_export_jobs_tenant_status",
        "export_jobs",
        ["tenant_id", "status"],
    )

    op.create_table(
        "webhook_destinations",
        sa.Column("phone_number_id", sa.String(), primary_key=True),
        sa.Column(
            "tenant_id",
            UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(), nullable=False, server_default="meta"),
        _created_at(),
    )
    op.create_index(
        "ix_webhook_destinations_tenant",
        "webhook_destinations",
        ["tenant_id"],
    )

    op.create_table(
        "tenant_webhook_events",
        _uuid_pk(),
        sa.Column(
            "tenant_id",
            UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("external_id", sa.String(), nullable=True),
        sa.Column("payload", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        _created_at(),
    )
    op.create_index(
        "ix_tenant_webhook_events_tenant",
        "tenant_webhook_events",
        ["tenant_id"],
    )

    # --- Immutable identity columns -------------------------------------
    op.execute(
        """
        CREATE OR REPLACE FUNCTION forbid_pk_update()
        RETURNS trigger AS $$
        BEGIN
            IF NEW.id IS DISTINCT FROM OLD.id THEN
                RAISE EXCEPTION 'immutable column % cannot change', TG_ARGV[0]
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_agencies_id_immutable
        BEFORE UPDATE ON agencies
        FOR EACH ROW EXECUTE FUNCTION forbid_pk_update('agencies.id');
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_tenants_id_immutable
        BEFORE UPDATE ON tenants
        FOR EACH ROW EXECUTE FUNCTION forbid_pk_update('tenants.id');
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION forbid_tenant_agency_change()
        RETURNS trigger AS $$
        BEGIN
            IF NEW.agency_id IS DISTINCT FROM OLD.agency_id THEN
                RAISE EXCEPTION 'immutable column tenants.agency_id cannot change'
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_tenants_agency_id_immutable
        BEFORE UPDATE ON tenants
        FOR EACH ROW EXECUTE FUNCTION forbid_tenant_agency_change();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_tenants_agency_id_immutable ON tenants;")
    op.execute("DROP TRIGGER IF EXISTS trg_tenants_id_immutable ON tenants;")
    op.execute("DROP TRIGGER IF EXISTS trg_agencies_id_immutable ON agencies;")
    op.execute("DROP FUNCTION IF EXISTS forbid_tenant_agency_change();")
    op.execute("DROP FUNCTION IF EXISTS forbid_pk_update();")

    op.drop_table("tenant_webhook_events")
    op.drop_table("webhook_destinations")
    op.drop_table("export_jobs")
    op.drop_table("tenant_secrets")
    op.drop_table("onboarding_step_logs")
    op.drop_table("onboarding_workflows")
    op.drop_table("team_member_tenant_assignments")
    op.drop_table("tenant_memberships")
    op.drop_table("agency_memberships")
    op.drop_table("users")
    op.drop_table("tenants")
    op.drop_table("agencies")
