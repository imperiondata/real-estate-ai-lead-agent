"""Track A RLS tests (revision 0002).

Throwaway database ``v2_rls_track_a`` on 127.0.0.1 only. This module creates
it, migrates it, and drops it. It is not staging evidence:

    staging_claim=false
    render_used=false
    live_database_used=false

The Docker user ``realestate`` is a superuser. Superusers ignore FORCE RLS.
Every probe runs after ``SET ROLE imperion_app``. A connection that stays the
superuser and still sees rows has proved nothing.
"""

from __future__ import annotations

import os
import uuid
from urllib.parse import urlparse

import psycopg2
import pytest
from alembic import command
from alembic.config import Config

from app.migration.dry_run import IsolationError, assert_isolated_dsn

ADMIN_DSN = os.getenv(
    "TEST_ADMIN_DSN",
    "postgresql://realestate:localpass@127.0.0.1:5432/postgres",
)
TEST_DB = "v2_rls_track_a"
TEST_DSN = ADMIN_DSN.rsplit("/", 1)[0] + f"/{TEST_DB}"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
LOCAL_PROOF = "staging_claim=false render_used=false live_database_used=false"

APP_ROLE = "imperion_app"
METRICS_ROLE = "imperion_metrics_reader"
UNAUTHORIZED = "unauthorized agency portfolio access"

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
NOT_FORCED = (
    "agencies",
    "users",
    "agency_memberships",
    "clients",
    "industry_profiles",
)

AGENCY_A = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1")
AGENCY_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1")
TENANT_A1 = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
TENANT_A2 = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000002")
TENANT_B1 = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000001")
TENANT_SOLO = uuid.UUID("cccccccc-0000-0000-0000-000000000001")
OWNER = uuid.UUID("11111111-1111-1111-1111-111111111111")
MEMBER = uuid.UUID("22222222-2222-2222-2222-222222222222")
UNASSIGNED = uuid.UUID("33333333-3333-3333-3333-333333333333")
REVOKED = uuid.UUID("44444444-4444-4444-4444-444444444444")
STRANGER = uuid.UUID("55555555-5555-5555-5555-555555555555")
WORKFLOW_A = uuid.UUID("0a0a0a0a-0000-0000-0000-000000000001")
WORKFLOW_B = uuid.UUID("0b0b0b0b-0000-0000-0000-000000000001")


def _line(detail: str) -> str:
    line = f"{detail} {LOCAL_PROOF}"
    print(line)
    return line


def _assert_local_only() -> None:
    """Loopback only. Copied from the isolation drill refusal, not its schema."""
    try:
        assert_isolated_dsn(ADMIN_DSN, live_database_url=os.getenv("LIVE_DATABASE_URL"))
        assert_isolated_dsn(TEST_DSN, live_database_url=os.getenv("LIVE_DATABASE_URL"))
    except IsolationError as exc:
        pytest.fail(str(exc))
    host = (urlparse(ADMIN_DSN).hostname or "").lower()
    if host not in LOCAL_HOSTS:
        pytest.fail(f"Track A RLS tests refuse non-local host {host!r}")
    if "render.com" in host or host.startswith("dpg-"):
        pytest.fail(f"Track A RLS tests refuse Render host {host!r}")
    database = urlparse(TEST_DSN).path.lstrip("/")
    if database in {"", "realestate_db", "postgres"}:
        pytest.fail(f"Track A RLS tests refuse database {database!r}")
    if database != TEST_DB:
        pytest.fail(f"Track A RLS tests refuse database {database!r}")
    live = os.getenv("LIVE_DATABASE_URL", "").strip()
    if live and live in {ADMIN_DSN.strip(), TEST_DSN.strip()}:
        pytest.fail("Track A RLS tests refuse LIVE_DATABASE_URL")


def _alembic_config() -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DSN)
    return cfg


def _seed(dsn: str) -> None:
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO agencies (id, name, slug) VALUES "
                "(%s, 'Agency A', 'agency-a'), (%s, 'Agency B', 'agency-b')",
                (AGENCY_A, AGENCY_B),
            )
            cur.execute(
                "INSERT INTO users (id, email, hashed_password, role) VALUES "
                "(%s, 'owner@example.invalid', 'x', 'agency_owner'), "
                "(%s, 'member@example.invalid', 'x', 'agency_member'), "
                "(%s, 'unassigned@example.invalid', 'x', 'agency_member'), "
                "(%s, 'revoked@example.invalid', 'x', 'agency_owner'), "
                "(%s, 'stranger@example.invalid', 'x', 'agency_owner')",
                (OWNER, MEMBER, UNASSIGNED, REVOKED, STRANGER),
            )
            cur.execute(
                "INSERT INTO agency_memberships (agency_id, user_id, role, status) VALUES "
                "(%s, %s, 'agency_owner', 'active'), "
                "(%s, %s, 'agency_member', 'active'), "
                "(%s, %s, 'agency_member', 'active'), "
                "(%s, %s, 'agency_owner', 'revoked')",
                (AGENCY_A, OWNER, AGENCY_A, MEMBER, AGENCY_A, UNASSIGNED, AGENCY_A, REVOKED),
            )
            cur.execute(
                "INSERT INTO tenants (id, agency_id, industry_key, industry_profile_version) VALUES "
                "(%s, %s, 'real_estate', 1), "
                "(%s, %s, 'healthcare', 1), "
                "(%s, %s, 'real_estate', 1), "
                "(%s, NULL, 'healthcare', 1)",
                (TENANT_A1, AGENCY_A, TENANT_A2, AGENCY_A, TENANT_B1, AGENCY_B, TENANT_SOLO),
            )
            cur.execute(
                "INSERT INTO team_member_tenant_assignments (agency_id, user_id, tenant_id) "
                "VALUES (%s, %s, %s)",
                (AGENCY_A, MEMBER, TENANT_A1),
            )
            cur.execute(
                "INSERT INTO tenant_secrets (tenant_id, kind, ciphertext) VALUES "
                "(%s, 'whatsapp', 'cipher-a'), (%s, 'whatsapp', 'cipher-b')",
                (TENANT_A1, TENANT_B1),
            )
            cur.execute(
                "INSERT INTO onboarding_workflows (id, tenant_id, industry_key) VALUES "
                "(%s, %s, 'real_estate'), (%s, %s, 'real_estate')",
                (WORKFLOW_A, TENANT_A1, WORKFLOW_B, TENANT_B1),
            )
            cur.execute(
                "INSERT INTO onboarding_step_logs (workflow_id, step, idempotency_key) VALUES "
                "(%s, 'agency_registration', 'step-a'), "
                "(%s, 'agency_registration', 'step-b')",
                (WORKFLOW_A, WORKFLOW_B),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module")
def rls_db():
    """Create, migrate, seed, and drop ``v2_rls_track_a``."""
    _assert_local_only()
    print(LOCAL_PROOF)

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

    import models as v1_models

    from sqlalchemy import create_engine

    engine = create_engine(TEST_DSN)
    v1_models.Base.metadata.create_all(bind=engine)
    engine.dispose()

    command.upgrade(_alembic_config(), "head")
    _seed(TEST_DSN)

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


def _connect(dsn: str):
    _assert_local_only()
    return psycopg2.connect(dsn)


def _as_app(dsn: str):
    """Return a connection whose current_user is imperion_app, not the superuser."""
    conn = _connect(dsn)
    with conn.cursor() as cur:
        cur.execute("SELECT r.rolsuper FROM pg_roles r WHERE r.rolname = session_user")
        assert cur.fetchone()[0] is True, _line("session user must be superuser before SET ROLE")
        cur.execute("SET ROLE imperion_app")
        cur.execute("SELECT current_user")
        assert cur.fetchone()[0] == APP_ROLE, _line("probe must not run as the superuser")
    return conn


def _set_guc(cur, value: str, *, local: bool = True) -> None:
    cur.execute(
        "SELECT set_config('app.current_tenant_id', %s, %s)",
        (value, local),
    )


def _uuid(value) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _tenant_ids(cur) -> set[uuid.UUID]:
    cur.execute("SELECT id FROM tenants")
    return {_uuid(row[0]) for row in cur.fetchall()}


def test_roles_are_restricted_and_force_rls_is_on_tenant_tables_only(rls_db: str) -> None:
    conn = _as_app(rls_db)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT rolname, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolcanlogin "
                "FROM pg_roles WHERE rolname = ANY(%s)",
                ([APP_ROLE, METRICS_ROLE],),
            )
            rows = {row[0]: row[1:] for row in cur.fetchall()}
            assert set(rows) == {APP_ROLE, METRICS_ROLE}, _line("both NOLOGIN roles exist")
            for name, flags in rows.items():
                assert flags == (False, False, False, False, False), _line(
                    f"{name} must be NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOLOGIN"
                )

            cur.execute(
                "SELECT count(*) FROM pg_auth_members m "
                "JOIN pg_roles granted ON granted.oid = m.roleid "
                "JOIN pg_roles member ON member.oid = m.member "
                "WHERE granted.rolname = %s AND member.rolname = %s",
                (METRICS_ROLE, APP_ROLE),
            )
            assert cur.fetchone()[0] == 0, _line("imperion_app is not a member of the metrics role")

            cur.execute(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                "FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = ANY(%s)",
                (list(TENANT_TABLES),),
            )
            forced = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
            assert set(forced) == set(TENANT_TABLES), _line("all 24 tenant tables exist")
            assert all(flags == (True, True) for flags in forced.values()), _line(
                "ENABLE and FORCE ROW LEVEL SECURITY on all 24 tenant tables"
            )

            cur.execute(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                "FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = ANY(%s)",
                (list(NOT_FORCED),),
            )
            unforced = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
            assert set(unforced) == set(NOT_FORCED), _line("global and non-tenant tables exist")
            assert all(flags == (False, False) for flags in unforced.values()), _line(
                "global tables (agencies/users/agency_memberships/clients/industry_profiles) have no FORCE RLS"
            )

            cur.execute(
                "SELECT count(*) FROM pg_class c "
                "JOIN pg_roles r ON r.oid = c.relowner "
                "WHERE r.rolname = ANY(%s)",
                ([APP_ROLE, METRICS_ROLE],),
            )
            assert cur.fetchone()[0] == 0, _line("neither role owns a table")

            cur.execute(
                "SELECT r.rolname, p.prosecdef, p.proconfig "
                "FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner "
                "WHERE p.proname = 'get_agency_portfolio_metrics'"
            )
            owner, security_definer, proconfig = cur.fetchone()
            assert owner == METRICS_ROLE, _line("function owner is imperion_metrics_reader")
            assert security_definer is True, _line("function is SECURITY DEFINER")
            assert proconfig is not None and "search_path=public" in proconfig, _line(
                "function search_path is public"
            )

            cur.execute(
                "SELECT has_table_privilege('agency_memberships', 'SELECT'), "
                "has_table_privilege('tenants', 'SELECT'), "
                "has_function_privilege("
                "'get_agency_portfolio_metrics(uuid, uuid)', 'EXECUTE')"
            )
            membership_select, tenant_select, execute = cur.fetchone()
            assert membership_select is False, _line("app role cannot select agency_memberships")
            assert tenant_select is True, _line("app role can select tenants so the policy is reached")
            assert execute is True, _line("app role can execute the portfolio function")
    finally:
        conn.close()


def test_missing_guc_returns_no_rows(rls_db: str) -> None:
    conn = _as_app(rls_db)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('app.current_tenant_id', true)")
            assert cur.fetchone()[0] in (None, ""), _line("GUC starts unset")
            assert _tenant_ids(cur) == set(), _line("missing GUC returns no tenant rows")
    finally:
        conn.close()


def test_empty_guc_returns_no_rows(rls_db: str) -> None:
    conn = _as_app(rls_db)
    try:
        with conn.cursor() as cur:
            _set_guc(cur, "")
            assert _tenant_ids(cur) == set(), _line("empty GUC returns no tenant rows")
    finally:
        conn.close()


def test_non_uuid_guc_raises_22p02(rls_db: str) -> None:
    conn = _as_app(rls_db)
    try:
        with conn.cursor() as cur:
            _set_guc(cur, "not-a-uuid")
            with pytest.raises(psycopg2.errors.InvalidTextRepresentation) as excinfo:
                cur.execute("SELECT id FROM tenants")
        assert excinfo.value.pgcode == "22P02", _line("invalid UUID raises 22P02")
        conn.rollback()
    finally:
        conn.close()


def test_session_cannot_read_another_tenant(rls_db: str) -> None:
    left = _as_app(rls_db)
    right = _as_app(rls_db)
    try:
        with left.cursor() as cur:
            _set_guc(cur, str(TENANT_A1))
            assert _tenant_ids(cur) == {TENANT_A1}, _line("session A sees only tenant A")
            cur.execute("SELECT tenant_id FROM tenant_secrets")
            assert {_uuid(row[0]) for row in cur.fetchall()} == {TENANT_A1}, _line(
                "session A cannot read tenant B secrets"
            )
            cur.execute("SELECT workflow_id FROM onboarding_step_logs")
            assert {_uuid(row[0]) for row in cur.fetchall()} == {WORKFLOW_A}, _line(
                "session A cannot read tenant B step logs"
            )
        with right.cursor() as cur:
            _set_guc(cur, str(TENANT_B1))
            assert _tenant_ids(cur) == {TENANT_B1}, _line("session B sees only tenant B")
            assert TENANT_A1 not in _tenant_ids(cur), _line("session B cannot read tenant A")
    finally:
        left.close()
        right.close()


def test_reset_all_drops_previous_tenant(rls_db: str) -> None:
    conn = _as_app(rls_db)
    try:
        with conn.cursor() as cur:
            _set_guc(cur, str(TENANT_A1), local=False)
            assert _tenant_ids(cur) == {TENANT_A1}, _line("GUC set sees tenant A")
            cur.execute("RESET ALL")
            cur.execute("SET ROLE imperion_app")
            cur.execute("SELECT current_user")
            assert cur.fetchone()[0] == APP_ROLE, _line("pooled checkout sets the app role again")
            cur.execute("SELECT current_setting('app.current_tenant_id', true)")
            assert cur.fetchone()[0] in (None, ""), _line("RESET ALL cleared the tenant GUC")
            assert _tenant_ids(cur) == set(), _line("RESET ALL then no new GUC returns no rows")
    finally:
        conn.close()


def test_owner_sees_only_own_agency_tenants(rls_db: str) -> None:
    conn = _as_app(rls_db)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tenant_id, industry_key, industry_profile_version "
                "FROM get_agency_portfolio_metrics(%s, %s)",
                (AGENCY_A, OWNER),
            )
            rows = cur.fetchall()
        found = {_uuid(row[0]): (row[1], row[2]) for row in rows}
        assert set(found) == {TENANT_A1, TENANT_A2}, _line(
            "owner sees both agency A tenants and not agency B or standalone"
        )
        assert found[TENANT_A1] == ("real_estate", 1), _line("owner row returns industry columns")
        assert found[TENANT_A2] == ("healthcare", 1), _line("healthcare is a stored fixture key only")
        assert TENANT_B1 not in found, _line("owner does not see another agency")
        assert TENANT_SOLO not in found, _line("owner does not see a standalone tenant")
    finally:
        conn.close()


def test_member_sees_only_assigned_tenant(rls_db: str) -> None:
    conn = _as_app(rls_db)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tenant_id FROM get_agency_portfolio_metrics(%s, %s)",
                (AGENCY_A, MEMBER),
            )
            found = {_uuid(row[0]) for row in cur.fetchall()}
        assert found == {TENANT_A1}, _line("member sees only the assigned tenant")
    finally:
        conn.close()


def test_member_with_no_assignment_gets_empty_result(rls_db: str) -> None:
    conn = _as_app(rls_db)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tenant_id FROM get_agency_portfolio_metrics(%s, %s)",
                (AGENCY_A, UNASSIGNED),
            )
            rows = cur.fetchall()
        assert rows == [], _line("unassigned member gets an empty result, not an exception")
    finally:
        conn.close()


def test_unauthorized_callers_raise_42501(rls_db: str) -> None:
    for user_id, label in ((STRANGER, "no membership"), (REVOKED, "revoked owner")):
        conn = _as_app(rls_db)
        try:
            with conn.cursor() as cur:
                with pytest.raises(psycopg2.errors.InsufficientPrivilege) as excinfo:
                    cur.execute(
                        "SELECT tenant_id FROM get_agency_portfolio_metrics(%s, %s)",
                        (AGENCY_A, user_id),
                    )
            assert excinfo.value.pgcode == "42501", _line(f"{label} raises 42501")
            assert UNAUTHORIZED in str(excinfo.value), _line(
                f"{label} raises unauthorized agency portfolio access"
            )
            conn.rollback()
        finally:
            conn.close()


def test_direct_select_still_hides_other_tenant_after_function_exists(rls_db: str) -> None:
    conn = _as_app(rls_db)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tenant_id FROM get_agency_portfolio_metrics(%s, %s)",
                (AGENCY_A, OWNER),
            )
            assert {_uuid(row[0]) for row in cur.fetchall()} == {TENANT_A1, TENANT_A2}, _line(
                "function exists and returns the owner set"
            )
            _set_guc(cur, str(TENANT_A1))
            assert _tenant_ids(cur) == {TENANT_A1}, _line(
                "direct SELECT as imperion_app still cannot see the other tenant"
            )
    finally:
        conn.close()
