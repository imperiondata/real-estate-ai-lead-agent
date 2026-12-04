"""Track A isolation helpers (Phase 4).

Throwaway database ``v2_track_a_isolation`` on 127.0.0.1 only. This is not
staging evidence and it does not run as ``imperion_app``:

    staging_claim=false
    render_used=false
    live_database_used=false
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from urllib.parse import urlparse

import psycopg2
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.migration.dry_run import IsolationError, assert_isolated_dsn
from app.tenancy.exports import export_object_key
from app.tenancy.models import Tenant, TenantWebhookEvent, WebhookDestination
from app.tenancy.redis_keys import tenant_key, tenant_scope_filter
from app.tenancy.webhooks import WebhookTenantError, resolve_webhook_tenant, webhook_public_view

ADMIN_DSN = os.getenv(
    "TEST_ADMIN_DSN",
    "postgresql://realestate:localpass@127.0.0.1:5432/postgres",
)
TEST_DB = "v2_track_a_isolation"
TEST_DSN = ADMIN_DSN.rsplit("/", 1)[0] + f"/{TEST_DB}"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
LOCAL_PROOF = "staging_claim=false render_used=false live_database_used=false"
PHONE = "919876543210"
TOKEN = "token-super-secret"
API_KEY = "api-key-super-secret"

AGENCY = uuid.UUID("aaaa1111-1111-1111-1111-111111111111")
TENANT_A = uuid.UUID("aaaa0000-0000-0000-0000-000000000011")
TENANT_B = uuid.UUID("bbbb0000-0000-0000-0000-000000000011")


def _line(detail: str) -> str:
    line = f"{detail} {LOCAL_PROOF}"
    print(line)
    return line


def _assert_local_only() -> None:
    try:
        assert_isolated_dsn(ADMIN_DSN, live_database_url=os.getenv("LIVE_DATABASE_URL"))
        assert_isolated_dsn(TEST_DSN, live_database_url=os.getenv("LIVE_DATABASE_URL"))
    except IsolationError as exc:
        pytest.fail(str(exc))
    host = (urlparse(ADMIN_DSN).hostname or "").lower()
    if host not in LOCAL_HOSTS:
        pytest.fail(f"Track A isolation tests refuse non-local host {host!r}")
    database = urlparse(TEST_DSN).path.lstrip("/")
    if database != TEST_DB or database in {"realestate_db", "postgres"}:
        pytest.fail(f"Track A isolation tests refuse database {database!r}")
    live = os.getenv("LIVE_DATABASE_URL", "").strip()
    if live and live in {ADMIN_DSN.strip(), TEST_DSN.strip()}:
        pytest.fail("Track A isolation tests refuse LIVE_DATABASE_URL")


def _alembic_config() -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DSN)
    return cfg


@pytest.fixture(scope="module")
def isolation_db():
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

    engine = create_engine(TEST_DSN)
    v1_models.Base.metadata.create_all(bind=engine)
    command.upgrade(_alembic_config(), "head")
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_factory()
    try:
        db.add_all(
            [
                Tenant(id=TENANT_A, industry_key="real_estate"),
                Tenant(id=TENANT_B, industry_key="healthcare"),
                WebhookDestination(phone_number_id="PN-A", tenant_id=TENANT_A),
            ]
        )
        db.commit()
    finally:
        db.close()
    try:
        yield session_factory
    finally:
        engine.dispose()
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


def test_tenant_key_requires_tenant_and_is_prefixed() -> None:
    key = tenant_key(TENANT_A, "memory", "lead", "42")
    assert key == f"tenant:{TENANT_A}:memory:lead:42", _line("tenant key shape")
    for empty in (None, "", "   "):
        with pytest.raises(ValueError):
            tenant_key(empty, "x")
    assert tenant_key(TENANT_A).startswith("tenant:"), _line("tenant key is prefixed")


def test_legacy_redis_lock_names_are_not_migrated() -> None:
    source = Path("main.py").read_text(encoding="utf-8")
    assert "session_lock:{scoped_session_id}" in source, _line(
        "legacy session_lock is unchanged, not migrated"
    )


def test_tenant_scope_filter_requires_tenant() -> None:
    assert tenant_scope_filter(TENANT_A, source="rag") == {
        "tenant_id": str(TENANT_A),
        "source": "rag",
    }, _line("tenant filter carries tenant_id")
    with pytest.raises(ValueError):
        tenant_scope_filter(None)


def test_export_object_key_is_tenant_scoped_and_rejects_traversal() -> None:
    job = uuid.uuid4()
    assert (
        export_object_key(TENANT_A, job) == f"exports/tenants/{TENANT_A}/{job}.csv"
    ), _line("export key shape")
    for bad in ("../../etc/passwd", "", None):
        with pytest.raises(ValueError):
            export_object_key(TENANT_A, bad)


def test_webhook_destination_wins_and_payload_tenant_is_ignored(isolation_db) -> None:
    db = isolation_db()
    try:
        event = resolve_webhook_tenant(
            db,
            phone_number_id="PN-A",
            verified_tenant_id=TENANT_B,
            payload={
                "tenant_id": str(TENANT_B),
                "phone": PHONE,
                "token": TOKEN,
                "api_key": API_KEY,
            },
        )
        assert event.tenant_id == TENANT_A, _line("destination map beats verified id and payload")
        stored = db.query(TenantWebhookEvent).filter(TenantWebhookEvent.id == event.id).one()
        assert stored.tenant_id == TENANT_A, _line("stored event tenant is the destination tenant")
    finally:
        db.close()


def test_webhook_without_a_source_fails_closed(isolation_db) -> None:
    db = isolation_db()
    try:
        before = db.query(TenantWebhookEvent).count()
        with pytest.raises(WebhookTenantError):
            resolve_webhook_tenant(
                db,
                payload={"tenant_id": str(TENANT_A), "phone": PHONE},
            )
        assert db.query(TenantWebhookEvent).count() == before, _line(
            "payload tenant alone inserts nothing"
        )
    finally:
        db.close()


def test_webhook_uses_verified_tenant_when_no_destination(isolation_db) -> None:
    db = isolation_db()
    try:
        event = resolve_webhook_tenant(
            db,
            phone_number_id="PN-UNKNOWN",
            verified_tenant_id=TENANT_B,
            payload={"tenant_id": str(TENANT_A)},
        )
        assert event.tenant_id == TENANT_B, _line(
            "verified API key tenant is used and payload tenant is ignored"
        )
    finally:
        db.close()


def test_webhook_log_redacts_token_api_key_and_full_phone(isolation_db) -> None:
    module_logger = logging.getLogger("app.tenancy.webhooks")
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture()
    previous_level = module_logger.level
    previous_disabled = module_logger.disabled
    module_logger.addHandler(handler)
    module_logger.setLevel(logging.INFO)
    # ``alembic/env.py`` calls ``fileConfig``, which disables loggers that
    # already exist at that point - including this module's logger, created at
    # import time. Re-enable just for this capture.
    module_logger.disabled = False
    db = isolation_db()
    try:
        event = resolve_webhook_tenant(
            db,
            phone_number_id="PN-A",
            payload={
                "tenant_id": str(TENANT_B),
                "phone": PHONE,
                "token": TOKEN,
                "api_key": API_KEY,
                "authorization": f"Bearer {TOKEN}",
            },
        )
        text = "\n".join(record.getMessage() for record in records)
        assert str(TENANT_A) in text, _line("log line carries tenant_id")
        assert TOKEN not in text, _line("log line has no raw token")
        assert API_KEY not in text, _line("log line has no raw API key")
        assert PHONE not in text, _line("log line has no full phone")
        assert "3210" in text, _line("log keeps a masked phone suffix")

        dumped = json.dumps(webhook_public_view(event))
        assert str(TENANT_A) in dumped, _line("public view carries tenant_id")
        assert TOKEN not in dumped, _line("public view has no raw token")
        assert API_KEY not in dumped, _line("public view has no raw API key")
        assert PHONE not in dumped, _line("public view has no full phone")
        assert "payload" not in dumped, _line("public view has no payload key")

        stored = db.query(TenantWebhookEvent).filter(TenantWebhookEvent.id == event.id).one()
        assert stored.payload["token"] == TOKEN, _line("stored row keeps raw body token")
        assert stored.payload["api_key"] == API_KEY, _line("stored row keeps raw body api_key")
        assert stored.payload["phone"] == PHONE, _line("stored row keeps raw body phone")
    finally:
        db.close()
        module_logger.removeHandler(handler)
        module_logger.setLevel(previous_level)
        module_logger.disabled = previous_disabled


def test_webhook_public_view_scrubs_external_id(isolation_db) -> None:
    db = isolation_db()
    try:
        event = resolve_webhook_tenant(
            db,
            phone_number_id="PN-A",
            external_id=TOKEN,
            payload={
                "phone": PHONE,
                "token": TOKEN,
            },
        )
        dumped = json.dumps(webhook_public_view(event))
        assert str(TENANT_A) in dumped, _line("public view carries tenant_id")
        assert TOKEN not in dumped, _line("public view external_id has no raw token")
        assert PHONE not in dumped, _line("public view has no full phone")
        view = json.loads(dumped)
        assert "external_id" in view, _line("public view keeps external_id key")
        assert view["external_id"] is None, _line("secret external_id scrubbed to null")

        event.external_id = "wamid.abc"
        view = webhook_public_view(event)
        assert view["external_id"] == "wamid.abc", _line("plain provider id returned unchanged")
    finally:
        db.close()
