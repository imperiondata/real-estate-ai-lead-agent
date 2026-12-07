"""Full operational RLS, tenant_id columns, and composite FKs (revision 0004).

Closes the M-16 schema/RLS gap across every operational tenant-owned table so
``ENABLE ROW LEVEL SECURITY``, ``FORCE ROW LEVEL SECURITY``, ``UNIQUE (tenant_id, id)``,
and composite parent-child foreign keys ``(tenant_id, session_id)`` /
``(tenant_id, lead_id)`` protect all operational V1+V2 tables under runtime role
``imperion_app`` (``NOSUPERUSER``, ``NOBYPASSRLS``).

Revision ID: 0004_full_operational_rls_and_composite_fks
Revises: 0003_industry_profiles
Create Date: 2026-12-07
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0004_full_operational_rls_and_composite_fks"
down_revision: Union[str, None] = "0003_industry_profiles"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

APP_ROLE = "imperion_app"
METRICS_ROLE = "imperion_metrics_reader"
APP_POLICY = "p_imperion_app_isolation"

# Operational tables that get a new UUID tenant_id column (webhook_logs has no client_id or id PK).
UUID_CLIENT_SCOPED_TABLES: tuple[str, ...] = (
    "sessions",
    "leads",
    "messages",
    "event_logs",
    "follow_up_states",
    "dlq_events",
    "agents",
    "approval_requests",
    "agent_learning",
    "notification_logs",
    "lead_memories",
    "agent_tasks",
)

# Tables that already carry tenant_id VARCHAR(36) from 0003_industry_profiles.
VARCHAR_CLIENT_SCOPED_TABLES: tuple[str, ...] = (
    "pricing_rules",
    "inventory_units",
)

ALL_OPERATIONAL_TABLES: tuple[str, ...] = (
    *UUID_CLIENT_SCOPED_TABLES,
    "webhook_logs",
    *VARCHAR_CLIENT_SCOPED_TABLES,
)


def _role_exists(name: str) -> bool:
    row = op.get_bind().execute(
        sa.text("SELECT 1 FROM pg_roles WHERE rolname = :name"),
        {"name": name},
    ).scalar()
    return row is not None


def _ensure_role(name: str) -> None:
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


def _tenant_rls_predicate() -> str:
    """Fail closed when GUC unset/empty; raise 22P02 when cast to uuid fails."""
    setting = "nullif(current_setting('app.current_tenant_id', true), '')"
    return (
        f"CASE WHEN {setting} IS NULL THEN false "
        f"ELSE tenant_id::text = ({setting}::uuid)::text END"
    )


def _add_constraint_if_missing(table: str, constraint_name: str, definition_sql: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM pg_constraint c
                JOIN pg_class t ON t.oid = c.conrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                WHERE n.nspname = 'public'
                  AND t.relname = '{table}'
                  AND c.conname = '{constraint_name}'
            ) THEN
                ALTER TABLE {table} ADD CONSTRAINT {constraint_name} {definition_sql};
            END IF;
        END
        $$;
        """
    )


def upgrade() -> None:
    # Alembic defaults alembic_version.version_num to VARCHAR(32); widen first so
    # the 42-char revision ID fits cleanly when Alembic stamps this head.
    op.execute("ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(64);")

    for role_name in (APP_ROLE, METRICS_ROLE):
        _ensure_role(role_name)

    # 1. Add tenant_id UUID + index to all operational V1 tables lacking it
    for table in (*UUID_CLIENT_SCOPED_TABLES, "webhook_logs"):
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id UUID;")
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_{table}_tenant_id ON {table} (tenant_id);")

    # 2. Clean backfill from client_id -> tenants.legacy_client_id where legacy rows exist
    for table in UUID_CLIENT_SCOPED_TABLES:
        op.execute(
            f"""
            UPDATE {table} tbl
               SET tenant_id = t.id
              FROM tenants t
             WHERE tbl.client_id = t.legacy_client_id
               AND tbl.tenant_id IS NULL;
            """
        )

    for table in VARCHAR_CLIENT_SCOPED_TABLES:
        op.execute(
            f"""
            UPDATE {table} tbl
               SET tenant_id = t.id::text
              FROM tenants t
             WHERE tbl.client_id = t.legacy_client_id
               AND (tbl.tenant_id IS NULL OR tbl.tenant_id = '');
            """
        )

    # Parent-child fallback backfill if parent row has tenant_id already populated
    for child in ("leads", "messages", "event_logs", "follow_up_states"):
        op.execute(
            f"""
            UPDATE {child} c
               SET tenant_id = s.tenant_id
              FROM sessions s
             WHERE c.session_id = s.id
               AND c.tenant_id IS NULL
               AND s.tenant_id IS NOT NULL;
            """
        )
    for child in ("notification_logs", "lead_memories", "agent_tasks"):
        op.execute(
            f"""
            UPDATE {child} c
               SET tenant_id = l.tenant_id
              FROM leads l
             WHERE c.lead_id = l.id
               AND c.tenant_id IS NULL
               AND l.tenant_id IS NOT NULL;
            """
        )

    # 3. Tenant FKs + UNIQUE (tenant_id, id) + Composite Parent-Child Tenant FKs
    for table in (*UUID_CLIENT_SCOPED_TABLES, "webhook_logs"):
        _add_constraint_if_missing(
            table,
            f"fk_{table}_tenant_id",
            "FOREIGN KEY (tenant_id) REFERENCES tenants (id) ON DELETE CASCADE",
        )

    for table in (*UUID_CLIENT_SCOPED_TABLES, *VARCHAR_CLIENT_SCOPED_TABLES):
        _add_constraint_if_missing(
            table,
            f"uq_{table}_tenant_id_id",
            "UNIQUE (tenant_id, id)",
        )

    _add_constraint_if_missing(
        "webhook_logs",
        "uq_webhook_logs_tenant_id_message_sid",
        "UNIQUE (tenant_id, message_sid)",
    )

    for child in ("leads", "messages", "event_logs", "follow_up_states"):
        _add_constraint_if_missing(
            child,
            f"fk_{child}_tenant_session",
            "FOREIGN KEY (tenant_id, session_id) REFERENCES sessions (tenant_id, id) ON DELETE CASCADE",
        )

    for child in ("notification_logs", "lead_memories"):
        _add_constraint_if_missing(
            child,
            f"fk_{child}_tenant_lead",
            "FOREIGN KEY (tenant_id, lead_id) REFERENCES leads (tenant_id, id) ON DELETE CASCADE",
        )

    _add_constraint_if_missing(
        "agent_tasks",
        "fk_agent_tasks_tenant_lead",
        "FOREIGN KEY (tenant_id, lead_id) REFERENCES leads (tenant_id, id) ON DELETE SET NULL (lead_id)",
    )

    # 4. Legacy V1 ORM insert bridge triggers (preserve explicit non-null values so
    #    cross-tenant FK/RLS violations fail loudly as designed)
    op.execute(
        """
        CREATE OR REPLACE FUNCTION sync_v1_row_tenant_id()
        RETURNS trigger AS $$
        DECLARE
            v_tenant uuid;
        BEGIN
            IF NEW.tenant_id IS NOT NULL THEN
                RETURN NEW;
            END IF;
            IF NEW.client_id IS NOT NULL THEN
                SELECT id INTO v_tenant
                  FROM tenants
                 WHERE legacy_client_id = NEW.client_id
                 LIMIT 1;
                IF v_tenant IS NOT NULL THEN
                    NEW.tenant_id := v_tenant;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION sync_v1_varchar_tenant_id()
        RETURNS trigger AS $$
        DECLARE
            v_tenant uuid;
        BEGIN
            IF NEW.tenant_id IS NOT NULL AND NEW.tenant_id <> '' THEN
                RETURN NEW;
            END IF;
            IF NEW.client_id IS NOT NULL THEN
                SELECT id INTO v_tenant
                  FROM tenants
                 WHERE legacy_client_id = NEW.client_id
                 LIMIT 1;
                IF v_tenant IS NOT NULL THEN
                    NEW.tenant_id := v_tenant::text;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION sync_webhook_log_tenant_id()
        RETURNS trigger AS $$
        DECLARE
            v_setting text;
        BEGIN
            IF NEW.tenant_id IS NOT NULL THEN
                RETURN NEW;
            END IF;
            v_setting := nullif(current_setting('app.current_tenant_id', true), '');
            IF v_setting IS NOT NULL THEN
                NEW.tenant_id := v_setting::uuid;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    for table in UUID_CLIENT_SCOPED_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_sync_tenant_id ON {table};")
        op.execute(
            f"""
            CREATE TRIGGER trg_{table}_sync_tenant_id
            BEFORE INSERT ON {table}
            FOR EACH ROW EXECUTE FUNCTION sync_v1_row_tenant_id();
            """
        )

    for table in VARCHAR_CLIENT_SCOPED_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_sync_tenant_id ON {table};")
        op.execute(
            f"""
            CREATE TRIGGER trg_{table}_sync_tenant_id
            BEFORE INSERT ON {table}
            FOR EACH ROW EXECUTE FUNCTION sync_v1_varchar_tenant_id();
            """
        )

    op.execute("DROP TRIGGER IF EXISTS trg_webhook_logs_sync_tenant_id ON webhook_logs;")
    op.execute(
        """
        CREATE TRIGGER trg_webhook_logs_sync_tenant_id
        BEFORE INSERT ON webhook_logs
        FOR EACH ROW EXECUTE FUNCTION sync_webhook_log_tenant_id();
        """
    )

    # 5. ENABLE + FORCE ROW LEVEL SECURITY + fail-closed imperion_app policy
    predicate = _tenant_rls_predicate()
    for table in ALL_OPERATIONAL_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;")
        op.execute(f"DROP POLICY IF EXISTS {APP_POLICY} ON {table};")
        op.execute(
            f"""
            CREATE POLICY {APP_POLICY} ON {table}
            FOR ALL
            TO {APP_ROLE}
            USING ({predicate})
            WITH CHECK ({predicate});
            """
        )

    tables_csv = ", ".join(ALL_OPERATIONAL_TABLES)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {tables_csv} TO {APP_ROLE};")
    op.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {APP_ROLE};")
    op.execute(f"GRANT SELECT ON users, clients, industry_profiles TO {APP_ROLE};")

    # V1-to-V2 compatibility resolver: lets SessionLocal map an authenticated
    # integer client_id to its tenants.id UUID before querying RLS-forced tables.
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION resolve_tenant_uuid_for_client(p_client_id integer)
        RETURNS uuid
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public
        AS $$
            SELECT id
              FROM tenants
             WHERE legacy_client_id = p_client_id
             LIMIT 1;
        $$;
        """
    )
    op.execute("REVOKE ALL ON FUNCTION resolve_tenant_uuid_for_client(integer) FROM PUBLIC;")
    op.execute(f"GRANT EXECUTE ON FUNCTION resolve_tenant_uuid_for_client(integer) TO {APP_ROLE};")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS resolve_tenant_uuid_for_client(integer);")
    tables_csv = ", ".join(ALL_OPERATIONAL_TABLES)
    op.execute(f"REVOKE ALL ON TABLE {tables_csv} FROM {APP_ROLE};")
    op.execute(f"REVOKE SELECT ON TABLE users, clients, industry_profiles FROM {APP_ROLE};")

    for table in ALL_OPERATIONAL_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {APP_POLICY} ON {table};")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY;")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_sync_tenant_id ON {table};")

    op.execute("DROP FUNCTION IF EXISTS sync_webhook_log_tenant_id();")
    op.execute("DROP FUNCTION IF EXISTS sync_v1_varchar_tenant_id();")
    op.execute("DROP FUNCTION IF EXISTS sync_v1_row_tenant_id();")

    op.execute("ALTER TABLE agent_tasks DROP CONSTRAINT IF EXISTS fk_agent_tasks_tenant_lead;")
    for child in ("notification_logs", "lead_memories"):
        op.execute(f"ALTER TABLE {child} DROP CONSTRAINT IF EXISTS fk_{child}_tenant_lead;")
    for child in ("leads", "messages", "event_logs", "follow_up_states"):
        op.execute(f"ALTER TABLE {child} DROP CONSTRAINT IF EXISTS fk_{child}_tenant_session;")

    op.execute("ALTER TABLE webhook_logs DROP CONSTRAINT IF EXISTS uq_webhook_logs_tenant_id_message_sid;")
    for table in (*UUID_CLIENT_SCOPED_TABLES, *VARCHAR_CLIENT_SCOPED_TABLES):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS uq_{table}_tenant_id_id;")

    for table in (*UUID_CLIENT_SCOPED_TABLES, "webhook_logs"):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS fk_{table}_tenant_id;")
        op.execute(f"DROP INDEX IF EXISTS ix_{table}_tenant_id;")
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS tenant_id;")
