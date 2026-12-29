"""Track A application RBAC (Phase 3).

Throwaway database ``v2_rbac_track_a`` on 127.0.0.1 only. This is not staging
evidence and it does not connect as ``imperion_app``:

    staging_claim=false
    render_used=false
    live_database_used=false

``SessionLocal`` is not pointed at the RLS role. These tests override ``get_db``
on a small FastAPI app. They do not enter ``main.app`` lifespan.
"""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from urllib.parse import urlparse

import jwt
import psycopg2
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import auth as v1_auth
from app.api.agency_v2 import router as agency_v2_router
from app.api.portal_v2 import EXPORT_MARKER, router as portal_v2_router
from app.migration.dry_run import IsolationError, assert_isolated_dsn
from app.tenancy.exports import export_object_key
from app.tenancy.models import ExportJob, TenantMembership
from database import get_db

ADMIN_DSN = os.getenv(
    "TEST_ADMIN_DSN",
    "postgresql://realestate:localpass@127.0.0.1:5432/postgres",
)
TEST_DB = "v2_rbac_track_a"
TEST_DSN = ADMIN_DSN.rsplit("/", 1)[0] + f"/{TEST_DB}"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
LOCAL_PROOF = "staging_claim=false render_used=false live_database_used=false"
PASSWORD = "local-rbac-password"

AGENCY_A = uuid.UUID("aaaa1111-aaaa-aaaa-aaaa-aaaaaaaaaaa1")
AGENCY_B = uuid.UUID("bbbb1111-bbbb-bbbb-bbbb-bbbbbbbbbbb1")
TENANT_A1 = uuid.UUID("aaaa0000-0000-0000-0000-000000000001")
TENANT_A2 = uuid.UUID("aaaa0000-0000-0000-0000-000000000002")
TENANT_B1 = uuid.UUID("bbbb0000-0000-0000-0000-000000000001")
TENANT_SOLO = uuid.UUID("cccc0000-0000-0000-0000-000000000001")
MISSING_TENANT = uuid.UUID("dddd0000-0000-0000-0000-000000000099")

PORTAL = uuid.UUID("11111111-1111-1111-1111-111111111111")
PORTAL_REVOKED = uuid.UUID("11111111-1111-1111-1111-111111111112")
OWNER = uuid.UUID("22222222-2222-2222-2222-222222222221")
OWNER_REVOKED = uuid.UUID("22222222-2222-2222-2222-222222222222")
OWNER_INVITED = uuid.UUID("22222222-2222-2222-2222-222222222223")
MEMBER = uuid.UUID("33333333-3333-3333-3333-333333333331")
UNASSIGNED = uuid.UUID("33333333-3333-3333-3333-333333333332")
INACTIVE = uuid.UUID("44444444-4444-4444-4444-444444444441")
EXPORT_ACTOR = uuid.UUID("55555555-5555-5555-5555-555555555551")
DOWNLOAD_ACTOR = uuid.UUID("55555555-5555-5555-5555-555555555552")

LEAD_B_NAME = "Lead B secret name"
LEAD_B_PHONE = "9000000002"
LEAD_A_NAME = "Lead A owned"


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
        pytest.fail(f"Track A RBAC tests refuse non-local host {host!r}")
    if "render.com" in host or host.startswith("dpg-"):
        pytest.fail(f"Track A RBAC tests refuse Render host {host!r}")
    database = urlparse(TEST_DSN).path.lstrip("/")
    if database != TEST_DB or database in {"realestate_db", "postgres"}:
        pytest.fail(f"Track A RBAC tests refuse database {database!r}")
    live = os.getenv("LIVE_DATABASE_URL", "").strip()
    if live and live in {ADMIN_DSN.strip(), TEST_DSN.strip()}:
        pytest.fail("Track A RBAC tests refuse LIVE_DATABASE_URL")


def _alembic_config() -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DSN)
    return cfg


def _seed(dsn: str) -> dict[str, int]:
    password_hash = v1_auth.get_password_hash(PASSWORD)
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO clients (company_name, email, hashed_password, api_key, is_api_key_hashed) VALUES "
                "('Client A', 'client-a@example.invalid', 'x', 'rbac-key-a', false), "
                "('Client B', 'client-b@example.invalid', 'x', 'rbac-key-b', false) "
                "RETURNING id, email"
            )
            clients = {email: client_id for client_id, email in cur.fetchall()}
            client_a = clients["client-a@example.invalid"]
            client_b = clients["client-b@example.invalid"]
            cur.execute(
                "INSERT INTO sessions (id, client_id) VALUES (%s, %s), (%s, %s)",
                (f"sess-{client_a}", client_a, f"sess-{client_b}", client_b),
            )
            cur.execute(
                "INSERT INTO leads (session_id, client_id, name, phone) VALUES "
                "(%s, %s, %s, '9000000001') RETURNING id",
                (f"sess-{client_a}", client_a, LEAD_A_NAME),
            )
            lead_a = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO leads (session_id, client_id, name, phone) VALUES "
                "(%s, %s, %s, %s) RETURNING id",
                (f"sess-{client_b}", client_b, LEAD_B_NAME, LEAD_B_PHONE),
            )
            lead_b = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO agencies (id, name, slug) VALUES (%s, 'Agency A', 'rbac-a'), (%s, 'Agency B', 'rbac-b')",
                (AGENCY_A, AGENCY_B),
            )
            cur.execute(
                "INSERT INTO tenants (id, agency_id, legacy_client_id, industry_key) VALUES "
                "(%s, %s, %s, 'real_estate'), "
                "(%s, %s, NULL, 'healthcare'), "
                "(%s, %s, %s, 'real_estate'), "
                "(%s, NULL, NULL, 'healthcare')",
                (TENANT_A1, AGENCY_A, client_a, TENANT_A2, AGENCY_A, TENANT_B1, AGENCY_B, client_b, TENANT_SOLO),
            )
            cur.execute(
                "INSERT INTO users (id, email, hashed_password, role, is_active) VALUES "
                "(%s, 'portal@example.invalid', %s, 'client_admin', true), "
                "(%s, 'portal-revoked@example.invalid', %s, 'client_admin', true), "
                "(%s, 'owner@example.invalid', %s, 'agency_owner', true), "
                "(%s, 'owner-revoked@example.invalid', %s, 'agency_owner', true), "
                "(%s, 'owner-invited@example.invalid', %s, 'agency_owner', true), "
                "(%s, 'member@example.invalid', %s, 'agency_member', true), "
                "(%s, 'unassigned@example.invalid', %s, 'agency_member', true), "
                "(%s, 'inactive@example.invalid', %s, 'client_user', false), "
                "(%s, 'export-actor@example.invalid', %s, 'agency_owner', true), "
                "(%s, 'download-actor@example.invalid', %s, 'client_admin', true)",
                (
                    PORTAL, password_hash,
                    PORTAL_REVOKED, password_hash,
                    OWNER, password_hash,
                    OWNER_REVOKED, password_hash,
                    OWNER_INVITED, password_hash,
                    MEMBER, password_hash,
                    UNASSIGNED, password_hash,
                    INACTIVE, password_hash,
                    EXPORT_ACTOR, password_hash,
                    DOWNLOAD_ACTOR, password_hash,
                ),
            )
            cur.execute(
                "INSERT INTO tenant_memberships (tenant_id, user_id, role, status) VALUES "
                "(%s, %s, 'client_admin', 'active'), "
                "(%s, %s, 'client_admin', 'active'), "
                "(%s, %s, 'client_admin', 'revoked'), "
                "(%s, %s, 'client_admin', 'active'), "
                "(%s, %s, 'client_admin', 'active')",
                (
                    TENANT_A1, PORTAL,
                    TENANT_A2, PORTAL,
                    TENANT_A1, PORTAL_REVOKED,
                    TENANT_A1, EXPORT_ACTOR,
                    TENANT_A1, DOWNLOAD_ACTOR,
                ),
            )
            cur.execute(
                "INSERT INTO agency_memberships (agency_id, user_id, role, status) VALUES "
                "(%s, %s, 'agency_owner', 'active'), "
                "(%s, %s, 'agency_owner', 'revoked'), "
                "(%s, %s, 'agency_owner', 'invited'), "
                "(%s, %s, 'agency_member', 'active'), "
                "(%s, %s, 'agency_member', 'active')",
                (
                    AGENCY_A, OWNER,
                    AGENCY_A, OWNER_REVOKED,
                    AGENCY_A, OWNER_INVITED,
                    AGENCY_A, MEMBER,
                    AGENCY_A, UNASSIGNED,
                ),
            )
            cur.execute(
                "INSERT INTO team_member_tenant_assignments (agency_id, user_id, tenant_id) "
                "VALUES (%s, %s, %s)",
                (AGENCY_A, MEMBER, TENANT_A1),
            )
        conn.commit()
        return {"lead_a": lead_a, "lead_b": lead_b}
    finally:
        conn.close()


@pytest.fixture(scope="module")
def rbac():
    """Create, migrate, seed, and drop ``v2_rbac_track_a``."""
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
    ids = _seed(TEST_DSN)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    app = FastAPI()
    app.include_router(portal_v2_router)
    app.include_router(agency_v2_router)

    def override_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    try:
        yield SimpleNamespace(client=client, sessions=session_factory, ids=ids)
    finally:
        client.close()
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


def _login(rbac, email: str, password: str = PASSWORD):
    response = rbac.client.post("/api/v2/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, _line(f"login {email}")
    return response.json()["access_token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _v1_token() -> str:
    return v1_auth.create_access_token({"sub": "1"})


def _job_count(rbac, tenant_id: uuid.UUID) -> int:
    db = rbac.sessions()
    try:
        return db.query(ExportJob).filter(ExportJob.tenant_id == tenant_id).count()
    finally:
        db.close()


def test_v2_routes_are_registered_without_starting_lifespan() -> None:
    import main

    # Included routers are nested on app.routes in this FastAPI version.
    # OpenAPI is the stable path list and does not start lifespan.
    paths = set((main.app.openapi() or {}).get("paths", {}))
    expected = {
        "/api/v2/auth/login",
        "/api/v2/portal/leads/{lead_id}",
        "/api/v2/portal/exports",
        "/api/v2/portal/exports/{job_id}/download",
        "/api/v2/agency/tenants/{tenant_id}/campaign-report",
        "/api/v2/agency/tenants/{tenant_id}/analytics",
    }
    assert expected <= paths, _line(f"missing v2 routes {expected - paths}")


def test_login_issues_v2_token_and_hides_why_it_failed(rbac) -> None:
    token = _login(rbac, "portal@example.invalid")
    payload = jwt.decode(token, v1_auth.SECRET_KEY, algorithms=[v1_auth.ALGORITHM])
    assert payload["v2"] is True, _line("v2 claim")
    assert payload["sub"] == str(PORTAL), _line("sub is the user uuid")
    assert payload["role"] == "client_admin", _line("role claim is informational")

    failures = [
        rbac.client.post("/api/v2/auth/login", json={"email": "missing@example.invalid", "password": PASSWORD}),
        rbac.client.post("/api/v2/auth/login", json={"email": "portal@example.invalid", "password": "wrong"}),
        rbac.client.post("/api/v2/auth/login", json={"email": "inactive@example.invalid", "password": PASSWORD}),
    ]
    details = [response.json()["detail"] for response in failures]
    assert [response.status_code for response in failures] == [401, 401, 401], _line("login failures are 401")
    assert details[0] == details[1] == details[2], _line("login failures share one detail")


def test_missing_and_v1_tokens_are_401_on_every_v2_route(rbac) -> None:
    lead_id = rbac.ids["lead_a"]
    calls = [
        ("get", f"/api/v2/portal/leads/{lead_id}", {"tenant_id": str(TENANT_A1)}, None),
        ("get", f"/api/v2/agency/tenants/{TENANT_A1}/campaign-report", None, None),
        ("post", "/api/v2/portal/exports", None, {"tenant_id": str(TENANT_A1)}),
        ("get", f"/api/v2/agency/tenants/{TENANT_A1}/analytics", None, None),
        ("get", f"/api/v2/portal/exports/{uuid.uuid4()}/download", None, None),
    ]
    v1 = _v1_token()
    for method, path, params, body in calls:
        kwargs = {"params": params}
        if body is not None:
            kwargs["json"] = body
        missing = getattr(rbac.client, method)(path, **kwargs)
        forged = getattr(rbac.client, method)(path, headers=_auth(v1), **kwargs)
        assert missing.status_code == 401, _line(f"missing token {method} {path}")
        assert forged.status_code == 401, _line(f"v1 token {method} {path}")


def test_portal_lead_happy_path_and_cross_tenant_denial(rbac) -> None:
    token = _login(rbac, "portal@example.invalid")
    headers = _auth(token)
    owned = rbac.client.get(
        f"/api/v2/portal/leads/{rbac.ids['lead_a']}",
        params={"tenant_id": str(TENANT_A1)},
        headers=headers,
    )
    assert owned.status_code == 200, _line("owned lead is readable")
    assert owned.json()["name"] == LEAD_A_NAME, _line("owned lead returns its name")
    assert LEAD_B_PHONE not in owned.text, _line("owned lead response has no other phone")

    stolen = rbac.client.get(
        f"/api/v2/portal/leads/{rbac.ids['lead_b']}",
        params={"tenant_id": str(TENANT_A1)},
        headers=headers,
    )
    assert stolen.status_code == 403, _line("other legacy client lead is 403")
    assert LEAD_B_NAME not in stolen.text, _line("403 body has no other lead name")
    assert LEAD_B_PHONE not in stolen.text, _line("403 body has no other lead phone")

    missing = rbac.client.get(
        "/api/v2/portal/leads/999999",
        params={"tenant_id": str(TENANT_A1)},
        headers=headers,
    )
    assert missing.status_code == 404, _line("missing lead is 404")

    null_legacy = rbac.client.get(
        f"/api/v2/portal/leads/{rbac.ids['lead_a']}",
        params={"tenant_id": str(TENANT_A2)},
        headers=headers,
    )
    assert null_legacy.status_code == 403, _line("null legacy_client_id cannot prove a lead")
    assert LEAD_A_NAME not in null_legacy.text, _line("null legacy denial returns no lead name")


def test_header_is_not_proof(rbac) -> None:
    token = _login(rbac, "portal@example.invalid")
    headers = _auth(token)
    alone = rbac.client.get(
        f"/api/v2/portal/leads/{rbac.ids['lead_a']}",
        headers={**headers, "X-Active-Tenant": str(TENANT_A1)},
    )
    assert alone.status_code == 400, _line("header alone is not accepted")

    forged = rbac.client.get(
        f"/api/v2/portal/leads/{rbac.ids['lead_a']}",
        params={"tenant_id": str(TENANT_A1)},
        headers={**headers, "X-Active-Tenant": str(TENANT_B1)},
    )
    assert forged.status_code == 403, _line("forged X-Active-Tenant is 403")
    assert LEAD_A_NAME not in forged.text, _line("forged header returns no lead")

    bad = rbac.client.get(
        f"/api/v2/portal/leads/{rbac.ids['lead_a']}",
        params={"tenant_id": "not-a-uuid"},
        headers=headers,
    )
    assert bad.status_code == 400, _line("bad query uuid is 400")


def test_revoked_portal_membership_is_403_even_if_users_role_says_admin(rbac) -> None:
    token = _login(rbac, "portal-revoked@example.invalid")
    response = rbac.client.get(
        f"/api/v2/portal/leads/{rbac.ids['lead_a']}",
        params={"tenant_id": str(TENANT_A1)},
        headers=_auth(token),
    )
    assert response.status_code == 403, _line("revoked tenant membership is 403")
    assert LEAD_A_NAME not in response.text, _line("revoked portal denial returns no lead")


def test_agency_owner_cannot_use_portal_export(rbac) -> None:
    before = _job_count(rbac, TENANT_A1)
    token = _login(rbac, "owner@example.invalid")
    response = rbac.client.post(
        "/api/v2/portal/exports",
        json={"tenant_id": str(TENANT_A1)},
        headers=_auth(token),
    )
    assert response.status_code == 403, _line("agency owner without tenant membership is 403")
    assert _job_count(rbac, TENANT_A1) == before, _line("denied export inserts no job")


def test_export_stores_membership_role_not_users_role(rbac) -> None:
    token = _login(rbac, "export-actor@example.invalid")
    response = rbac.client.post(
        "/api/v2/portal/exports",
        json={"tenant_id": str(TENANT_A1)},
        headers=_auth(token),
    )
    assert response.status_code == 200, _line("member export is accepted")
    payload = jwt.decode(token, v1_auth.SECRET_KEY, algorithms=[v1_auth.ALGORITHM])
    assert payload["role"] == "agency_owner", _line("users.role is not the stored actor role")
    db = rbac.sessions()
    try:
        job = db.query(ExportJob).filter(ExportJob.id == uuid.UUID(response.json()["job_id"])).one()
        assert job.actor_role == "client_admin", _line("actor_role comes from tenant_memberships")
        assert job.actor_user_id == EXPORT_ACTOR, _line("actor_user_id is the token user")
        assert job.tenant_id == TENANT_A1, _line("export tenant_id is the authorized tenant")
        assert job.object_key == export_object_key(TENANT_A1, job.id), _line(
            "object_key is tenant-scoped"
        )
    finally:
        db.close()

    other = rbac.client.post(
        "/api/v2/portal/exports",
        json={"tenant_id": str(TENANT_B1)},
        headers=_auth(token),
    )
    assert other.status_code == 403, _line("export for another tenant is 403")
    assert _job_count(rbac, TENANT_B1) == 0, _line("denied export inserts no row for tenant B")

    alias = rbac.client.post(
        "/api/v2/portal/exports",
        json={"tenantId": str(TENANT_A1)},
        headers={**_auth(token), "X-Active-Tenant": str(TENANT_A1)},
    )
    assert alias.status_code == 400, _line("tenantId alias and header alone are not accepted")


def test_download_rechecks_membership_and_does_not_trust_stored_role(rbac) -> None:
    token = _login(rbac, "download-actor@example.invalid")
    headers = _auth(token)
    created = rbac.client.post(
        "/api/v2/portal/exports",
        json={"tenant_id": str(TENANT_A1)},
        headers=headers,
    )
    assert created.status_code == 200, _line("enqueue download job")
    job_id = created.json()["job_id"]

    other = rbac.client.get(
        f"/api/v2/portal/exports/{job_id}/download",
        headers=_auth(_login(rbac, "portal@example.invalid")),
    )
    assert other.status_code == 403, _line("another member cannot download the actor job")
    assert EXPORT_MARKER not in other.text, _line("denied download has no file bytes")

    mismatch = rbac.client.get(
        f"/api/v2/portal/exports/{job_id}/download",
        params={"tenant_id": str(TENANT_B1)},
        headers=headers,
    )
    assert mismatch.status_code == 403, _line("download query tenant mismatch is 403")
    assert EXPORT_MARKER not in mismatch.text, _line("mismatch download has no file bytes")

    db = rbac.sessions()
    try:
        db.query(TenantMembership).filter(
            TenantMembership.user_id == DOWNLOAD_ACTOR,
            TenantMembership.tenant_id == TENANT_A1,
        ).update({"role": "client_user"})
        db.commit()
    finally:
        db.close()
    changed = rbac.client.get(f"/api/v2/portal/exports/{job_id}/download", headers=headers)
    assert changed.status_code == 403, _line("role mismatch against enqueue-time actor_role is 403")
    assert EXPORT_MARKER not in changed.text, _line("denied role mismatch has no file bytes")

    db = rbac.sessions()
    try:
        db.query(TenantMembership).filter(
            TenantMembership.user_id == DOWNLOAD_ACTOR,
            TenantMembership.tenant_id == TENANT_A1,
        ).update({"status": "revoked"})
        db.commit()
    finally:
        db.close()
    revoked = rbac.client.get(f"/api/v2/portal/exports/{job_id}/download", headers=headers)
    assert revoked.status_code == 403, _line("actor revoked after enqueue is 403")
    assert EXPORT_MARKER not in revoked.text, _line("revoked download has no file bytes")


def test_agency_routes_follow_membership_and_assignment(rbac) -> None:
    owner = _auth(_login(rbac, "owner@example.invalid"))
    report = rbac.client.get(f"/api/v2/agency/tenants/{TENANT_A1}/campaign-report", headers=owner)
    analytics = rbac.client.get(f"/api/v2/agency/tenants/{TENANT_A1}/analytics", headers=owner)
    assert report.status_code == 200, _line("owner campaign report")
    assert analytics.status_code == 200, _line("owner analytics")
    assert report.json()["tenant_id"] == str(TENANT_A1), _line("report returns the authorized tenant")
    assert analytics.json()["analytics"] == "ok", _line("analytics happy path")

    second = rbac.client.get(f"/api/v2/agency/tenants/{TENANT_A2}/analytics", headers=owner)
    assert second.status_code == 200, _line("owner sees the other tenant in the same agency")

    other = rbac.client.get(f"/api/v2/agency/tenants/{TENANT_B1}/campaign-report", headers=owner)
    assert other.status_code == 403, _line("other agency tenant is 403")
    assert str(TENANT_B1) not in other.text, _line("other tenant id is not echoed")

    solo = rbac.client.get(f"/api/v2/agency/tenants/{TENANT_SOLO}/analytics", headers=owner)
    assert solo.status_code == 403, _line("standalone tenant is not in an agency portfolio")

    missing = rbac.client.get(f"/api/v2/agency/tenants/{MISSING_TENANT}/analytics", headers=owner)
    assert missing.status_code == 404, _line("missing tenant is 404")

    bad = rbac.client.get("/api/v2/agency/tenants/not-a-uuid/campaign-report", headers=owner)
    assert bad.status_code == 400, _line("bad path uuid is 400")

    forged = rbac.client.get(
        f"/api/v2/agency/tenants/{TENANT_A1}/campaign-report",
        headers={**owner, "X-Active-Tenant": str(TENANT_B1)},
    )
    assert forged.status_code == 403, _line("forged header on an agency route is 403")

    member = _auth(_login(rbac, "member@example.invalid"))
    assigned = rbac.client.get(f"/api/v2/agency/tenants/{TENANT_A1}/analytics", headers=member)
    unassigned = rbac.client.get(f"/api/v2/agency/tenants/{TENANT_A2}/campaign-report", headers=member)
    assert assigned.status_code == 200, _line("assigned member can read analytics")
    assert unassigned.status_code == 403, _line("member with no assignment is 403")

    revoked = _auth(_login(rbac, "owner-revoked@example.invalid"))
    invited = _auth(_login(rbac, "owner-invited@example.invalid"))
    assert rbac.client.get(
        f"/api/v2/agency/tenants/{TENANT_A1}/campaign-report", headers=revoked
    ).status_code == 403, _line("revoked owner is 403 even if users.role says owner")
    assert rbac.client.get(
        f"/api/v2/agency/tenants/{TENANT_A1}/analytics", headers=invited
    ).status_code == 403, _line("invited owner is 403")
