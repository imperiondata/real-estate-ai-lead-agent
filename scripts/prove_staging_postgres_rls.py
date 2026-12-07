#!/usr/bin/env python3
"""Staging proof: Postgres RLS (external staging DB + local dry-run preflight).

Refuses staging execution unless **both** ``STAGING_DATABASE_URL`` is set
**and** ``--confirm STAGING`` is passed. Refuses (exit 2, prints
``STAGING_NOT_EXECUTED``) when the URL equals ``LIVE_DATABASE_URL`` or
``DATABASE_URL``, when the host is loopback (``127.0.0.1`` / ``localhost`` /
``::1``), or when any argument or env value is a demo email. The shared check runs
**before importing a database driver** and **before opening a socket**.

Pre-flight local dry-run mode (``--local-dry-run``):
Executes full Alembic migration (`0001 -> 0004`) + 24-table ``FORCE ROW LEVEL
SECURITY`` verification under ``imperion_app`` against a throwaway local Postgres
database (``v2_preflight_rls`` on ``127.0.0.1``) and drops it afterward.
Writes nothing under ``evidence/staging/`` and always prints
``staging_claim=false render_used=false live_database_used=false``.
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.staging_proof_common import (  # noqa: E402
    PROOF_LINE,
    SELF_TEST_FLAG,
    STAGING_NOT_EXECUTED,
    StagingNotExecuted,
    reject_demo_email,
    require_staging_confirmation,
    self_test,
)

LOCAL_DRY_RUN_FLAG = "--local-dry-run"
PREFLIGHT_DB = "v2_preflight_rls"
ALL_24_OPERATIONAL_TABLES = (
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


def _run_rls_verification(dsn: str, *, is_local_dry_run: bool) -> int:
    import psycopg2
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine

    import models as v1_models

    repo_root = Path(__file__).resolve().parent.parent
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", dsn)

    engine = create_engine(dsn)
    try:
        v1_models.Base.metadata.create_all(bind=engine)
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert heads == ["0004_full_operational_rls_and_composite_fks"], heads

    agency_a = uuid.UUID("72000000-0000-0000-0000-000000000001")
    tenant_a = uuid.UUID("72000000-0000-0000-0000-000000000101")
    tenant_b = uuid.UUID("72000000-0000-0000-0000-000000000102")
    owner_u = uuid.UUID("72000000-0000-0000-0000-000000000201")
    stranger_u = uuid.UUID("72000000-0000-0000-0000-000000000202")

    with psycopg2.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO clients (company_name, email, hashed_password, api_key, is_api_key_hashed) "
                "VALUES ('DryRun A', 'dry-a@local.invalid', 'x', 'dry-k-a', false), "
                "('DryRun B', 'dry-b@local.invalid', 'x', 'dry-k-b', false) RETURNING id, email"
            )
            cids = {email: cid for cid, email in cur.fetchall()}
            cid_a, cid_b = cids["dry-a@local.invalid"], cids["dry-b@local.invalid"]

            cur.execute("INSERT INTO agencies (id, name, slug) VALUES (%s, 'DryRun Ag', 'dry-ag')", (agency_a,))
            cur.execute(
                "INSERT INTO users (id, email, hashed_password, role) VALUES "
                "(%s, 'dry-owner@local.invalid', 'x', 'agency_owner'), "
                "(%s, 'dry-stranger@local.invalid', 'x', 'agency_owner')",
                (owner_u, stranger_u),
            )
            cur.execute(
                "INSERT INTO agency_memberships (agency_id, user_id, role, status) VALUES "
                "(%s, %s, 'agency_owner', 'active')",
                (agency_a, owner_u),
            )
            cur.execute(
                "INSERT INTO tenants (id, agency_id, legacy_client_id, industry_key) VALUES "
                "(%s, %s, %s, 'real_estate'), (%s, %s, %s, 'healthcare')",
                (tenant_a, agency_a, cid_a, tenant_b, agency_a, cid_b),
            )
            cur.execute(
                "INSERT INTO sessions (id, client_id, tenant_id) VALUES ('dry_s_a', %s, %s), ('dry_s_b', %s, %s)",
                (cid_a, tenant_a, cid_b, tenant_b),
            )
            cur.execute(
                "INSERT INTO leads (session_id, client_id, tenant_id, name) VALUES "
                "('dry_s_a', %s, %s, 'Lead A'), ('dry_s_b', %s, %s, 'Lead B')",
                (cid_a, tenant_a, cid_b, tenant_b),
            )
            cur.execute(
                "INSERT INTO messages (session_id, client_id, tenant_id, role, content) VALUES "
                "('dry_s_a', %s, %s, 'user', 'Msg A'), ('dry_s_b', %s, %s, 'user', 'Msg B')",
                (cid_a, tenant_a, cid_b, tenant_b),
            )
            cur.execute(
                "INSERT INTO webhook_logs (message_sid, tenant_id) VALUES ('SM_DRY_A', %s), ('SM_DRY_B', %s)",
                (tenant_a, tenant_b),
            )
            cur.execute(
                "INSERT INTO pricing_rules (client_id, tenant_id, location, bhk, list_price) VALUES "
                "(%s, %s, 'LocA', '2BHK', 8000000), (%s, %s, 'LocB', '3BHK', 9500000)",
                (cid_a, str(tenant_a), cid_b, str(tenant_b)),
            )
            cur.execute(
                "INSERT INTO inventory_units (client_id, tenant_id, project_name, unit_code, list_price) VALUES "
                "(%s, %s, 'TowerA', 'A-1', 8000000), (%s, %s, 'TowerB', 'B-1', 9500000)",
                (cid_a, str(tenant_a), cid_b, str(tenant_b)),
            )
        conn.commit()

    with psycopg2.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = ANY(%s)",
                (list(ALL_24_OPERATIONAL_TABLES),),
            )
            flags = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
            assert set(flags) == set(ALL_24_OPERATIONAL_TABLES), flags
            assert all(pair == (True, True) for pair in flags.values()), flags

            cur.execute("SET ROLE imperion_app")
            # 1. Missing GUC -> 0 rows
            cur.execute("SELECT count(*) FROM leads")
            assert cur.fetchone()[0] == 0
            # 2. Empty GUC -> 0 rows
            cur.execute("SELECT set_config('app.current_tenant_id', '', true)")
            cur.execute("SELECT count(*) FROM tenants")
            assert cur.fetchone()[0] == 0
            # 3. Tenant A isolated read
            cur.execute("SELECT set_config('app.current_tenant_id', %s, true)", (str(tenant_a),))
            cur.execute("SELECT name FROM leads")
            assert [r[0] for r in cur.fetchall()] == ["Lead A"]
            cur.execute("SELECT message_sid FROM webhook_logs")
            assert [r[0] for r in cur.fetchall()] == ["SM_DRY_A"]
            # 4. get_agency_portfolio_metrics authorized vs 42501
            cur.execute("SELECT tenant_id FROM get_agency_portfolio_metrics(%s, %s)", (agency_a, owner_u))
            assert len(cur.fetchall()) == 2
        conn.rollback()

    with psycopg2.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SET ROLE imperion_app")
            cur.execute("SELECT set_config('app.current_tenant_id', 'invalid-uuid-guc', true)")
            try:
                cur.execute("SELECT id FROM leads")
                raise AssertionError("Expected 22P02")
            except psycopg2.errors.InvalidTextRepresentation as exc:
                assert exc.pgcode == "22P02"
        conn.rollback()

    with psycopg2.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SET ROLE imperion_app")
            try:
                cur.execute("SELECT tenant_id FROM get_agency_portfolio_metrics(%s, %s)", (agency_a, stranger_u))
                raise AssertionError("Expected 42501")
            except psycopg2.errors.InsufficientPrivilege as exc:
                assert exc.pgcode == "42501"
        conn.rollback()

    if is_local_dry_run:
        print(f"LOCAL_DRY_RUN_RLS_PASS head={heads[0]} tables={len(ALL_24_OPERATIONAL_TABLES)}")
        print(PROOF_LINE)
    return 0


def _local_dry_run() -> int:
    admin_dsn = os.getenv("TEST_ADMIN_DSN", "postgresql://realestate:localpass@127.0.0.1:5432/postgres").strip()
    host = (urlparse(admin_dsn).hostname or "").lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        print(f"Refusing non-local host {host!r} for --local-dry-run")
        print(STAGING_NOT_EXECUTED)
        print(PROOF_LINE)
        return 2
    live_url = (os.getenv("LIVE_DATABASE_URL") or "").strip()
    if live_url and admin_dsn == live_url:
        print("Refusing LIVE_DATABASE_URL")
        print(STAGING_NOT_EXECUTED)
        print(PROOF_LINE)
        return 2

    db_name = f"{PREFLIGHT_DB}_{os.getpid()}"
    target_dsn = admin_dsn.rsplit("/", 1)[0] + f"/{db_name}"
    import psycopg2

    def _drop() -> None:
        adm = psycopg2.connect(admin_dsn)
        adm.autocommit = True
        try:
            with adm.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    (db_name,),
                )
                cur.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        finally:
            adm.close()

    _drop()
    adm = psycopg2.connect(admin_dsn)
    adm.autocommit = True
    try:
        with adm.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        adm.close()

    try:
        return _run_rls_verification(target_dsn, is_local_dry_run=True)
    finally:
        _drop()


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if SELF_TEST_FLAG in args:
        try:
            reject_demo_email(argv=args)
        except StagingNotExecuted as exc:
            print(str(exc))
            print(STAGING_NOT_EXECUTED)
            print(PROOF_LINE)
            return 2
        return self_test()

    if LOCAL_DRY_RUN_FLAG in args:
        try:
            reject_demo_email(argv=args)
        except StagingNotExecuted as exc:
            print(str(exc))
            print(STAGING_NOT_EXECUTED)
            print(PROOF_LINE)
            return 2
        return _local_dry_run()

    # Shared refusal check: called before importing a database driver and
    # before opening a socket.
    try:
        require_staging_confirmation(argv=args)
    except StagingNotExecuted as exc:
        print(str(exc))
        print(STAGING_NOT_EXECUTED)
        print(PROOF_LINE)
        return 2

    # Staging execution requires explicit provisioning; keep non-live runs safe.
    print(STAGING_NOT_EXECUTED)
    print(PROOF_LINE)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
