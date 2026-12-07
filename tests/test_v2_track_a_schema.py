"""Track A schema tests (revision 0001).

These run against a throwaway local PostgreSQL database that this module
creates, migrates, and drops. They are not staging evidence:

    staging_claim=false
    render_used=false
    live_database_used=false

The test database is ``v2_track_a_test`` on 127.0.0.1 only. A Render host, a
``dpg-`` host, or ``LIVE_DATABASE_URL`` is refused before any connection.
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
from sqlalchemy import create_engine

ADMIN_DSN = os.getenv(
    "TEST_ADMIN_DSN",
    "postgresql://realestate:localpass@127.0.0.1:5432/postgres",
)
TEST_DB = "v2_track_a_test"
TEST_DSN = ADMIN_DSN.rsplit("/", 1)[0] + f"/{TEST_DB}"

TABLES = (
    "agencies",
    "tenants",
    "users",
    "agency_memberships",
    "tenant_memberships",
    "team_member_tenant_assignments",
    "onboarding_workflows",
    "onboarding_step_logs",
    "tenant_secrets",
    "export_jobs",
    "webhook_destinations",
    "tenant_webhook_events",
)


def _assert_local_only() -> None:
    host = (urlparse(ADMIN_DSN).hostname or "").lower()
    if host not in {"127.0.0.1", "localhost"}:
        pytest.fail(f"Track A schema tests refuse non-local host {host!r}")
    if "render.com" in host or host.startswith("dpg-"):
        pytest.fail(f"Track A schema tests refuse Render host {host!r}")
    live = os.getenv("LIVE_DATABASE_URL", "").strip()
    if live and ADMIN_DSN.strip() == live:
        pytest.fail("Track A schema tests refuse LIVE_DATABASE_URL")


def _alembic_config() -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DSN)
    return cfg


@pytest.fixture(scope="session")
def track_a_db():
    """Create, migrate, and drop ``v2_track_a_test``."""
    _assert_local_only()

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
            cur.execute(f'CREATE DATABASE "{TEST_DB}"')
    finally:
        admin.close()

    # The migration references clients.id. Create the V1 shape first; this is a
    # throwaway database, not realestate_db.
    import models as v1_models

    engine = create_engine(TEST_DSN)
    v1_models.Base.metadata.create_all(bind=engine)
    engine.dispose()

    command.upgrade(_alembic_config(), "head")

    try:
        yield TEST_DSN
    finally:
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


def test_alembic_tree_has_exactly_one_head() -> None:
    """One head, not one revision. 0004 sits on 0003 sits on 0002 sits on 0001."""
    script = ScriptDirectory.from_config(_alembic_config())
    assert script.get_heads() == ["0004_full_operational_rls_and_composite_fks"]
    assert len(list(script.walk_revisions())) == 4


def test_revision_creates_every_track_a_table(track_a_db: str) -> None:
    conn = psycopg2.connect(track_a_db)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = ANY(%s)",
                (list(TABLES),),
            )
            found = {row[0] for row in cur.fetchall()}
        assert found == set(TABLES)
    finally:
        conn.close()


def test_standalone_tenant_without_agency_is_allowed(track_a_db: str) -> None:
    conn = psycopg2.connect(track_a_db)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tenants (agency_id, industry_key, industry_profile_version) "
                "VALUES (NULL, 'real_estate', 1) RETURNING id"
            )
            tenant_id = cur.fetchone()[0]
        conn.commit()
        assert tenant_id is not None
    finally:
        conn.close()


def test_assignment_rejects_tenant_from_another_agency(track_a_db: str) -> None:
    agency_a, agency_b, user_id, tenant_a = _seed_agency_user_tenant(track_a_db)
    conn = psycopg2.connect(track_a_db)
    try:
        with conn.cursor() as cur:
            with pytest.raises(psycopg2.errors.ForeignKeyViolation):
                cur.execute(
                    "INSERT INTO team_member_tenant_assignments "
                    "(agency_id, user_id, tenant_id) VALUES (%s, %s, %s)",
                    (agency_b, user_id, tenant_a),
                )
        conn.rollback()
    finally:
        conn.close()


def test_agencies_id_is_immutable(track_a_db: str) -> None:
    agency_id, _, _, _ = _seed_agency_user_tenant(track_a_db)
    _assert_immutable_update(
        track_a_db,
        "UPDATE agencies SET id = %s WHERE id = %s",
        (uuid.uuid4(), agency_id),
        "agencies.id",
    )


def test_tenants_id_is_immutable(track_a_db: str) -> None:
    _, _, _, tenant_id = _seed_agency_user_tenant(track_a_db)
    _assert_immutable_update(
        track_a_db,
        "UPDATE tenants SET id = %s WHERE id = %s",
        (uuid.uuid4(), tenant_id),
        "tenants.id",
    )


def test_tenants_agency_id_is_immutable(track_a_db: str) -> None:
    agency_id, other_agency_id, _, tenant_id = _seed_agency_user_tenant(track_a_db)
    _assert_immutable_update(
        track_a_db,
        "UPDATE tenants SET agency_id = %s WHERE id = %s",
        (other_agency_id, tenant_id),
        "tenants.agency_id",
    )
    conn = psycopg2.connect(track_a_db)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT agency_id FROM tenants WHERE id = %s", (tenant_id,))
            assert str(cur.fetchone()[0]) == str(agency_id)
    finally:
        conn.close()


def test_onboarding_idempotency_key_is_unique(track_a_db: str) -> None:
    _, _, _, tenant_id = _seed_agency_user_tenant(track_a_db)
    conn = psycopg2.connect(track_a_db)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO onboarding_workflows (tenant_id, industry_key) "
                "VALUES (%s, 'real_estate') RETURNING id",
                (tenant_id,),
            )
            workflow_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO onboarding_step_logs "
                "(workflow_id, step, idempotency_key) VALUES (%s, %s, %s)",
                (workflow_id, "agency_registration", "key-1"),
            )
            with pytest.raises(psycopg2.errors.UniqueViolation):
                cur.execute(
                    "INSERT INTO onboarding_step_logs "
                    "(workflow_id, step, idempotency_key) VALUES (%s, %s, %s)",
                    (workflow_id, "agency_registration", "key-1"),
                )
        conn.rollback()
    finally:
        conn.close()


def test_tenant_secret_kind_is_unique_per_tenant(track_a_db: str) -> None:
    _, _, _, tenant_id = _seed_agency_user_tenant(track_a_db)
    conn = psycopg2.connect(track_a_db)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tenant_secrets (tenant_id, kind, ciphertext) "
                "VALUES (%s, 'whatsapp', 'cipher-1')",
                (tenant_id,),
            )
            with pytest.raises(psycopg2.errors.UniqueViolation):
                cur.execute(
                    "INSERT INTO tenant_secrets (tenant_id, kind, ciphertext) "
                    "VALUES (%s, 'whatsapp', 'cipher-2')",
                    (tenant_id,),
                )
        conn.rollback()
    finally:
        conn.close()


def _assert_immutable_update(dsn: str, sql: str, params: tuple, column: str) -> None:
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            with pytest.raises(psycopg2.Error) as excinfo:
                cur.execute(sql, params)
        conn.rollback()
        assert getattr(excinfo.value, "pgcode", None) == "55000"
        assert f"immutable column {column}" in str(excinfo.value)
    finally:
        conn.close()


def _seed_agency_user_tenant(dsn: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    agency_a, agency_b = uuid.uuid4(), uuid.uuid4()
    user_id = uuid.uuid4()
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agencies (id, name, slug) VALUES (%s, 'Agency A', %s), (%s, 'Agency B', %s)",
                (agency_a, f"agency-a-{agency_a}", agency_b, f"agency-b-{agency_b}"),
            )
            cur.execute(
                "INSERT INTO users (id, email, hashed_password, role) "
                "VALUES (%s, %s, 'x', 'agency_member')",
                (user_id, f"user-{user_id}@example.invalid"),
            )
            cur.execute(
                "INSERT INTO agency_memberships (agency_id, user_id, role) "
                "VALUES (%s, %s, 'agency_member')",
                (agency_a, user_id),
            )
            cur.execute(
                "INSERT INTO tenants (agency_id, industry_key) VALUES (%s, 'real_estate') RETURNING id",
                (agency_a,),
            )
            tenant_a = cur.fetchone()[0]
        conn.commit()
        return agency_a, agency_b, user_id, tenant_a
    finally:
        conn.close()
