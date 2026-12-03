"""Expansion Phase 5 — WhatsApp Agent v3 + brochure/floorplan + scoring (Tasks 5.1–5.9).

Tracks Step 14 (Expansion Phase 5). Exercises lead scoring, tool intent
detection, brochure/floorplan generation, v3 dispatch, and the FEATURE
selector wiring.

See plans/IREIOS_3.0_EXPANSION_CHANGELOG.md (Phase 5 status).
"""
import asyncio

import pytest

from app.agents.whatsapp_agent import (
    WhatsAppAgent,
    detect_tool_intent,
    generate_brochure,
    generate_floorplan,
    score_lead,
)
from config import settings
from models import Lead, Message, PricingRule, Session

CATALOG_LOCATION = "Pune, Wakad"


def _make_lead(db, session_id="sess_wa_1", **kw):
    from tests.conftest import ensure_test_client

    cid = ensure_test_client(1)
    db.add(Session(id=session_id, client_id=cid, status="active"))
    lead = Lead(session_id=session_id, client_id=cid, **kw)
    db.add(lead)
    db.commit()
    return lead


def _clean_sid(db, sid):
    db.query(Message).filter(Message.session_id == sid).delete()
    db.query(Lead).filter(Lead.session_id == sid).delete()
    db.query(Session).filter(Session.id == sid).delete()
    db.commit()


def _seed_price(db, client_id, location, list_price):
    db.query(PricingRule).filter(
        PricingRule.client_id == client_id, PricingRule.location == location
    ).delete()
    db.add(
        PricingRule(
            client_id=client_id,
            location=location,
            bhk="2BHK",
            min_budget=list_price,
            max_budget=list_price,
            list_price=list_price,
        )
    )
    db.commit()


def _clean_catalog(db, client_id):
    db.query(PricingRule).filter(
        PricingRule.client_id == client_id,
        PricingRule.location.in_([CATALOG_LOCATION, "Pune, Kothrud"]),
    ).delete()
    db.commit()


def test_score_lead_hot_qualified():
    with __import__("database").SessionLocal() as db:
        _clean_sid(db, "sess_score_hot")
        lead = _make_lead(db, "sess_score_hot", name="A", phone="+919999999999",
                          budget="80L", location="Wakad", property_type="2BHK",
                          visit_date="2026-08-01", whatsapp_opt_in=True,
                          lead_temperature="hot")
        _seed_price(db, lead.client_id, CATALOG_LOCATION, 8_000_000)
        s = score_lead(lead, db=db, client_id=lead.client_id)
        assert s["lead_temperature"] == "hot"
        assert s["urgency_level"] == "high"
        assert s["budget_alignment_status"] == "aligned"
        assert s["engagement_score"] >= 90
        assert s["conversion_probability"] >= 70
        _clean_catalog(db, lead.client_id)
        _clean_sid(db, "sess_score_hot")


def test_score_lead_empty_catalog_returns_unknown():
    with __import__("database").SessionLocal() as db:
        _clean_sid(db, "sess_score_nocat")
        lead = _make_lead(db, "sess_score_nocat", name="C", phone="+919999999997",
                          budget="80L", location="Kothrud", property_type="2BHK",
                          whatsapp_opt_in=True, lead_temperature="hot")
        _clean_catalog(db, lead.client_id)
        s = score_lead(lead, db=db, client_id=lead.client_id)
        assert s["budget_alignment_status"] == "unknown"
        _clean_sid(db, "sess_score_nocat")


def test_score_lead_catalog_mismatch_is_not_aligned():
    with __import__("database").SessionLocal() as db:
        _clean_sid(db, "sess_score_mismatch")
        lead = _make_lead(db, "sess_score_mismatch", name="D", phone="+919999999996",
                          budget="40L", location="Wakad", property_type="2BHK",
                          whatsapp_opt_in=True, lead_temperature="warm")
        _seed_price(db, lead.client_id, CATALOG_LOCATION, 8_000_000)
        s = score_lead(lead, db=db, client_id=lead.client_id)
        assert s["budget_alignment_status"] == "mismatch"
        _clean_catalog(db, lead.client_id)
        _clean_sid(db, "sess_score_mismatch")


def test_score_lead_cold_incomplete():
    with __import__("database").SessionLocal() as db:
        _clean_sid(db, "sess_score_cold")
        lead = _make_lead(db, "sess_score_cold", lead_temperature="cold")
        s = score_lead(lead)
        assert s["lead_temperature"] == "cold"
        assert s["urgency_level"] == "low"
        assert s["budget_alignment_status"] == "unknown"
        assert s["conversion_probability"] < 70
        _clean_sid(db, "sess_score_cold")


def test_detect_tool_intent():
    assert detect_tool_intent("send me the brochure") == "brochure"
    assert detect_tool_intent("show floor plan please") == "floorplan"
    assert detect_tool_intent("i want to buy a flat in wakad") is None


def test_generate_brochure_and_floorplan():
    lead = Lead(name="Raj", location="Kharadi", property_type="3BHK", budget="1.2Cr")
    bro = generate_brochure(lead)
    assert "Kharadi" in bro and "3BHK" in bro and "brochure" in bro.lower()
    fp = generate_floorplan(lead)
    assert "3BHK" in fp and "sq ft" in fp


def test_v3_process_chat_scores_and_dispatches(monkeypatch):
    captured = {}

    async def fake_legacy(session_id, user_message, db, client_id=1, is_background=False, extra_context=None):
        db.add(Message(session_id=session_id, client_id=client_id, role="user", content=user_message))
        db.add(Message(session_id=session_id, client_id=client_id, role="assistant", content="ok"))
        db.commit()
        return "ok"

    import agent
    import app.agents.qualification as qual
    monkeypatch.setattr(agent, "process_chat", fake_legacy)
    monkeypatch.setattr(qual, "process_chat", fake_legacy)
    monkeypatch.setattr(settings, "FEATURE_WHATSAPP_V3", True)

    sid = "sess_wa_v3"
    with __import__("database").SessionLocal() as db:
        _make_lead(db, sid, name="Me", phone="+919999999999", whatsapp_opt_in=True,
                   property_type="2BHK", location="Wakad", budget="80L")
    try:
        async def run():
            agent_v3 = WhatsAppAgent()
            return await agent_v3.process_chat(sid, "send me the brochure",
                                               __import__("database").SessionLocal(), client_id=1)
        reply = asyncio.run(run())
        assert "brochure" in reply.lower()
        with __import__("database").SessionLocal() as db:
            lead = db.query(Lead).filter(Lead.session_id == sid).first()
            assert lead.conversion_probability >= 0
            msgs = db.query(Message).filter(Message.session_id == sid).all()
            assert any("brochure" in m.content.lower() for m in msgs)
    finally:
        with __import__("database").SessionLocal() as db:
            db.query(Message).filter(Message.session_id == sid).delete()
            db.query(Lead).filter(Lead.session_id == sid).delete()
            db.query(Session).filter(Session.id == sid).delete()
            db.commit()
