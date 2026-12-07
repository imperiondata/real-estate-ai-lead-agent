"""Pre-flight PostgreSQL RLS verification covering all 24 operational tenant tables.

Executes against a disposable loopback database (``v2_staging_rls_preflight`` on
``127.0.0.1``) so all Alembic migrations (``0001 -> 0004``), roles, ``FORCE ROW
LEVEL SECURITY`` flags, fail-closed ``app.current_tenant_id`` GUC behavior, and
``scripts/prove_staging_postgres_rls.py --local-dry-run`` are verified before any
staging deploy.

Never writes to ``evidence/staging/`` and never touches ``realestate_db``,
``LIVE_DATABASE_URL``, or Render.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

import psycopg2
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import models as v1_models
from app.migration.dry_run import IsolationError, assert_isolated_dsn
from database import attach_tenant_context_listeners, tenant_session

ROOT = Path(__file__).resolve().parents[1]
ADMIN_DSN = os.getenv(
    "TEST_ADMIN_DSN",
    "postgresql://realestate:localpass@127.0.0.1:5432/postgres",
)
TEST_DB = "v2_staging_rls_preflight"
TEST_DSN = ADMIN_DSN.rsplit("/", 1)[0] + f"/{TEST_DB}"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

TRACK_A_TENANT_TABLES = (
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
V1_OPERATIONAL_TABLES = (
    "sessions",
    "leads",
    "messages",
    "webhook_logs",
    "pricing_rules",
    "inventory_units",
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
ALL_24_OPERATIONAL_TABLES = (*TRACK_A_TENANT_TABLES, *V1_OPERATIONAL_TABLES)

AGENCY_A = uuid.UUID("71000000-0000-0000-0000-000000000001")
TENANT_A = uuid.UUID("71000000-0000-0000-0000-000000000101")
TENANT_B = uuid.UUID("71000000-0000-0000-0000-000000000102")


def _assert_local_only() -> None:
    try:
        assert_isolated_dsn(ADMIN_DSN, live_database_url=os.getenv("LIVE_DATABASE_URL"))
        assert_isolated_dsn(TEST_DSN, live_database_url=os.getenv("LIVE_DATABASE_URL"))
    except IsolationError as exc:
        pytest.fail(str(exc))
    host = (urlparse(ADMIN_DSN).hostname or "").lower()
    if host not in LOCAL_HOSTS:
        pytest.fail(f"Refusing non-local host {host!r}")
    if urlparse(TEST_DSN).path.lstrip("/") != TEST_DB:
        pytest.fail("Unexpected database name")


def _alembic_cfg() -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DSN)
    return cfg


def _drop_db() -> None:
    admin = psycopg2.connect(ADMIN_DSN)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (TEST_DB,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}"')
    finally:
        admin.close()


@pytest.fixture(scope="module")
def preflight_rls_db():
    _assert_local_only()
    _drop_db()
    admin = psycopg2.connect(ADMIN_DSN)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{TEST_DB}"')
    finally:
        admin.close()

    engine = create_engine(TEST_DSN)
    v1_models.Base.metadata.create_all(bind=engine)
    command.upgrade(_alembic_cfg(), "head")

    with psycopg2.connect(TEST_DSN) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO clients (company_name, email, hashed_password, api_key, is_api_key_hashed) "
                "VALUES ('Preflight A', 'pf-a@local.invalid', 'x', 'pf-k-a', false), "
                "('Preflight B', 'pf-b@local.invalid', 'x', 'pf-k-b', false) RETURNING id, email"
            )
            cids = {email: cid for cid, email in cur.fetchall()}
            cid_a, cid_b = cids["pf-a@local.invalid"], cids["pf-b@local.invalid"]

            cur.execute("INSERT INTO agencies (id, name, slug) VALUES (%s, 'Preflight Ag', 'pf-ag')", (AGENCY_A,))
            cur.execute(
                "INSERT INTO tenants (id, agency_id, legacy_client_id, industry_key) VALUES "
                "(%s, %s, %s, 'real_estate'), (%s, %s, %s, 'healthcare')",
                (TENANT_A, AGENCY_A, cid_a, TENANT_B, AGENCY_A, cid_b),
            )
            cur.execute(
                "INSERT INTO sessions (id, client_id, tenant_id) VALUES "
                "('pf_s_a', %s, %s), ('pf_s_b', %s, %s)",
                (cid_a, TENANT_A, cid_b, TENANT_B),
            )
            cur.execute(
                "INSERT INTO leads (session_id, client_id, tenant_id, name) VALUES "
                "('pf_s_a', %s, %s, 'Alpha Lead'), ('pf_s_b', %s, %s, 'Beta Lead')",
                (cid_a, TENANT_A, cid_b, TENANT_B),
            )
            cur.execute(
                "INSERT INTO messages (session_id, client_id, tenant_id, role, content) VALUES "
                "('pf_s_a', %s, %s, 'user', 'Alpha msg'), ('pf_s_b', %s, %s, 'user', 'Beta msg')",
                (cid_a, TENANT_A, cid_b, TENANT_B),
            )
            cur.execute(
                "INSERT INTO webhook_logs (message_sid, tenant_id) VALUES "
                "('SM_PF_A', %s), ('SM_PF_B', %s)",
                (TENANT_A, TENANT_B),
            )
            cur.execute(
                "INSERT INTO pricing_rules (client_id, tenant_id, location, bhk, list_price) VALUES "
                "(%s, %s, 'LocA', '2BHK', 8000000), (%s, %s, 'LocB', '3BHK', 9500000)",
                (cid_a, str(TENANT_A), cid_b, str(TENANT_B)),
            )
            cur.execute(
                "INSERT INTO inventory_units (client_id, tenant_id, project_name, unit_code, list_price) VALUES "
                "(%s, %s, 'ProjA', 'U-1', 8000000), (%s, %s, 'ProjB', 'U-2', 9500000)",
                (cid_a, str(TENANT_A), cid_b, str(TENANT_B)),
            )
        conn.commit()

    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    attach_tenant_context_listeners(SessionFactory, engine)
    try:
        yield {"dsn": TEST_DSN, "SessionFactory": SessionFactory}
    finally:
        engine.dispose()
        _drop_db()


def test_all_24_operational_tables_force_rls_and_isolate_under_imperion_app(preflight_rls_db):
    assert len(ALL_24_OPERATIONAL_TABLES) == 24
    script = ScriptDirectory.from_config(_alembic_cfg())
    assert script.get_heads() == ["0004_full_operational_rls_and_composite_fks"]

    with psycopg2.connect(preflight_rls_db["dsn"]) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = ANY(%s)",
                (list(ALL_24_OPERATIONAL_TABLES),),
            )
            flags = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
            assert set(flags) == set(ALL_24_OPERATIONAL_TABLES)
            assert all(pair == (True, True) for pair in flags.values()), flags

            cur.execute("SET ROLE imperion_app")
            # Unset and empty fail closed across leads, messages, webhook_logs, pricing_rules, inventory_units
            for table in ("tenants", "leads", "messages", "webhook_logs", "pricing_rules", "inventory_units"):
                cur.execute(f"SELECT count(*) FROM {table}")
                assert cur.fetchone()[0] == 0
                cur.execute("SELECT set_config('app.current_tenant_id', '', true)")
                cur.execute(f"SELECT count(*) FROM {table}")
                assert cur.fetchone()[0] == 0

            # Invalid UUID raises 22P02
            cur.execute("SELECT set_config('app.current_tenant_id', 'bad-uuid', true)")
            with pytest.raises(psycopg2.errors.InvalidTextRepresentation) as exc:
                cur.execute("SELECT id FROM leads")
            assert exc.value.pgcode == "22P02"
        conn.rollback()

    # SQLAlchemy tenant_session isolates TENANT_A cleanly under imperion_app across commits
    with tenant_session(str(TENANT_A), session_factory=preflight_rls_db["SessionFactory"], role="imperion_app") as db:
        names = [r.name for r in db.query(v1_models.Lead).all()]
        assert names == ["Alpha Lead"]
        db.commit()
        # Post-commit transaction in same session must retain both role and tenant GUC
        assert db.execute(text("SELECT current_user")).scalar() == "imperion_app"
        assert [r.name for r in db.query(v1_models.Lead).all()] == ["Alpha Lead"]
        assert db.execute(text("SELECT count(*) FROM webhook_logs")).scalar() == 1


def test_prove_staging_postgres_rls_local_dry_run_exits_0_and_writes_no_staging_log():
    proc = subprocess.run(
        [sys.executable, "scripts/prove_staging_postgres_rls.py", "--local-dry-run"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "LOCAL_DRY_RUN_RLS_PASS" in proc.stdout
    assert "staging_claim=false render_used=false live_database_used=false" in proc.stdout
    assert not (ROOT / "evidence" / "staging").exists()


def test_prove_staging_e2e_agency_local_dry_run_exits_0_and_writes_no_staging_log():
    proc = subprocess.run(
        [sys.executable, "scripts/prove_staging_e2e_agency.py", "--local-dry-run"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "LOCAL_DRY_RUN_E2E_PASS assertions=10" in proc.stdout
    assert "staging_claim=false render_used=false live_database_used=false" in proc.stdout
    assert not (ROOT / "evidence" / "staging").exists()
