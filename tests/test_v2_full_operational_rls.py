"""Full operational RLS, composite FKs, and SessionLocal tenant propagation tests.

Exercises migration ``0004_full_operational_rls_and_composite_fks`` and
``database.py`` / worker tenant context propagation against a disposable local
PostgreSQL database (``v2_full_rls_test`` on ``127.0.0.1``).

Never connects to ``realestate_db``, ``LIVE_DATABASE_URL``, or Render.
"""

from __future__ import annotations

import os
import uuid
from urllib.parse import urlparse

import psycopg2
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import auth as v1_auth
import models as v1_models
from app.api.portal_v2 import router as portal_v2_router
from app.migration.dry_run import IsolationError, assert_isolated_dsn
from app.orchestrator.agent_registry import AgentRegistry
from app.orchestrator.ceo_orchestrator import CEOOrchestrator
from app.tenancy.auth import issue_v2_token
from config import use_rls_tenant, use_tenant
from database import (
    attach_tenant_context_listeners,
    get_db,
    set_tenant_context_for_client,
    tenant_session,
)

ADMIN_DSN = os.getenv(
    "TEST_ADMIN_DSN",
    "postgresql://realestate:localpass@127.0.0.1:5432/postgres",
)
TEST_DB = "v2_full_rls_test"
TEST_DSN = ADMIN_DSN.rsplit("/", 1)[0] + f"/{TEST_DB}"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

AGENCY_A = uuid.UUID("10101010-1010-1010-1010-101010101010")
TENANT_A = uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111")
TENANT_B = uuid.UUID("bbbbbbbb-2222-2222-2222-222222222222")
USER_A = uuid.UUID("11111111-aaaa-aaaa-aaaa-111111111111")

OPERATIONAL_TABLES = (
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


def _assert_local_only() -> None:
    try:
        assert_isolated_dsn(ADMIN_DSN, live_database_url=os.getenv("LIVE_DATABASE_URL"))
        assert_isolated_dsn(TEST_DSN, live_database_url=os.getenv("LIVE_DATABASE_URL"))
    except IsolationError as exc:
        pytest.fail(str(exc))
    host = (urlparse(ADMIN_DSN).hostname or "").lower()
    if host not in LOCAL_HOSTS:
        pytest.fail(f"Refusing non-local host {host!r}")
    db_name = urlparse(TEST_DSN).path.lstrip("/")
    if db_name != TEST_DB or db_name in {"realestate_db", "postgres"}:
        pytest.fail(f"Refusing database {db_name!r}")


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
def migrated_rls_db():
    """Upgrade through 0003, seed legacy rows, then upgrade to 0004 and verify."""
    _assert_local_only()
    _drop_db()

    admin = psycopg2.connect(ADMIN_DSN)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{TEST_DB}"')
    finally:
        admin.close()

    engine = create_engine(TEST_DSN, pool_size=4, max_overflow=2)
    v1_models.Base.metadata.create_all(bind=engine)
    command.upgrade(_alembic_cfg(), "0003_industry_profiles")

    # Seed pre-0004 legacy rows to prove clean backfill + tenant isolation
    pw_hash = v1_auth.get_password_hash("demo-pass-123")
    with psycopg2.connect(TEST_DSN) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO clients (company_name, email, hashed_password, api_key, is_api_key_hashed) "
                "VALUES ('Alpha Co', 'alpha@rls.test', 'x', 'alpha-key', false), "
                "('Beta Co', 'beta@rls.test', 'x', 'beta-key', false) RETURNING id, email"
            )
            clients = {email: cid for cid, email in cur.fetchall()}
            cid_a = clients["alpha@rls.test"]
            cid_b = clients["beta@rls.test"]

            cur.execute(
                "INSERT INTO agencies (id, name, slug) VALUES (%s, 'Agency RLS', 'agency-rls')",
                (AGENCY_A,),
            )
            cur.execute(
                "INSERT INTO tenants (id, agency_id, legacy_client_id, industry_key) VALUES "
                "(%s, %s, %s, 'real_estate'), (%s, %s, %s, 'real_estate')",
                (TENANT_A, AGENCY_A, cid_a, TENANT_B, AGENCY_A, cid_b),
            )
            cur.execute(
                "INSERT INTO users (id, email, hashed_password, role, is_active) "
                "VALUES (%s, 'usera@rls.test', %s, 'client_admin', true)",
                (USER_A, pw_hash),
            )
            cur.execute(
                "INSERT INTO tenant_memberships (tenant_id, user_id, role, status) "
                "VALUES (%s, %s, 'client_admin', 'active')",
                (TENANT_A, USER_A),
            )
            cur.execute(
                "INSERT INTO sessions (id, client_id) VALUES ('sess_a', %s), ('sess_b', %s)",
                (cid_a, cid_b),
            )
            cur.execute(
                "INSERT INTO leads (session_id, client_id, name, phone) VALUES "
                "('sess_a', %s, 'Lead Alpha', '+911111111111'), "
                "('sess_b', %s, 'Lead Beta', '+912222222222') RETURNING id",
                (cid_a, cid_b),
            )
            cur.execute("SELECT id FROM leads WHERE session_id = 'sess_a'")
            lead_a = cur.fetchone()[0]
            cur.execute("SELECT id FROM leads WHERE session_id = 'sess_b'")
            lead_b = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO messages (session_id, client_id, role, content) VALUES "
                "('sess_a', %s, 'user', 'Msg Alpha'), ('sess_b', %s, 'user', 'Msg Beta')",
                (cid_a, cid_b),
            )
            cur.execute(
                "INSERT INTO pricing_rules (client_id, location, bhk, list_price) VALUES "
                "(%s, 'Baner', '2BHK', 8500000), (%s, 'Wakad', '3BHK', 9500000)",
                (cid_a, cid_b),
            )
            cur.execute(
                "INSERT INTO inventory_units (client_id, project_name, unit_code, list_price) VALUES "
                "(%s, 'AlphaTower', 'A-1', 8500000), (%s, 'BetaTower', 'B-1', 9500000)",
                (cid_a, cid_b),
            )
            cur.execute(
                "INSERT INTO notification_logs (client_id, lead_id, correlation_id, status, escalate_at) VALUES "
                "(%s, %s, %s, 'pending_ack', now()), (%s, %s, %s, 'pending_ack', now())",
                (cid_a, lead_a, str(uuid.uuid4()), cid_b, lead_b, str(uuid.uuid4())),
            )
        conn.commit()

    # Now upgrade to head (0004_full_operational_rls_and_composite_fks)
    command.upgrade(_alembic_cfg(), "head")

    # Seed mapped webhook_logs rows with tenant_id after 0004 adds tenant_id
    with psycopg2.connect(TEST_DSN) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO webhook_logs (message_sid, tenant_id) VALUES "
                "('SM_ALPHA_1', %s), ('SM_BETA_1', %s)",
                (TENANT_A, TENANT_B),
            )
        conn.commit()

    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    attach_tenant_context_listeners(SessionFactory, engine)

    try:
        yield {
            "dsn": TEST_DSN,
            "engine": engine,
            "SessionFactory": SessionFactory,
            "cid_a": cid_a,
            "cid_b": cid_b,
            "lead_a": lead_a,
            "lead_b": lead_b,
        }
    finally:
        engine.dispose()
        _drop_db()


def test_single_head_and_backfill_and_force_rls(migrated_rls_db):
    script = ScriptDirectory.from_config(_alembic_cfg())
    assert script.get_heads() == ["0004_full_operational_rls_and_composite_fks"]

    with psycopg2.connect(migrated_rls_db["dsn"]) as conn:
        with conn.cursor() as cur:
            # Verify backfill populated tenant_id on legacy rows
            for table in ("sessions", "leads", "messages", "pricing_rules", "inventory_units", "notification_logs"):
                cur.execute(f"SELECT count(*) FROM {table} WHERE tenant_id IS NULL")
                assert cur.fetchone()[0] == 0, f"{table} had unbackfilled tenant_id"

            # Verify FORCE RLS enabled on all 15 operational tables
            cur.execute(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = ANY(%s)",
                (list(OPERATIONAL_TABLES),),
            )
            flags = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
            assert set(flags) == set(OPERATIONAL_TABLES)
            assert all(pair == (True, True) for pair in flags.values()), flags


def test_composite_tenant_foreign_keys_block_cross_tenant_links(migrated_rls_db):
    with psycopg2.connect(migrated_rls_db["dsn"]) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO sessions (id, client_id, tenant_id) VALUES ('sess_a2', %s, %s)",
                (migrated_rls_db["cid_a"], TENANT_A),
            )
            conn.commit()
            with pytest.raises(psycopg2.errors.ForeignKeyViolation):
                cur.execute(
                    "INSERT INTO leads (session_id, client_id, tenant_id, name) "
                    "VALUES ('sess_a2', %s, %s, 'Spoofed Lead')",
                    (migrated_rls_db["cid_b"], TENANT_B),
                )
        conn.rollback()
        with conn.cursor() as cur:
            with pytest.raises(psycopg2.errors.ForeignKeyViolation):
                cur.execute(
                    "INSERT INTO messages (session_id, client_id, tenant_id, role, content) "
                    "VALUES ('sess_a', %s, %s, 'user', 'Cross-tenant message')",
                    (migrated_rls_db["cid_b"], TENANT_B),
                )
        conn.rollback()
        with conn.cursor() as cur:
            with pytest.raises(psycopg2.errors.ForeignKeyViolation):
                cur.execute(
                    "INSERT INTO notification_logs (client_id, lead_id, tenant_id, correlation_id, status, escalate_at) "
                    "VALUES (%s, %s, %s, %s, 'pending_ack', now())",
                    (migrated_rls_db["cid_b"], migrated_rls_db["lead_a"], TENANT_B, str(uuid.uuid4())),
                )
        conn.rollback()


def test_imperion_app_enforces_fail_closed_rls_on_operational_tables(migrated_rls_db):
    with psycopg2.connect(migrated_rls_db["dsn"]) as conn:
        with conn.cursor() as cur:
            cur.execute("SET ROLE imperion_app")
            # 1. Unset GUC -> 0 rows across leads, messages, webhook_logs, pricing_rules, inventory_units
            for table in ("leads", "messages", "webhook_logs", "pricing_rules", "inventory_units"):
                cur.execute(f"SELECT count(*) FROM {table}")
                assert cur.fetchone()[0] == 0, f"{table} leaked rows with unset GUC"

            # 2. Empty GUC -> 0 rows
            cur.execute("SELECT set_config('app.current_tenant_id', '', true)")
            for table in ("leads", "messages", "webhook_logs", "pricing_rules", "inventory_units"):
                cur.execute(f"SELECT count(*) FROM {table}")
                assert cur.fetchone()[0] == 0, f"{table} leaked rows with empty GUC"

            # 3. Tenant A sees only Tenant A
            cur.execute("SELECT set_config('app.current_tenant_id', %s, true)", (str(TENANT_A),))
            cur.execute("SELECT name FROM leads")
            assert [r[0] for r in cur.fetchall()] == ["Lead Alpha"]
            cur.execute("SELECT content FROM messages")
            assert [r[0] for r in cur.fetchall()] == ["Msg Alpha"]
            cur.execute("SELECT message_sid FROM webhook_logs")
            assert [r[0] for r in cur.fetchall()] == ["SM_ALPHA_1"]
            cur.execute("SELECT location FROM pricing_rules")
            assert [r[0] for r in cur.fetchall()] == ["Baner"]
            cur.execute("SELECT project_name FROM inventory_units")
            assert [r[0] for r in cur.fetchall()] == ["AlphaTower"]
        conn.rollback()

    # 4. Invalid non-UUID GUC -> raises 22P02
    with psycopg2.connect(migrated_rls_db["dsn"]) as conn:
        with conn.cursor() as cur:
            cur.execute("SET ROLE imperion_app")
            cur.execute("SELECT set_config('app.current_tenant_id', 'not-a-valid-uuid', true)")
            with pytest.raises(psycopg2.errors.InvalidTextRepresentation) as exc:
                cur.execute("SELECT id FROM leads")
            assert exc.value.pgcode == "22P02"
        conn.rollback()


def test_session_local_and_pool_reset_propagate_tenant_guc_under_imperion_app(migrated_rls_db):
    SessionFactory = migrated_rls_db["SessionFactory"]

    # Explicit tenant_session running as imperion_app reads only TENANT_A
    with tenant_session(str(TENANT_A), session_factory=SessionFactory, role="imperion_app") as db:
        guc_val = db.execute(text("SELECT current_setting('app.current_tenant_id', true)")).scalar()
        assert guc_val == str(TENANT_A)
        lead_names = [r.name for r in db.query(v1_models.Lead).all()]
        assert lead_names == ["Lead Alpha"]

        # Legacy client_id insert inside active TENANT_A session auto-populates tenant_id via trigger
        db.add(v1_models.PricingRule(client_id=migrated_rls_db["cid_a"], location="Aundh", bhk="3BHK", list_price=12000000))
        db.commit()

    # After pool checkin (RESET ALL), checking out without tenant context resets role and GUC cleanly
    with SessionFactory() as db:
        db.execute(text("SET LOCAL ROLE imperion_app"))
        assert db.execute(text("SELECT current_setting('app.current_tenant_id', true)")).scalar() in (None, "")
        assert db.query(v1_models.Lead).all() == []

    # Legacy client_id helper resolves TENANT_B cleanly under imperion_app
    with SessionFactory() as db:
        db.execute(text("SET LOCAL ROLE imperion_app"))
        resolved = set_tenant_context_for_client(db, migrated_rls_db["cid_b"])
        assert resolved == str(TENANT_B)
        assert [r.name for r in db.query(v1_models.Lead).all()] == ["Lead Beta"]


@pytest.mark.asyncio
async def test_ceo_worker_propagates_tenant_guc_to_sqlalchemy_session(migrated_rls_db):
    SessionFactory = migrated_rls_db["SessionFactory"]
    observed = {}

    async def handler(event: dict):
        with SessionFactory() as db:
            db.execute(text("SET LOCAL ROLE imperion_app"))
            observed["guc"] = db.execute(text("SELECT current_setting('app.current_tenant_id', true)")).scalar()
            observed["leads"] = [l.name for l in db.query(v1_models.Lead).all()]

    ceo = CEOOrchestrator(registry=AgentRegistry())
    ceo.register_agent("rls_worker_probe", handler, ["lead.scored"])
    await ceo.handle_event({"event_type": "lead.scored", "tenant_id": str(TENANT_B)})

    assert observed["guc"] == str(TENANT_B)
    assert observed["leads"] == ["Lead Beta"]

    # ContextVar reset cleanly after worker finishes
    with SessionFactory() as db:
        db.execute(text("SET LOCAL ROLE imperion_app"))
        assert db.execute(text("SELECT current_setting('app.current_tenant_id', true)")).scalar() in (None, "")


def test_portal_v2_route_runs_under_imperion_app_with_force_rls(migrated_rls_db):
    SessionFactory = migrated_rls_db["SessionFactory"]
    app = FastAPI()
    app.include_router(portal_v2_router)

    def override_db():
        with SessionFactory() as db:
            db.execute(text("SET LOCAL ROLE imperion_app"))
            yield db

    app.dependency_overrides[get_db] = override_db
    with SessionFactory() as db:
        user_a = db.execute(text("SELECT id, role FROM users WHERE id = :id"), {"id": USER_A}).mappings().one()
    from types import SimpleNamespace
    token = issue_v2_token(SimpleNamespace(id=user_a["id"], role=user_a["role"]))

    with TestClient(app) as client:
        ok = client.get(
            f"/api/v2/portal/leads/{migrated_rls_db['lead_a']}?tenant_id={TENANT_A}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["name"] == "Lead Alpha"

        # Tenant B lead under TENANT_A context is denied (404 hidden by RLS / 403)
        denied = client.get(
            f"/api/v2/portal/leads/{migrated_rls_db['lead_b']}?tenant_id={TENANT_A}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert denied.status_code in (403, 404), denied.text
