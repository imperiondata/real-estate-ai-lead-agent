"""M-07: pipeline stages come from the tenant's Industry Profile.

The legacy ``FUNNEL_STAGES`` labels stay accepted so existing rows and backend
writes keep working. A stage that belongs to a different profile is rejected on
PATCH and resolves to ``None`` on read (the board's "Other" column).
"""

from __future__ import annotations

import pytest

from agent import FUNNEL_STAGES
from app.industry.pipeline_stages import (
    booked_stage_to_store,
    published_stage_values,
    resolve_stage,
    resolve_stage_key,
    stage_options,
)
from app.industry.profile_loader import load_profile
from main import LeadStageUpdate

REAL_ESTATE = load_profile("real_estate", 1)
HEALTHCARE = load_profile("healthcare", 1)


def test_stage_options_are_ordered_and_match_the_profile():
    options = stage_options(REAL_ESTATE)
    assert [o["key"] for o in options] == [
        "new",
        "contacted",
        "appointment_scheduled",
        "closed_won",
        "lost",
    ]
    assert [o["position"] for o in options] == [1, 2, 3, 4, 5]
    assert options[0]["label"] == "New"


def test_legacy_labels_are_stored_unchanged():
    for stage in FUNNEL_STAGES:
        assert resolve_stage(REAL_ESTATE, stage, legacy=FUNNEL_STAGES) == stage


def test_profile_keys_and_labels_are_accepted():
    assert resolve_stage(REAL_ESTATE, "appointment_scheduled", legacy=FUNNEL_STAGES) == (
        "appointment_scheduled"
    )
    assert resolve_stage(HEALTHCARE, "Intake", legacy=FUNNEL_STAGES) == "intake"
    assert resolve_stage(HEALTHCARE, "consult_booked", legacy=FUNNEL_STAGES) == (
        "consult_booked"
    )


def test_a_foreign_profile_stage_is_rejected():
    with pytest.raises(ValueError):
        resolve_stage(REAL_ESTATE, "intake", legacy=FUNNEL_STAGES)
    with pytest.raises(ValueError):
        resolve_stage(HEALTHCARE, "closed_won", legacy=FUNNEL_STAGES)
    with pytest.raises(ValueError):
        resolve_stage(REAL_ESTATE, "Human Handoff", legacy=FUNNEL_STAGES)
    for label in ("New", "Appointment Scheduled", "Closed Won"):
        with pytest.raises(ValueError):
            resolve_stage(HEALTHCARE, label, legacy=FUNNEL_STAGES)


def test_booked_stage_is_not_forced_onto_healthcare():
    assert booked_stage_to_store(REAL_ESTATE) == "Appointment Scheduled"
    assert booked_stage_to_store(HEALTHCARE) is None


def test_read_side_key_never_leaks_across_profiles():
    assert resolve_stage_key(REAL_ESTATE, "New") == "new"
    assert resolve_stage_key(HEALTHCARE, "intake") == "intake"
    assert resolve_stage_key(HEALTHCARE, "New") is None
    assert resolve_stage_key(REAL_ESTATE, "Closed Won") == "closed_won"
    assert resolve_stage_key(REAL_ESTATE, "") is None


def test_lead_stage_update_model_still_rejects_unknown_values():
    for stage in FUNNEL_STAGES:
        assert LeadStageUpdate(stage=stage).stage == stage
    assert LeadStageUpdate(stage="intake").stage == "intake"

    for bad in ("Human Handoff", "Qualified", "Site Visit Done", "random"):
        with pytest.raises(Exception):
            LeadStageUpdate(stage=bad)


def test_published_values_cover_every_example():
    values = published_stage_values()
    assert {"new", "New", "intake", "Intake", "enquiry"} <= values
    assert "Human Handoff" not in values


# --------------------------------------------------------------------------- #
# Route behaviour (Postgres + the seeded client)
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


def test_patch_and_list_use_the_tenant_profile():
    if not _db_ok():
        pytest.skip("Postgres not reachable")

    from fastapi import HTTPException

    from database import SessionLocal
    from main import get_leads, update_lead_stage
    from models import Client, Lead, Session
    from tests.conftest import ensure_test_client

    cid = ensure_test_client(1)
    with SessionLocal() as db:
        client_row = db.query(Client).filter(Client.id == cid).first()
        sid = "sess_v2_stage_route"
        db.query(Lead).filter(Lead.session_id == sid).delete()
        db.query(Session).filter(Session.id == sid).delete()
        db.add(Session(id=sid, client_id=cid, status="active"))
        lead = Lead(session_id=sid, client_id=cid, funnel_stage="New")
        db.add(lead)
        db.commit()

        try:
            with pytest.raises(HTTPException) as excinfo:
                update_lead_stage(
                    lead.id,
                    LeadStageUpdate(stage="intake"),
                    current_client=client_row,
                    db=db,
                )
            assert excinfo.value.status_code == 422

            result = update_lead_stage(
                lead.id,
                LeadStageUpdate(stage="Contacted"),
                current_client=client_row,
                db=db,
            )
            assert result["stage"] == "Contacted"

            listing = get_leads(current_client=client_row, db=db)
            assert listing["profile"] == {"key": "real_estate", "version": 1}
            assert [s["key"] for s in listing["stages"]][0] == "new"
            row = next(item for item in listing["leads"] if item["id"] == lead.id)
            assert row["funnel_stage_key"] == "contacted"
        finally:
            db.query(Lead).filter(Lead.session_id == sid).delete()
            db.query(Session).filter(Session.id == sid).delete()
            db.commit()
