"""Phase 5 onboarding (track A).

Throwaway database ``v2_track_a_onboarding`` on 127.0.0.1 only, dropped at the
end. This is not staging evidence and does not run as ``imperion_app``:

    staging_claim=false
    render_used=false
    live_database_used=false

No migration. ``alembic heads`` stays ``0002_rls_portfolio``. No HTTP route.
"""

from __future__ import annotations

import json
import os
import uuid
from urllib.parse import urlparse

import psycopg2
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.migration.dry_run import IsolationError, assert_isolated_dsn
from app.tenancy.models import (
    ONBOARDING_STATES,
    OnboardingStepLog,
    OnboardingWorkflow,
    Tenant,
    TenantMembership,
    TenantSecret,
    User,
)
from app.tenancy.onboarding import OnboardingError, advance, progress, start_onboarding

ADMIN_DSN = os.getenv(
    "TEST_ADMIN_DSN",
    "postgresql://realestate:localpass@127.0.0.1:5432/postgres",
)
TEST_DB = "v2_track_a_onboarding"
TEST_DSN = ADMIN_DSN.rsplit("/", 1)[0] + f"/{TEST_DB}"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
LOCAL_PROOF = "staging_claim=false render_used=false live_database_used=false"

PASSWORD = "correct-horse-battery-staple"
EMAIL = "onboarding-user@example.com"
WHATSAPP_SECRET = "wa-secret-plaintext-DO-NOT-LEAK"
CRM_SECRET = "crm-secret-plaintext-DO-NOT-LEAK"
EMAIL_SECRET = "email-secret-plaintext-DO-NOT-LEAK"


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
        pytest.fail(f"Track A onboarding tests refuse non-local host {host!r}")
    database = urlparse(TEST_DSN).path.lstrip("/")
    if database != TEST_DB or database in {"realestate_db", "postgres"}:
        pytest.fail(f"Track A onboarding tests refuse database {database!r}")
    live = os.getenv("LIVE_DATABASE_URL", "").strip()
    if live and live in {ADMIN_DSN.strip(), TEST_DSN.strip()}:
        pytest.fail("Track A onboarding tests refuse LIVE_DATABASE_URL")


def _alembic_config() -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DSN)
    return cfg


@pytest.fixture(scope="module")
def onboarding_db():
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


@pytest.fixture
def fernet_key(monkeypatch):
    key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("TENANT_SECRETS_KEY", key)
    return key


def _start(db, *, key="start-key", industry_key="real_estate"):
    return start_onboarding(db, idempotency_key=key, industry_key=industry_key)


def _walk_to(db, workflow, target, *, tag="walk", fernet_key=None):
    """Advance through states in order until ``workflow.state == target``."""
    if fernet_key is not None:
        os.environ["TENANT_SECRETS_KEY"] = fernet_key
    n = 0
    while workflow.state != target:
        n += 1
        if n > len(ONBOARDING_STATES) + 1:
            raise AssertionError("walk did not reach target")
        state = workflow.state
        kwargs: dict = {}
        if state == "user_and_role_creation":
            kwargs = {"email": f"user-{uuid.uuid4().hex}@example.com", "password": PASSWORD, "role": "client_admin"}
        elif state == "integrations":
            kwargs = {"kind": "whatsapp", "secret": WHATSAPP_SECRET}
        elif state == "industry_profile_assignment":
            kwargs = {"industry_key": workflow.industry_key, "industry_profile_version": 1}
        advance(workflow, state, f"{tag}-{n}-{uuid.uuid4()}", db=db, **kwargs)
    return workflow


def test_thirteen_states_in_order_no_extras() -> None:
    assert ONBOARDING_STATES == (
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
    ), _line("13 states in order, no extras")
    assert len(ONBOARDING_STATES) == 13, _line("exactly 13 states")


def test_start_creates_tenant_and_workflow_atomically_and_writes_first_log(onboarding_db) -> None:
    db = onboarding_db()
    try:
        wf = _start(db, key="k-start")
        assert wf.state == "agency_registration", _line("workflow starts in agency_registration")
        assert wf.tenant_id is not None, _line("onboarding_workflows.tenant_id is NOT NULL")
        assert db.query(Tenant).filter(Tenant.id == wf.tenant_id).count() == 1, _line("one tenant inserted")
        logs = db.query(OnboardingStepLog).filter(OnboardingStepLog.workflow_id == wf.id).all()
        assert len(logs) == 1 and logs[0].step == "agency_registration", _line("first step log written")
        assert logs[0].idempotency_key == "k-start", _line("first step log uses caller key")
    finally:
        db.close()


def test_idempotent_retry_tenant(onboarding_db) -> None:
    db = onboarding_db()
    try:
        key = "retry-tenant-key"
        before = db.query(Tenant).count()
        wf1 = _start(db, key=key)
        wf2 = _start(db, key=key)
        assert wf1.id == wf2.id, _line("retry returns same workflow")
        assert db.query(Tenant).count() == before + 1, _line("no second tenant on retry")
        assert db.query(OnboardingStepLog).filter(OnboardingStepLog.idempotency_key == key).count() == 1, _line("no second log")

        # tenant_provisioning confirms the existing row; inserts nothing.
        _walk_to(db, wf1, "tenant_provisioning", tag="tp")
        tenants_before = db.query(Tenant).count()
        advance(wf1, "tenant_provisioning", "tp-confirm", db=db)
        assert db.query(Tenant).count() == tenants_before, _line("tenant_provisioning inserts no second tenant")
    finally:
        db.close()


def test_idempotent_retry_user(onboarding_db) -> None:
    db = onboarding_db()
    try:
        wf = _start(db, key="retry-user-start")
        _walk_to(db, wf, "user_and_role_creation", tag="ur")
        users_before = db.query(User).count()
        memberships_before = db.query(TenantMembership).count()
        key = "retry-user-key"
        r1 = advance(wf, "user_and_role_creation", key, db=db, email=EMAIL, password=PASSWORD, role="client_admin")
        r2 = advance(wf, "user_and_role_creation", key, db=db, email=EMAIL, password=PASSWORD, role="client_admin")
        assert r1 == r2, _line("retry returns stored result")
        assert db.query(User).count() == users_before + 1, _line("one user inserted; retry inserts none")
        assert db.query(TenantMembership).count() == memberships_before + 1, _line("one membership inserted; retry inserts none")
        assert set(r1.keys()) == {"user_id"}, _line("step result stores user_id only")
        assert PASSWORD not in json.dumps(r1), _line("password not copied into result")
        user = db.query(User).filter(User.id == uuid.UUID(r1["user_id"])).one()
        assert user.hashed_password != PASSWORD and PASSWORD not in user.hashed_password, _line("password hashed on user row")
    finally:
        db.close()


def test_idempotent_retry_secret(onboarding_db, fernet_key) -> None:
    db = onboarding_db()
    try:
        wf = _start(db, key="retry-secret-start")
        _walk_to(db, wf, "integrations", tag="sec", fernet_key=fernet_key)
        key = "retry-secret-key"
        before = db.query(TenantSecret).count()
        r1 = advance(wf, "integrations", key, db=db, kind="whatsapp", secret=WHATSAPP_SECRET)
        r2 = advance(wf, "integrations", key, db=db, kind="whatsapp", secret=WHATSAPP_SECRET)
        assert r1 == r2, _line("retry returns stored result")
        rows = db.query(TenantSecret).filter(TenantSecret.tenant_id == wf.tenant_id, TenantSecret.kind == "whatsapp").all()
        assert db.query(TenantSecret).count() == before + 1, _line("no second secret row on retry")
        assert len(rows) == 1, _line("one whatsapp secret row")
        assert rows[0].ciphertext != WHATSAPP_SECRET, _line("Fernet ciphertext, not plaintext")
        assert WHATSAPP_SECRET not in rows[0].ciphertext, _line("plaintext not embedded in ciphertext")
        assert Fernet(fernet_key.encode("utf-8")).decrypt(rows[0].ciphertext.encode("utf-8")).decode("utf-8") == WHATSAPP_SECRET, _line(
            "ciphertext decrypts with TENANT_SECRETS_KEY"
        )
        assert WHATSAPP_SECRET not in json.dumps(r1), _line("secret not copied into result")
    finally:
        db.close()


def test_missing_tenant_secrets_key_raises_inserts_nothing_does_not_advance(onboarding_db, monkeypatch) -> None:
    db = onboarding_db()
    try:
        wf = _start(db, key="missing-key-start")
        _walk_to(db, wf, "integrations", tag="mk")
        state_before = wf.state
        secrets_before = db.query(TenantSecret).count()
        logs_before = db.query(OnboardingStepLog).count()
        monkeypatch.delenv("TENANT_SECRETS_KEY", raising=False)
        with pytest.raises(OnboardingError):
            advance(wf, "integrations", "mk-secret", db=db, kind="crm", secret="x")
        db.expire_all()
        assert wf.state == state_before == "integrations", _line("state does not advance")
        assert db.query(TenantSecret).count() == secrets_before, _line("no secret inserted")
        assert db.query(OnboardingStepLog).count() == logs_before, _line("no step log inserted")
    finally:
        db.close()


def test_skip_to_go_live_rejected(onboarding_db) -> None:
    db = onboarding_db()
    try:
        wf = _start(db, key="skip-start")
        state_before = wf.state
        tenants_before = db.query(Tenant).count()
        users_before = db.query(User).count()
        secrets_before = db.query(TenantSecret).count()
        logs_before = db.query(OnboardingStepLog).count()
        with pytest.raises(OnboardingError):
            advance(wf, "go_live", "skip-to-go-live", db=db)
        db.expire_all()
        assert wf.state == state_before, _line("state unchanged")
        assert db.query(Tenant).count() == tenants_before, _line("no tenant committed")
        assert db.query(User).count() == users_before, _line("no user committed")
        assert db.query(TenantSecret).count() == secrets_before, _line("no secret committed")
        assert db.query(OnboardingStepLog).count() == logs_before, _line("no log committed")
    finally:
        db.close()


def test_automated_testing_omits_callables_uses_db_store_and_booking_gate(onboarding_db, fernet_key, monkeypatch) -> None:
    """Step 4: omit profile_load_check + booking_gate_check.

    Throwaway DB after ``upgrade head``. No healthcare v1 row in
    ``industry_profiles`` -> profile_load False. His ``DbProfileStore`` is used;
    the file loader is NOT read. go_live stays blocked unless the log says all
    three passed. No Track B copy; symbols imported from ``app.industry``.
    """
    called = {"file_loader": False}

    def _forbidden(*args, **kwargs):  # pragma: no cover - must not be called
        called["file_loader"] = True
        raise AssertionError("file loader must not be read")

    monkeypatch.setattr("app.industry.profile_loader.load_profile", _forbidden, raising=False)
    monkeypatch.setattr("app.industry.profile_store.load_profile", _forbidden, raising=False)

    db = onboarding_db()
    try:
        wf = _start(db, key="s4-start")
        _walk_to(db, wf, "automated_testing", tag="s4", fernet_key=fernet_key)
        assert wf.state == "automated_testing", _line("reached automated_testing")

        result = advance(
            wf,
            "automated_testing",
            "s4-omitted",
            db=db,
            tenant_isolation_check=lambda: True,
            # profile_load_check omitted -> his DbProfileStore, healthcare v1
            # booking_gate_check omitted -> his assert_booking_allowed
        )
        assert set(result.keys()) == {"tenant_isolation", "profile_load", "booking_gate"}, _line("only three booleans")
        assert result["tenant_isolation"] is True, _line("tenant isolation check true")
        assert result["profile_load"] is False, _line("missing healthcare row does not pass")
        assert result["booking_gate"] is False, _line("booking gate not satisfied")
        assert called["file_loader"] is False, _line("file loader not read")
        assert wf.state == "automated_testing", _line("not advanced")
        slog = db.query(OnboardingStepLog).filter(OnboardingStepLog.idempotency_key == "s4-omitted").one()
        assert slog.status == "failed", _line("status failed")

        # go_live stays blocked unless the log says all three passed.
        with pytest.raises(OnboardingError):
            advance(wf, "go_live", "s4-go-live", db=db)
    finally:
        db.close()


def test_go_live_blocked_until_all_three_checks_pass(onboarding_db, fernet_key) -> None:
    db = onboarding_db()
    try:
        wf = _start(db, key="gate-start")
        _walk_to(db, wf, "automated_testing", tag="gate", fernet_key=fernet_key)
        assert wf.state == "automated_testing", _line("reached automated_testing")

        # go_live not reachable yet, and not current.
        with pytest.raises(OnboardingError):
            advance(wf, "go_live", "gate-early", db=db)

        # one check false -> status failed, no advance, later go_live refused.
        failed = advance(
            wf,
            "automated_testing",
            "gate-fail",
            db=db,
            tenant_isolation_check=lambda: True,
            profile_load_check=lambda: True,
            booking_gate_check=lambda: False,
        )
        assert failed == {"tenant_isolation": True, "profile_load": True, "booking_gate": False}, _line("only three booleans")
        assert set(failed.keys()) == {"tenant_isolation", "profile_load", "booking_gate"}, _line("only three keys")
        assert wf.state == "automated_testing", _line("failed automated_testing does not advance")
        flog = db.query(OnboardingStepLog).filter(OnboardingStepLog.idempotency_key == "gate-fail").one()
        assert flog.status == "failed", _line("failed status recorded")
        with pytest.raises(OnboardingError):
            advance(wf, "go_live", "gate-after-fail", db=db)

        # missing callable -> fail closed.
        closed = advance(
            wf,
            "automated_testing",
            "gate-missing-callable",
            db=db,
            tenant_isolation_check=lambda: True,
            profile_load_check=None,
            booking_gate_check=lambda: True,
        )
        assert closed["profile_load"] is False, _line("missing callable fails closed")
        assert wf.state == "automated_testing", _line("still not advanced")

        # all three true -> completed, advance; then go_live allowed.
        passed = advance(
            wf,
            "automated_testing",
            "gate-pass",
            db=db,
            tenant_isolation_check=lambda: True,
            profile_load_check=lambda: True,
            booking_gate_check=lambda: True,
        )
        assert passed == {"tenant_isolation": True, "profile_load": True, "booking_gate": True}, _line("all three true")
        assert wf.state == "technical_approval", _line("automated_testing advances")
        plog = db.query(OnboardingStepLog).filter(OnboardingStepLog.idempotency_key == "gate-pass").one()
        assert plog.status == "completed", _line("completed status recorded")

        advance(wf, "technical_approval", "gate-tech", db=db)
        assert wf.state == "go_live", _line("technical_approval advances to go_live")
        advance(wf, "go_live", "gate-live", db=db)
        assert wf.state == "handover", _line("go_live allowed when gate satisfied; handover")
    finally:
        db.close()


def test_horizon_dental_healthcare_v1(onboarding_db) -> None:
    db = onboarding_db()
    try:
        tenants_before = db.query(Tenant).count()
        wf = _start(db, key="horizon-dental", industry_key="healthcare")
        _walk_to(db, wf, "industry_profile_assignment", tag="hd")
        assert wf.state == "industry_profile_assignment", _line("reached industry_profile_assignment")

        # Horizon Dental (a dental practice) scripts industry_profile_assignment.
        advance(
            wf,
            "industry_profile_assignment",
            "horizon-dental-industry",
            db=db,
            industry_key="healthcare",
            industry_profile_version=1,
        )
        tenant = db.query(Tenant).filter(Tenant.id == wf.tenant_id).one()
        assert wf.industry_key == "healthcare", _line("workflow industry_key=healthcare")
        assert wf.industry_profile_version == 1, _line("workflow industry_profile_version=1")
        assert tenant.industry_key == "healthcare", _line("tenant industry_key=healthcare")
        assert tenant.industry_profile_version == 1, _line("tenant industry_profile_version=1")
        assert "dental" not in (wf.industry_key + tenant.industry_key), _line("no dental industry key")
        assert db.query(Tenant).count() == tenants_before + 1, _line("no second tenant inserted")
    finally:
        db.close()


def test_progress_redaction(onboarding_db, fernet_key) -> None:
    db = onboarding_db()
    try:
        wf = _start(db, key="progress-start")
        key = Fernet(fernet_key.encode("utf-8"))
        secrets = {"whatsapp": WHATSAPP_SECRET, "crm": CRM_SECRET, "email": EMAIL_SECRET}

        def _add_kind(kind: str, plaintext: str, configured: bool = True) -> None:
            db.add(
                TenantSecret(
                    tenant_id=wf.tenant_id,
                    kind=kind,
                    ciphertext=key.encrypt(plaintext.encode("utf-8")).decode("utf-8"),
                    configured=configured,
                )
            )

        # nothing configured yet
        db.commit()
        body = progress(wf, db=db)
        assert set(body.keys()) == {"workflow_id", "tenant_id", "state", "credentials_configured"}, _line("progress keys")
        assert body["credentials_configured"] is False, _line("no kinds -> false")

        # only two of three kinds -> still false; never reveal which kind is missing
        _add_kind("whatsapp", WHATSAPP_SECRET)
        _add_kind("crm", CRM_SECRET)
        db.commit()
        body = progress(wf, db=db)
        assert body["credentials_configured"] is False, _line("two kinds -> false")
        assert "kind" not in json.dumps(body), _line("does not reveal which kind is missing")

        # all three kinds with configured=true -> true; no secret material returned
        _add_kind("email", EMAIL_SECRET)
        db.commit()
        body = progress(wf, db=db)
        assert body["credentials_configured"] is True, _line("all three kinds configured -> true")
        dumped = json.dumps(body)
        for plaintext in secrets.values():
            assert plaintext not in dumped, _line("plaintext secret absent from progress body")
        assert "ciphertext" not in dumped, _line("no ciphertext returned")
        assert "result" not in dumped and "step" not in dumped, _line("no step result blobs returned")

        # a kind present but not configured does not count
        for row in db.query(TenantSecret).all():
            row.configured = False
        db.commit()
        assert progress(wf, db=db)["credentials_configured"] is False, _line("configured=false does not count")
    finally:
        db.close()
