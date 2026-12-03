"""RLS and agency portfolio function (Track A revision 0002).

``0001`` deferred RLS until a staging database existed. That deferral was
wrong. Roles, ``FORCE ROW LEVEL SECURITY``, and
``get_agency_portfolio_metrics`` do not need Render. Only a later staging
proof log does. This revision does not write ``evidence/staging``, does not
connect to Render, and does not close M-16.

V1 ``public`` tables are not altered. They do not get ``FORCE ROW LEVEL
SECURITY``. ``SessionLocal`` never sets ``app.current_tenant_id``, so forcing
RLS on those tables would fail the current app closed. Composite tenant
foreign keys on V1 ``leads``, ``messages``, and ``webhook_logs`` stay a
release blocker. They are not an M-16 closure.

The only GUC is ``app.current_tenant_id``. There is no ``app.current_agency_id``.

``onboarding_step_logs`` has ``workflow_id``, not ``tenant_id``. ``0001`` is
not rewritten to add a column. The policy resolves the tenant through
``onboarding_workflows``.

Revision ID: 0002_rls_portfolio
Revises: 0001_agency_tenant
Create Date: 2026-12-03
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_rls_portfolio"
down_revision: Union[str, None] = "0001_agency_tenant"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

APP_ROLE = "imperion_app"
METRICS_ROLE = "imperion_metrics_reader"
ROLES = (APP_ROLE, METRICS_ROLE)

# Tenant-owned tables from 0001. agencies, users, and agency_memberships are
# intentionally absent. V1 tables are absent.
TENANT_TABLES = (
    "tenants",
    "tenant_memberships",
    "team_member_tenant_assignments",
    "onboarding_workflows",
    "onboarding_step_logs",
    "tenant_secrets",
    "export_jobs",
    "webhook_destinations",
    "tenant_webhook_events",
)

# The metrics reader must see rows the caller's GUC would hide. The permissive
# policy is limited to these two tables, which the function actually reads.
METRICS_READ_TABLES = (
    "tenants",
    "team_member_tenant_assignments",
)

APP_POLICY = "p_imperion_app_isolation"
METRICS_POLICY = "p_metrics_reader_select"
FUNCTION_NAME = "get_agency_portfolio_metrics"
UNAUTHORIZED = "unauthorized agency portfolio access"


def _role_exists(name: str) -> bool:
    row = op.get_bind().execute(
        sa.text("SELECT 1 FROM pg_roles WHERE rolname = :name"),
        {"name": name},
    ).scalar()
    return row is not None


def _ensure_role(name: str) -> None:
    """Create a NOLOGIN role outside the migration transaction.

    Roles are cluster-wide and survive ``DROP DATABASE``. A second upgrade on
    a new throwaway database must not fail because the role already exists.
    No password is stored. A staging login password is not this revision's job.
    """
    if not _role_exists(name):
        with op.get_context().autocommit_block():
            op.execute(
                f"CREATE ROLE {name} "
                "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOLOGIN"
            )
    op.execute(
        f"ALTER ROLE {name} "
        "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOLOGIN"
    )


def _drop_role(name: str) -> None:
    if not _role_exists(name):
        return
    with op.get_context().autocommit_block():
        op.execute(f"DROP ROLE {name}")


def _guc_expr() -> str:
    return "nullif(current_setting('app.current_tenant_id', true), '')"


def _tenant_predicate(column_sql: str) -> str:
    setting = _guc_expr()
    return f"{setting} IS NOT NULL AND {column_sql} = {setting}::uuid"


def _step_log_predicate() -> str:
    """Isolate step logs by the parent workflow's tenant.

    ``onboarding_step_logs`` has no ``tenant_id``. Comparing a missing column
    would fail the migration. The subquery is not a second GUC.
    """
    setting = _guc_expr()
    return (
        f"{setting} IS NOT NULL AND workflow_id IN ("
        "SELECT w.id FROM onboarding_workflows w "
        f"WHERE w.tenant_id = {setting}::uuid)"
    )


def _predicate_for(table: str) -> str:
    if table == "tenants":
        return _tenant_predicate("id")
    if table == "onboarding_step_logs":
        return _step_log_predicate()
    return _tenant_predicate("tenant_id")


def _create_app_policy(table: str) -> None:
    predicate = _predicate_for(table)
    op.execute(
        f"""
        CREATE POLICY {APP_POLICY} ON {table}
        FOR ALL
        TO {APP_ROLE}
        USING ({predicate})
        WITH CHECK ({predicate})
        """
    )


def _create_metrics_policy(table: str) -> None:
    op.execute(
        f"""
        CREATE POLICY {METRICS_POLICY} ON {table}
        FOR SELECT
        TO {METRICS_ROLE}
        USING (true)
        """
    )


def upgrade() -> None:
    for name in ROLES:
        _ensure_role(name)

    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        _create_app_policy(table)

    for table in METRICS_READ_TABLES:
        _create_metrics_policy(table)

    op.execute(f"GRANT USAGE ON SCHEMA public TO {APP_ROLE}")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {METRICS_ROLE}")
    tables = ", ".join(TENANT_TABLES)
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON {tables} TO {APP_ROLE}"
    )
    # agency_memberships has no tenant_id. Do not put the tenant GUC policy on
    # it. The app role must not list every agency's members by querying it.
    op.execute(f"REVOKE ALL ON TABLE agency_memberships FROM {APP_ROLE}")
    op.execute(
        "GRANT SELECT ON agency_memberships, tenants, "
        f"team_member_tenant_assignments TO {METRICS_ROLE}"
    )

    op.execute(
        f"""
        CREATE FUNCTION {FUNCTION_NAME}(p_agency_id uuid, p_user_id uuid)
        RETURNS TABLE (
            tenant_id uuid,
            industry_key text,
            industry_profile_version integer
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public
        AS $$
        DECLARE
            v_role text;
        BEGIN
            SELECT m.role
              INTO v_role
              FROM agency_memberships m
             WHERE m.agency_id = p_agency_id
               AND m.user_id = p_user_id
               AND m.status = 'active';

            IF v_role IS DISTINCT FROM 'agency_owner'
               AND v_role IS DISTINCT FROM 'agency_member' THEN
                RAISE EXCEPTION '{UNAUTHORIZED}'
                    USING ERRCODE = '42501';
            END IF;

            IF v_role = 'agency_owner' THEN
                RETURN QUERY
                SELECT t.id, t.industry_key::text, t.industry_profile_version
                  FROM tenants t
                 WHERE t.agency_id = p_agency_id;
                RETURN;
            END IF;

            RETURN QUERY
            SELECT t.id, t.industry_key::text, t.industry_profile_version
              FROM team_member_tenant_assignments a
              JOIN tenants t
                ON t.id = a.tenant_id
               AND t.agency_id = a.agency_id
             WHERE a.agency_id = p_agency_id
               AND a.user_id = p_user_id;
        END;
        $$;
        """
    )
    op.execute(
        f"ALTER FUNCTION {FUNCTION_NAME}(uuid, uuid) OWNER TO {METRICS_ROLE}"
    )
    op.execute(
        f"REVOKE ALL ON FUNCTION {FUNCTION_NAME}(uuid, uuid) FROM PUBLIC"
    )
    op.execute(
        f"GRANT EXECUTE ON FUNCTION {FUNCTION_NAME}(uuid, uuid) TO {APP_ROLE}"
    )


def downgrade() -> None:
    op.execute(f"DROP FUNCTION IF EXISTS {FUNCTION_NAME}(uuid, uuid)")
    for table in METRICS_READ_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {METRICS_POLICY} ON {table}")
    for table in TENANT_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {APP_POLICY} ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")

    for name in ROLES:
        if _role_exists(name):
            op.execute(f"DROP OWNED BY {name}")
            op.execute(f"REVOKE ALL ON SCHEMA public FROM {name}")

    # DROP ROLE cannot run inside the migration transaction. It also fails if
    # another database on this cluster still references the role. That failure
    # is intentional: roles are cluster-wide, and this revision does not drop
    # objects in other databases.
    for name in ROLES:
        _drop_role(name)
