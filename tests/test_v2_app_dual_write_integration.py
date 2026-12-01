"""Isolated integration tests for the real application V2 dual-write path.

Exercises ``config.settings.V2_DUAL_WRITE``, ``app.migration.app_dual_write``,
``main.py`` (``process_unified_lead``, ``update_lead_stage``, ``whatsapp_webhook``),
and ``agent.process_chat`` against a disposable synthetic PostgreSQL database
(``v2_app_dual_write_test``) on ``127.0.0.1``.

Never touches ``realestate_db``, ``LIVE_DATABASE_URL``, or Render.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import psycopg2
import pytest
from fastapi.testclient import TestClient
from psycopg2 import sql
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from twilio.request_validator import RequestValidator

from app.migration.app_dual_write import (
    assert_loopback_isolated_dsn,
    dual_write_webhook_log,
    ensure_shadow_schema,
    is_dual_write_enabled,
    reconcile_application_state,
    sqlalchemy_dsn,
)
from config import settings
from database import Base, get_db
from models import Client, Lead, Message, Session as SessionModel, WebhookLog

ROOT = Path(__file__).resolve().parents[1]
ADMIN_DSN = "postgresql://realestate:localpass@127.0.0.1:5432/postgres"
DRILL_DB = "v2_app_dual_write_test"
DRILL_DSN = f"postgresql://realestate:localpass@127.0.0.1:5432/{DRILL_DB}"


def _reset_db() -> None:
    assert_loopback_isolated_dsn(ADMIN_DSN)
    assert_loopback_isolated_dsn(DRILL_DSN)
    conn = psycopg2.connect(ADMIN_DSN)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (DRILL_DB,),
            )
            cur.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(DRILL_DB)
                )
            )
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(DRILL_DB)))
    finally:
        conn.close()


def _drop_db() -> None:
    conn = psycopg2.connect(ADMIN_DSN)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (DRILL_DB,),
            )
            cur.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(DRILL_DB)
                )
            )
    finally:
        conn.close()


@pytest.fixture()
def isolated_app_db():
    """Provision a disposable local Postgres DB for real app dual-write tests."""
    _reset_db()
    engine = create_engine(sqlalchemy_dsn(DRILL_DSN))
    Base.metadata.create_all(bind=engine)
    ensure_shadow_schema(engine)
    SessionFactory = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    with SessionFactory() as db:
        client = Client(
            id=1,
            company_name="Dual Write Drill Realty",
            email="dw-drill@local.test",
            hashed_password="not-a-real-password-hash",
            api_key="dw-drill-api-key",
            is_api_key_hashed=False,
            is_active=True,
            twilio_phone_number="+14155238886",
            twilio_auth_token="dw_test_twilio_auth_token_32bytes_min",
            twilio_account_sid="AC_dw_test_123",
        )
        db.add(client)
        db.commit()

    try:
        yield engine, SessionFactory
    finally:
        engine.dispose()
        _drop_db()


@pytest.mark.integration
def test_default_dual_write_flag_is_false_and_writes_v1_only(isolated_app_db, monkeypatch):
    """Scenario (a): V2_DUAL_WRITE=false performs V1-only writes (zero v2.* writes)."""
    engine, SessionFactory = isolated_app_db
    import main as main_mod
    from types import SimpleNamespace

    # Confirm default setting is strictly False
    assert settings.V2_DUAL_WRITE is False
    assert is_dual_write_enabled() is False

    monkeypatch.setattr(main_mod.settings, "TEST_MODE", True)

    async def _chat_noop(session_id, msg, db_sess, client_id=1, is_background=False):
        m = Message(session_id=session_id, client_id=client_id, role="user", content=msg or "hi")
        db_sess.add(m)
        db_sess.commit()
        return "ok"

    monkeypatch.setattr(main_mod, "_select_chat_fn", lambda: _chat_noop)

    with SessionFactory() as db:
        payload = main_mod.LeadIngestionPayload(
            session_id="dw_off_s1",
            source="api",
            message="hi",
            name="V1 Only Lead",
            phone="+919811111111",
            location="Baner",
            budget="75L",
            property_type="2BHK",
            intent="buy",
        )
        asyncio.run(main_mod.process_unified_lead(payload, db, client_id=1))
        lead = db.query(Lead).filter(Lead.session_id == "1_dw_off_s1").first()
        assert lead is not None
        main_mod.update_lead_stage(
            lead.id,
            main_mod.LeadStageUpdate(stage="Contacted"),
            current_client=SimpleNamespace(id=1),
            db=db,
        )
        wh = WebhookLog(message_sid="SM_OFF_001")
        db.add(wh)
        db.commit()
        res = dual_write_webhook_log(db, wh)
        assert res["status"] == "skipped"

    with engine.connect() as conn:
        v1_leads = conn.execute(text("SELECT count(*) FROM leads")).scalar()
        v2_sessions = conn.execute(text("SELECT count(*) FROM v2.sessions")).scalar()
        v2_leads = conn.execute(text("SELECT count(*) FROM v2.leads")).scalar()
        v2_msgs = conn.execute(text("SELECT count(*) FROM v2.messages")).scalar()
        v2_wh = conn.execute(text("SELECT count(*) FROM v2.webhook_logs")).scalar()
        assert v2_sessions == 0
        assert v2_leads == 0
        assert v2_msgs == 0
        assert v2_wh == 0
        assert v1_leads == 1
        print(
            f"\nAPP_DW_SCENARIO_A V2_DUAL_WRITE=false v1_leads={v1_leads} "
            f"v2_sessions={v2_sessions} v2_leads={v2_leads} v2_messages={v2_msgs} v2_webhook_logs={v2_wh}"
        )


@pytest.mark.integration
def test_dual_write_enabled_lead_create_and_update(isolated_app_db, monkeypatch):
    """Scenario (b): V2_DUAL_WRITE=true propagates real lead creation and updates."""
    engine, SessionFactory = isolated_app_db
    import main as main_mod
    from types import SimpleNamespace

    monkeypatch.setattr(settings, "V2_DUAL_WRITE", True)
    monkeypatch.setattr(main_mod.settings, "V2_DUAL_WRITE", True)
    monkeypatch.setattr(main_mod.settings, "TEST_MODE", True)

    async def _chat_echo(session_id, msg, db_sess, client_id=1, is_background=False):
        return "noted"

    monkeypatch.setattr(main_mod, "_select_chat_fn", lambda: _chat_echo)

    with SessionFactory() as db:
        payload = main_mod.LeadIngestionPayload(
            session_id="dw_on_s1",
            source="api",
            message="looking for 2bhk",
            name="Asha Kulkarni",
            phone="+919822222222",
            location="Baner",
            budget="85L",
            property_type="2BHK",
            intent="buy",
            whatsapp_opt_in=True,
        )
        asyncio.run(main_mod.process_unified_lead(payload, db, client_id=1))

        # Update via process_unified_lead AND update_lead_stage
        update_payload = main_mod.LeadIngestionPayload(
            session_id="dw_on_s1",
            source="api",
            message="updated budget",
            budget="95L",
        )
        asyncio.run(main_mod.process_unified_lead(update_payload, db, client_id=1))

        lead = db.query(Lead).filter(Lead.session_id == "1_dw_on_s1").first()
        assert lead is not None
        main_mod.update_lead_stage(
            lead.id,
            main_mod.LeadStageUpdate(stage="Contacted"),
            current_client=SimpleNamespace(id=1),
            db=db,
        )

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT name, budget, funnel_stage FROM v2.leads WHERE v1_lead_id = :id"),
            {"id": lead.id},
        ).mappings().first()
        assert row is not None
        assert row["name"] == "Asha Kulkarni"
        assert row["budget"] == "95L"
        assert row["funnel_stage"] == "Contacted"

    reconcile = reconcile_application_state(engine, client_id=1)
    assert reconcile["ok"] is True, reconcile
    print(
        f"\nAPP_DW_SCENARIO_B V2_DUAL_WRITE=true v1_lead_id={lead.id} "
        f"stage={row['funnel_stage']} budget={row['budget']} reconcile_ok={str(reconcile['ok']).lower()}"
    )


@pytest.mark.integration
def test_dual_write_enabled_messages_and_webhook_ingestion(isolated_app_db, monkeypatch):
    """Scenario (c): V2_DUAL_WRITE=true dual-writes messages and WebhookLog via /api/v1/whatsapp."""
    engine, SessionFactory = isolated_app_db
    import agent as agent_mod
    import main as main_mod

    monkeypatch.setattr(settings, "V2_DUAL_WRITE", True)
    monkeypatch.setattr(main_mod.settings, "V2_DUAL_WRITE", True)
    monkeypatch.setattr(main_mod.settings, "TEST_MODE", True)
    monkeypatch.setattr(main_mod, "SessionLocal", SessionFactory)
    monkeypatch.setattr(agent_mod.settings, "TEST_MODE", True)

    # Disable Redis locking & bus events cleanly inside isolated test
    class _NoopAsyncLock:
        async def acquire(self) -> bool:
            return True

        async def release(self) -> None:
            return None

    class _FakeRedis:
        def lock(self, *a, **k):
            return _NoopAsyncLock()

        async def set(self, *a, **k):
            return True

    monkeypatch.setattr(main_mod, "redis_client", _FakeRedis())
    # Route WA turn to agent.process_chat deterministic instant-reply ("hi")
    monkeypatch.setattr(main_mod, "_select_chat_fn", lambda: agent_mod.process_chat)

    def _override_db():
        with SessionFactory() as db:
            yield db

    main_mod.app.dependency_overrides[get_db] = _override_db
    try:
        form = {
            "MessageSid": "SM_APP_DW_WH_001",
            "From": "whatsapp:+919833333333",
            "To": "whatsapp:+14155238886",
            "Body": "hi",
            "AccountSid": "AC_dw_test_123",
        }
        sig = RequestValidator("dw_test_twilio_auth_token_32bytes_min").compute_signature(
            "https://testserver/api/v1/whatsapp", form
        )
        with TestClient(main_mod.app) as client:
            resp = client.post(
                "/api/v1/whatsapp",
                data=form,
                headers={"X-Twilio-Signature": sig, "X-Forwarded-Proto": "https"},
            )
            assert resp.status_code == 200
            assert "Hello!" in resp.text
    finally:
        main_mod.app.dependency_overrides.clear()

    with engine.connect() as conn:
        v1_wh = conn.execute(
            text("SELECT count(*) FROM webhook_logs WHERE message_sid = 'SM_APP_DW_WH_001'")
        ).scalar()
        v2_wh = conn.execute(
            text("SELECT count(*) FROM v2.webhook_logs WHERE message_sid = 'SM_APP_DW_WH_001'")
        ).scalar()
        v1_msgs = conn.execute(text("SELECT count(*) FROM messages")).scalar()
        v2_msgs = conn.execute(text("SELECT count(*) FROM v2.messages")).scalar()
        assert v1_wh == 1 and v2_wh == 1
        assert v1_msgs >= 2 and v2_msgs == v1_msgs

    reconcile = reconcile_application_state(engine, client_id=1)
    assert reconcile["ok"] is True, reconcile
    print(
        f"\nAPP_DW_SCENARIO_C V2_DUAL_WRITE=true webhook_sid=SM_APP_DW_WH_001 "
        f"v1_wh={v1_wh} v2_wh={v2_wh} v1_msgs={v1_msgs} v2_msgs={v2_msgs} "
        f"reconcile_ok={str(reconcile['ok']).lower()}"
    )


@pytest.mark.integration
def test_partial_failure_os_kill_restart_recovery_idempotent_and_reconcile(isolated_app_db):
    """Scenario (d): partial shadow failure -> OS kill -> second OS process recovery -> idempotent replay -> reconcile."""
    engine, _SessionFactory = isolated_app_db
    child_env = os.environ.copy()
    child_env["DATABASE_URL"] = DRILL_DSN
    child_env["PYTHONUNBUFFERED"] = "1"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "app.migration.app_dual_write",
            "--write-and-wait",
            "--dsn",
            DRILL_DSN,
            "--client-id",
            "1",
            "--session-id",
            "os_restart_s1",
            "--message",
            "Need 2BHK in Baner",
        ],
        cwd=str(ROOT),
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready_line = ""
        for line in iter(proc.stdout.readline, ""):
            if line.startswith("READY "):
                ready_line = line.strip()
                break
        assert ready_line.startswith("READY "), proc.stderr.read()
        killed_pid = int(ready_line.split("pid=")[1].split()[0])
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    # Verify V1 committed, v2.sessions committed, v2.leads missing, failure row persisted
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM leads")).scalar() == 1
        assert conn.execute(text("SELECT count(*) FROM v2.sessions")).scalar() == 1
        assert conn.execute(text("SELECT count(*) FROM v2.leads")).scalar() == 0
        fail_row = conn.execute(
            text("SELECT entity_type, missing, status FROM dual_write_failures")
        ).mappings().first()
        assert fail_row is not None
        assert fail_row["entity_type"] == "lead_aggregate"
        assert fail_row["missing"] == "leads"
        assert fail_row["status"] == "open"

    # Fresh OS process recovers and reconciles
    rec1 = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.migration.app_dual_write",
            "--recover",
            "--dsn",
            DRILL_DSN,
            "--client-id",
            "1",
        ],
        cwd=str(ROOT),
        env=child_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "RECOVERED " in rec1.stdout
    recovered_pid = int(rec1.stdout.split("pid=")[1].split()[0])
    assert recovered_pid != killed_pid
    assert "ok=true" in rec1.stdout

    # Idempotent replay: running recover again produces zero duplicates and stays resolved
    rec2 = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.migration.app_dual_write",
            "--recover",
            "--dsn",
            DRILL_DSN,
            "--client-id",
            "1",
        ],
        cwd=str(ROOT),
        env=child_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "count=0 ok=true" in rec2.stdout

    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM leads")).scalar() == 1
        assert conn.execute(text("SELECT count(*) FROM v2.leads")).scalar() == 1
        status = conn.execute(
            text("SELECT status FROM dual_write_failures LIMIT 1")
        ).scalar()
        assert status == "resolved"

    reconcile = reconcile_application_state(engine, client_id=1)
    assert reconcile["ok"] is True, reconcile
    print(
        f"\nAPP_DW_SCENARIO_D V2_DUAL_WRITE=true killed_pid={killed_pid} "
        f"recovered_pid={recovered_pid} pids_differ={str(recovered_pid != killed_pid).lower()} "
        f"failure_status={status} duplicate=false reconcile_ok={str(reconcile['ok']).lower()}"
    )
