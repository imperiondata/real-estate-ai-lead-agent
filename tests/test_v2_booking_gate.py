"""M-09: the booking gate is code, not prompt text.

The published profile owns ``required_for_booking`` and ``booking_min_score``.
Real estate keeps its six-field gate; the healthcare fixture requires
``test_type`` / ``center`` / ``preferred_date`` and never ``visit_date``.
"""

from __future__ import annotations

import asyncio

import pytest

from agent import is_fully_qualified
from app.automation_engine.templates.visit_booking import build_visit_action
from app.industry.profile_guard import ProfileGuardError, assert_booking_allowed
from app.industry.profile_loader import load_profile
from models import Lead

REAL_ESTATE = load_profile("real_estate", 1)
HEALTHCARE = load_profile("healthcare", 1)

REAL_ESTATE_BOOKING = {
    "visit_date": "2026-08-01",
    "phone": "+919999999999",
    "name": "A",
    "location": "Wakad",
    "budget": "80L",
    "property_type": "2BHK",
}

HEALTHCARE_BOOKING = {
    "test_type": "MRI",
    "center": "Baner",
    "preferred_date": "2026-08-01",
    "name": "A",
    "phone": "+919999999999",
}


def test_real_estate_gate_requires_the_six_fields():
    assert_booking_allowed(REAL_ESTATE, dict(REAL_ESTATE_BOOKING), score=82)
    for missing in ("visit_date", "phone", "name", "location", "budget", "property_type"):
        fields = dict(REAL_ESTATE_BOOKING)
        fields.pop(missing)
        with pytest.raises(ProfileGuardError) as excinfo:
            assert_booking_allowed(REAL_ESTATE, fields, score=82)
        assert excinfo.value.code == "booking_field_missing"


def test_score_below_the_published_floor_is_blocked():
    with pytest.raises(ProfileGuardError) as excinfo:
        assert_booking_allowed(REAL_ESTATE, dict(REAL_ESTATE_BOOKING), score=81)
    assert excinfo.value.code == "booking_score_below_minimum"
    assert_booking_allowed(REAL_ESTATE, dict(REAL_ESTATE_BOOKING), score=82)


def test_healthcare_gate_uses_its_own_fields_not_visit_date():
    assert_booking_allowed(HEALTHCARE, dict(HEALTHCARE_BOOKING), score=76)
    for missing in ("test_type", "center", "preferred_date"):
        fields = dict(HEALTHCARE_BOOKING)
        fields.pop(missing)
        with pytest.raises(ProfileGuardError) as excinfo:
            assert_booking_allowed(HEALTHCARE, fields, score=76)
        assert excinfo.value.code == "booking_field_missing"

    # A real-estate visit_date cannot satisfy a healthcare booking.
    with pytest.raises(ProfileGuardError):
        assert_booking_allowed(
            HEALTHCARE, {"visit_date": "2026-08-01", "name": "A", "phone": "1"}, score=90
        )


def test_is_fully_qualified_is_unchanged_for_real_estate():
    lead = Lead(**{k: v for k, v in REAL_ESTATE_BOOKING.items()})
    assert is_fully_qualified(lead) is True
    lead.budget = None
    assert is_fully_qualified(lead) is False


def test_visit_template_requires_a_profile_and_score():
    with pytest.raises(ProfileGuardError):
        build_visit_action(
            tenant_id="Client_1", lead_id=1, visit_date="2026-08-01", lead_name="A"
        )
    with pytest.raises(ProfileGuardError):
        build_visit_action(
            tenant_id="Client_1",
            lead_id=1,
            visit_date="2026-08-01",
            lead_name="A",
            profile=REAL_ESTATE,
        )

    with pytest.raises(ProfileGuardError):
        build_visit_action(
            tenant_id="Client_1",
            lead_id=1,
            visit_date="2026-08-01",
            lead_name="A",
            profile=REAL_ESTATE,
            score=82,
            lead_fields={"phone": "+91", "location": "Wakad", "budget": "80L"},
        )

    request = build_visit_action(
        tenant_id="Client_1",
        lead_id=1,
        visit_date="2026-08-01",
        lead_name="A",
        lead_phone="+919999999999",
        property_type="2BHK",
        profile=REAL_ESTATE,
        score=82,
        lead_fields={"location": "Wakad", "budget": "80L"},
    )
    assert request["parameters"]["visit_date"] == "2026-08-01"


# --------------------------------------------------------------------------- #
# Submit sites: nothing reaches AE when the gate blocks
# --------------------------------------------------------------------------- #

def _db_ok() -> bool:
    try:
        import psycopg2  # noqa: F401
        from sqlalchemy import text
        from database import engine

        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def test_calendar_confirm_blocks_before_ae(monkeypatch):
    if not _db_ok():
        pytest.skip("Postgres not reachable")

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import calendar as cal_mod
    from auth import get_client_by_api_key
    from database import SessionLocal
    from models import Client, Lead, Session
    from tests.conftest import ensure_test_client

    cid = ensure_test_client(1)
    sid = "sess_v2_booking_gate"
    ae_calls = []

    async def fake_submit(action):
        ae_calls.append(action)
        return {"status": "success", "visit_id": "visit_test"}

    monkeypatch.setattr("app.automation_engine.engine.submit", fake_submit)

    app = FastAPI()
    app.include_router(cal_mod.router)
    fake_client = Client(
        id=cid, company_name="T", email="t@t.com", api_key="k", is_active=True
    )
    app.dependency_overrides[get_client_by_api_key] = lambda: fake_client

    with SessionLocal() as db:
        db.query(Lead).filter(Lead.session_id == sid).delete()
        db.query(Session).filter(Session.id == sid).delete()
        db.add(Session(id=sid, client_id=cid, status="active"))
        lead = Lead(
            session_id=sid,
            client_id=cid,
            name="Cal",
            phone="+91",
            location="Baner",
            conversion_probability=88,
        )
        db.add(lead)
        db.commit()
        lead_id = lead.id

    try:
        client = TestClient(app)
        body = {"lead_id": lead_id, "visit_date": "2026-08-05T11:00:00+05:30"}

        # Missing budget + property_type: blocked, nothing submitted.
        response = client.post("/api/v1/calendar/confirm", json=body)
        assert response.status_code == 422, response.text
        assert "booking_field_missing" in response.text
        assert ae_calls == []

        with SessionLocal() as db:
            lead = db.query(Lead).filter(Lead.id == lead_id).first()
            lead.budget = "80L"
            lead.property_type = "2BHK"
            lead.conversion_probability = 81
            db.commit()

        # Fields complete but the score is below the published floor.
        response = client.post("/api/v1/calendar/confirm", json=body)
        assert response.status_code == 422, response.text
        assert "booking_score_below_minimum" in response.text
        assert ae_calls == []

        with SessionLocal() as db:
            lead = db.query(Lead).filter(Lead.id == lead_id).first()
            lead.conversion_probability = 88
            db.commit()

        response = client.post("/api/v1/calendar/confirm", json=body)
        assert response.status_code == 200, response.text
        assert len(ae_calls) == 1
        assert ae_calls[0]["action_type"] == "schedule_visit"
    finally:
        with SessionLocal() as db:
            db.query(Lead).filter(Lead.session_id == sid).delete()
            db.query(Session).filter(Session.id == sid).delete()
            db.commit()


def test_sales_nba_booking_is_gated(monkeypatch):
    from app.agents import sales_agent as sa

    calls = []

    async def fake_submit(action):
        calls.append(action)
        return {"status": "success"}

    monkeypatch.setattr(sa, "ae_submit", fake_submit)

    unqualified = Lead(
        id=1,
        name="A",
        phone="+91",
        location="Wakad",
        visit_date="2026-08-01",
        conversion_probability=88,
    )
    asyncio.run(
        sa._nba_to_ae_action(
            unqualified, 1, {"action": "schedule_site_visit", "rationale": "x"}
        )
    )
    assert calls == []

    qualified = Lead(
        id=2,
        name="A",
        phone="+91",
        location="Wakad",
        budget="80L",
        property_type="2BHK",
        visit_date="2026-08-01",
        conversion_probability=88,
    )
    asyncio.run(
        sa._nba_to_ae_action(
            qualified, 1, {"action": "schedule_site_visit", "rationale": "x"}
        )
    )
    assert len(calls) == 1
    assert calls[0]["action_type"] == "schedule_visit"
