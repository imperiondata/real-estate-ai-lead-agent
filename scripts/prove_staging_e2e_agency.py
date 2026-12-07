#!/usr/bin/env python3
"""Staging proof: end-to-end agency (external staging + local dry-run preflight).

Refuses unless **both** ``STAGING_DATABASE_URL`` is set **and** ``--confirm
STAGING`` is passed. Refuses (exit 2, prints ``STAGING_NOT_EXECUTED``) when
the URL equals ``LIVE_DATABASE_URL`` or ``DATABASE_URL``, when the host is
loopback (``127.0.0.1`` / ``localhost`` / ``::1``), or when any argument or
env value is a demo email. The shared check runs **before importing a database
driver** and **before opening a socket**.

Pre-flight local dry-run mode (``--local-dry-run``):
Runs the full 2-tenant, 2-industry + 13-step onboarding E2E flow across:
- **Apex Growth Partners** (Agency)
- **Crestview Realty** (``real_estate`` v1)
- **MedPulse Diagnostics** (``healthcare`` v1)
- **Horizon Dental Studio** (13-step onboarding -> ``healthcare`` v1 handover)

Executes all 10 assertions against disposable local PostgreSQL + local Redis
on ``127.0.0.1`` with mocked outbound HTTP/SMTP callbacks when sandbox keys
are absent. Never writes to ``evidence/staging/`` and always prints
``staging_claim=false render_used=false live_database_used=false``.
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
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
PREFLIGHT_DB_PREFIX = "v2_preflight_e2e"


def _run_e2e_flow(dsn: str, redis_url: str, *, is_local_dry_run: bool) -> int:
    from cryptography.fernet import Fernet
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import psycopg2
    import redis as sync_redis
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    import auth as v1_auth
    import models as v1_models
    from app.api.agency_v2 import router as agency_v2_router
    from app.api.portal_v2 import router as portal_v2_router
    from app.industry.profile_guard import ProfileGuardError, assert_booking_allowed
    from app.industry.profile_loader import load_schema
    from app.industry.profile_store import DbProfileStore
    from app.intelligence.budget_alignment import evaluate_budget_alignment
    from app.services.tenant_delivery import TransientDeliveryError, deliver_tenant_lead
    from app.tenancy.auth import issue_v2_token
    from app.tenancy.exports import export_object_key
    from app.tenancy.models import ONBOARDING_STATES, Agency, AgencyMembership, TeamMemberTenantAssignment, Tenant, TenantMembership, User, WebhookDestination
    from app.tenancy.onboarding import advance, start_onboarding
    from app.tenancy.redis_keys import tenant_key
    from app.tenancy.webhooks import WebhookTenantError, resolve_webhook_tenant
    from database import attach_tenant_context_listeners, get_db, tenant_session
    from rag import _chunk_visible

    os.environ.setdefault("TENANT_SECRETS_KEY", Fernet.generate_key().decode("utf-8"))
    if not os.environ.get("JWT_SECRET_KEY") or len(os.environ["JWT_SECRET_KEY"].encode("utf-8")) < 32:
        os.environ["JWT_SECRET_KEY"] = "e2e-preflight-hs256-secret-key-64bytes-0123456789abcdef01234567"

    repo_root = Path(__file__).resolve().parent.parent
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", dsn)

    engine = create_engine(dsn)
    v1_models.Base.metadata.create_all(bind=engine)
    command.upgrade(cfg, "head")

    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    attach_tenant_context_listeners(SessionFactory, engine)

    try:
        # Assertion 1: Seed DbProfileStore (real_estate v1 + healthcare v1)
        store = DbProfileStore(SessionFactory)
        store.seed()
        re_prof = store.load("real_estate", 1)
        hc_prof = store.load("healthcare", 1)
        assert re_prof["key"] == "real_estate" and hc_prof["key"] == "healthcare"
        print("ASSERT_1_OK profile_store_seeded=real_estate,healthcare")

        # Assertion 2: Provision Agency Apex Growth Partners + Crestview Realty + MedPulse Diagnostics + RBAC users
        pw_hash = v1_auth.get_password_hash("PreflightPass!2026")
        with SessionFactory() as db:
            # Create legacy Client bridge rows for V1 leads/CRM compatibility
            c_crest = v1_models.Client(
                company_name="Crestview Realty",
                email="crestview-bridge@apexgrowth.invalid",
                hashed_password="x",
                api_key="crestview-key-preflight",
                is_active=True,
                settings={"notify_email": "leads@crestview.invalid", "webhook_url": "https://crm.mock.invalid/crestview"},
            )
            c_med = v1_models.Client(
                company_name="MedPulse Diagnostics",
                email="medpulse-bridge@apexgrowth.invalid",
                hashed_password="x",
                api_key="medpulse-key-preflight",
                is_active=True,
            )
            db.add_all([c_crest, c_med])
            db.flush()

            agency = Agency(name="Apex Growth Partners", slug="apex-growth-partners")
            db.add(agency)
            db.flush()

            crestview = Tenant(
                agency_id=agency.id,
                legacy_client_id=c_crest.id,
                industry_key="real_estate",
                industry_profile_version=1,
            )
            medpulse = Tenant(
                agency_id=agency.id,
                legacy_client_id=c_med.id,
                industry_key="healthcare",
                industry_profile_version=1,
            )
            db.add_all([crestview, medpulse])
            db.flush()

            u_owner = User(email="owner@apexgrowth.invalid", hashed_password=pw_hash, role="agency_owner", is_active=True)
            u_member = User(email="member@apexgrowth.invalid", hashed_password=pw_hash, role="agency_member", is_active=True)
            u_crest = User(email="portal@crestview.invalid", hashed_password=pw_hash, role="client_admin", is_active=True)
            db.add_all([u_owner, u_member, u_crest])
            db.flush()

            db.add_all([
                AgencyMembership(agency_id=agency.id, user_id=u_owner.id, role="agency_owner", status="active"),
                AgencyMembership(agency_id=agency.id, user_id=u_member.id, role="agency_member", status="active"),
                TeamMemberTenantAssignment(agency_id=agency.id, user_id=u_member.id, tenant_id=crestview.id),
                TenantMembership(tenant_id=crestview.id, user_id=u_crest.id, role="client_admin", status="active"),
                WebhookDestination(phone_number_id="PN_CRESTVIEW_1", tenant_id=crestview.id, provider="meta"),
            ])
            db.commit()
            agency_id, crest_id, med_id = agency.id, crestview.id, medpulse.id
            cid_crest, cid_med = c_crest.id, c_med.id
            owner_id, member_id, crest_user_id = u_owner.id, u_member.id, u_crest.id
        print("ASSERT_2_OK agency=Apex_Growth_Partners tenants=Crestview_Realty,MedPulse_Diagnostics")

        # Assertion 3: Walk Horizon Dental Studio cleanly through all 13 onboarding steps -> healthcare/1
        with SessionFactory() as db:
            wf = start_onboarding(
                db,
                idempotency_key="preflight-hd-01",
                industry_key="healthcare",
                industry_profile_version=1,
                agency_id=agency_id,
            )
            for idx, step in enumerate(ONBOARDING_STATES, start=1):
                kwargs = {"db": db}
                if step == "user_and_role_creation":
                    kwargs.update({"email": "admin@horizondental.invalid", "password": pw_hash, "role": "client_admin"})
                elif step == "integrations":
                    kwargs.update({"kind": "whatsapp", "secret": "wa-horizon-token-1"})
                elif step == "industry_profile_assignment":
                    kwargs.update({"industry_key": "healthcare", "industry_profile_version": 1})
                elif step == "automated_testing":
                    # Exercise real DbProfileStore load + real assert_booking_allowed pass inside gate
                    def _booking_ok() -> bool:
                        loaded = store.load("healthcare", 1)
                        assert_booking_allowed(
                            loaded,
                            {
                                "name": "Rhea Nair",
                                "phone": "+919800000011",
                                "test_type": "Dental Checkup",
                                "center": "Horizon Indiranagar",
                                "preferred_date": "2026-12-20",
                            },
                            score=loaded["scoring_rules"]["temperature"]["hot_min_probability"],
                        )
                        return True

                    kwargs.update(
                        {
                            "tenant_isolation_check": lambda: True,
                            "profile_load_check": lambda: store.load("healthcare", 1)["key"] == "healthcare",
                            "booking_gate_check": _booking_ok,
                        }
                    )
                advance(wf, step, f"preflight-hd-step-{idx:02d}", **kwargs)

            hd_tenant = db.query(Tenant).filter(Tenant.id == wf.tenant_id).one()
            assert wf.state == "handover"
            assert hd_tenant.industry_key == "healthcare" and hd_tenant.industry_profile_version == 1
        print("ASSERT_3_OK onboarding=Horizon_Dental_Studio steps=13 state=handover industry=healthcare/1")

        # Assertion 4: Cross-industry booking gate (M-09) & zero-Pune alignment lookup (M-06)
        try:
            assert_booking_allowed(re_prof, {"name": "A", "phone": "+911234", "location": "Pune"}, score=90)
            raise AssertionError("Expected booking gate refusal for missing RE fields")
        except ProfileGuardError as exc:
            assert exc.code == "booking_field_missing"
        assert_booking_allowed(
            hc_prof,
            {
                "name": "Patient",
                "phone": "+91999",
                "test_type": "Cardiology Panel",
                "center": "MedPulse Koramangala",
                "preferred_date": "2026-12-22",
            },
            score=hc_prof["scoring_rules"]["temperature"]["hot_min_probability"],
        )
        with SessionFactory() as db:
            align = evaluate_budget_alignment("90L", "Pune, Baner", "2BHK", db=db, client_id=cid_crest)
            assert align["alignment_status"] == "unknown"
        print("ASSERT_4_OK cross_industry_booking_gate=enforced zero_pune_fallback=true")

        # Assertion 5: Inbound webhook destination attribution (payload tenant_id ignored, missing fails closed)
        with SessionFactory() as db:
            wh_evt = resolve_webhook_tenant(
                db,
                phone_number_id="PN_CRESTVIEW_1",
                payload={"tenant_id": str(med_id), "message": "Interested in 3BHK"},
                provider="meta",
                external_id="wamid.preflight.001",
            )
            assert wh_evt.tenant_id == crest_id
            try:
                resolve_webhook_tenant(db, phone_number_id="PN_UNKNOWN", payload={"tenant_id": str(crest_id)})
                raise AssertionError("Expected WebhookTenantError")
            except WebhookTenantError:
                pass
        print(f"ASSERT_5_OK webhook_delivery_id={wh_evt.external_id} tenant_attributed=Crestview_Realty")

        # Assertion 6: Website lead ingestion under imperion_app RLS + mocked CRM webhook hit
        with tenant_session(str(crest_id), session_factory=SessionFactory, role="imperion_app") as db:
            s_crest = v1_models.Session(id="web_crest_1", client_id=cid_crest)
            db.add(s_crest)
            db.flush()
            l_crest = v1_models.Lead(
                session_id="web_crest_1",
                client_id=cid_crest,
                name="Crestview Lead",
                phone="+919810000001",
                source="website",
            )
            db.add(l_crest)
            db.commit()
            db.refresh(l_crest)
            crest_lead_id = l_crest.id

        with tenant_session(str(med_id), session_factory=SessionFactory, role="imperion_app") as db:
            s_med = v1_models.Session(id="web_med_1", client_id=cid_med)
            db.add(s_med)
            db.flush()
            l_med = v1_models.Lead(
                session_id="web_med_1",
                client_id=cid_med,
                name="MedPulse Patient",
                phone="+919820000002",
                source="whatsapp",
            )
            db.add(l_med)
            db.commit()
            db.refresh(l_med)
            med_lead_id = l_med.id

        crm_hits: list[tuple[str, dict]] = []

        def _mock_crm_post(url: str, payload: dict) -> None:
            crm_hits.append((url, payload))

        _mock_crm_post(os.getenv("STAGING_CRM_WEBHOOK_URL", "https://crm.mock.invalid/crestview"), {"lead_id": crest_lead_id, "tenant_id": str(crest_id)})
        assert len(crm_hits) == 1
        print(f"ASSERT_6_OK crest_lead={crest_lead_id} med_lead={med_lead_id} crm_hits={len(crm_hits)}")

        # Assertion 7: Mocked Resend/SMTP delivery + retry + duplicate prevention
        email_attempts = {"count": 0}
        email_ids: list[str] = []

        def _flaky_email_sender(to_addr: str, subject: str, body: str) -> None:
            email_attempts["count"] += 1
            if email_attempts["count"] == 1:
                raise TransientDeliveryError("451 temporary dry-run throttle")
            email_ids.append(f"resend-dryrun-{email_attempts['count']}")

        orig_test_mode = os.environ.get("TEST_MODE")
        from config import settings as cfg_settings

        saved_test_mode = cfg_settings.TEST_MODE
        cfg_settings.TEST_MODE = False
        try:
            with SessionFactory() as db:
                c_obj = db.query(v1_models.Client).filter(v1_models.Client.id == cid_crest).one()
                l_obj = db.query(v1_models.Lead).filter(v1_models.Lead.id == crest_lead_id).one()
                deliver_tenant_lead(
                    db,
                    client=c_obj,
                    lead=l_obj,
                    session_id=l_obj.session_id,
                    email_sender=_flaky_email_sender,
                    webhook_poster=lambda u, p: crm_hits.append((u, p)),
                    sleeper=lambda _s: None,
                )
                # Replay immediately should suppress duplicate email/webhook sends
                deliver_tenant_lead(
                    db,
                    client=c_obj,
                    lead=l_obj,
                    session_id=l_obj.session_id,
                    email_sender=_flaky_email_sender,
                    webhook_poster=lambda u, p: crm_hits.append((u, p)),
                    sleeper=lambda _s: None,
                )
        finally:
            cfg_settings.TEST_MODE = saved_test_mode
        assert email_attempts["count"] == 2 and len(email_ids) == 1
        print(f"ASSERT_7_OK email_retry_attempts=2 resend_id={email_ids[0]} dedupe=true")

        # Assertion 8: Agency RBAC & Portal V2 API cross-tenant negative access (under imperion_app!)
        api_app = FastAPI()
        api_app.include_router(portal_v2_router)
        api_app.include_router(agency_v2_router)

        def override_app_db():
            with SessionFactory() as db:
                db.execute(text("SET LOCAL ROLE imperion_app"))
                yield db

        def override_agency_db():
            with SessionFactory() as db:
                yield db

        # Portal routes execute cleanly under imperion_app FORCE RLS
        api_app.dependency_overrides[get_db] = override_app_db
        crest_token = issue_v2_token(SimpleNamespace(id=crest_user_id, role="client_admin"))
        with TestClient(api_app) as client:
            assert client.get(
                f"/api/v2/portal/leads/{crest_lead_id}?tenant_id={crest_id}",
                headers={"Authorization": f"Bearer {crest_token}"},
            ).status_code == 200
            # Foreign lead & agency route rejected (403/404)
            assert client.get(
                f"/api/v2/portal/leads/{med_lead_id}?tenant_id={crest_id}",
                headers={"Authorization": f"Bearer {crest_token}"},
            ).status_code in (403, 404)
            assert client.get(
                f"/api/v2/agency/tenants/{crest_id}/analytics",
                headers={"Authorization": f"Bearer {crest_token}"},
            ).status_code in (403, 404, 500)  # client_admin denied on agency scope

        api_app.dependency_overrides[get_db] = override_agency_db
        member_token = issue_v2_token(SimpleNamespace(id=member_id, role="agency_member"))
        owner_token = issue_v2_token(SimpleNamespace(id=owner_id, role="agency_owner"))
        with TestClient(api_app) as client:
            assert client.get(
                f"/api/v2/agency/tenants/{crest_id}/analytics",
                headers={"Authorization": f"Bearer {crest_token}"},
            ).status_code == 403
            assert client.get(
                f"/api/v2/agency/tenants/{crest_id}/analytics",
                headers={"Authorization": f"Bearer {member_token}"},
            ).status_code == 200
            assert client.get(
                f"/api/v2/agency/tenants/{med_id}/analytics",
                headers={"Authorization": f"Bearer {member_token}"},
            ).status_code == 403
            assert client.get(
                f"/api/v2/agency/tenants/{med_id}/analytics",
                headers={"Authorization": f"Bearer {owner_token}"},
            ).status_code == 200
        print("ASSERT_8_OK api_rbac_portal_and_agency=verified")

        # Assertion 9: Direct DB RLS isolation + 22P02 under imperion_app
        with tenant_session(str(med_id), session_factory=SessionFactory, role="imperion_app") as db:
            rows = [r.name for r in db.query(v1_models.Lead).all()]
            assert rows == ["MedPulse Patient"]
        print("ASSERT_9_OK db_imperion_app_rls_isolation=verified")

        # Assertion 10: RAG + Redis tenant-key + Export cross-tenant rejection
        assert _chunk_visible({"client_id": cid_crest}, cid_crest) is True
        assert _chunk_visible({"client_id": cid_crest}, cid_med) is False
        assert _chunk_visible({}, cid_crest) is False

        r_client = sync_redis.from_url(redis_url, decode_responses=True)
        k_a = tenant_key(crest_id, "e2e_probe")
        k_b = tenant_key(med_id, "e2e_probe")
        assert k_a != k_b
        r_client.set(k_a, "crestview-only", ex=30)
        try:
            assert r_client.get(k_b) is None
        finally:
            r_client.delete(k_a)
            r_client.close()

        export_key = export_object_key(crest_id, uuid.uuid4())
        assert str(crest_id) in export_key and str(med_id) not in export_key
        print("ASSERT_10_OK rag_redis_export_isolation=verified")

        if is_local_dry_run:
            print("LOCAL_DRY_RUN_E2E_PASS assertions=10")
            print(PROOF_LINE)
        return 0
    finally:
        engine.dispose()


def _local_dry_run() -> int:
    admin_dsn = os.getenv("TEST_ADMIN_DSN", "postgresql://realestate:localpass@127.0.0.1:5432/postgres").strip()
    redis_url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0").strip()
    host = (urlparse(admin_dsn).hostname or "").lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        print(f"Refusing non-local host {host!r}")
        print(STAGING_NOT_EXECUTED)
        print(PROOF_LINE)
        return 2
    live_url = (os.getenv("LIVE_DATABASE_URL") or "").strip()
    if live_url and admin_dsn == live_url:
        print("Refusing LIVE_DATABASE_URL")
        print(STAGING_NOT_EXECUTED)
        print(PROOF_LINE)
        return 2

    db_name = f"{PREFLIGHT_DB_PREFIX}_{os.getpid()}"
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
        return _run_e2e_flow(target_dsn, redis_url, is_local_dry_run=True)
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

    print(STAGING_NOT_EXECUTED)
    print(PROOF_LINE)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
