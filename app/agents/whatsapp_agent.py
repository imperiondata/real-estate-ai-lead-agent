"""IREIOS 3.0 — Phase 5: WhatsApp Agent v3 + brochure/floorplan + lead scoring.

`WhatsAppAgent` is the v3 chat orchestrator. It reuses the proven qualification
pipeline in `agent.process_chat` (no behaviour regression) and layers on:

  * deterministic lead scoring (`score_lead`) — conversion probability,
    temperature, urgency, engagement, budget alignment.
  * brochure / floorplan tool handlers that produce rich outbound media-style
    messages and dispatch them through the AutomationEngine -> ExecutionEngine
    (so outbound delivery is observable / DLQ-protected).
  * intent routing so a "send brochure" / "show floor plan" request is served
    by the new tools instead of the generic pipeline.

The v3 path is selected by `FEATURE_WHATSAPP_V3` in `main.py`; legacy routes
still call `agent.process_chat` directly when the flag is off.

See plans/IREIOS_3.0_STEP_BY_STEP_EXPANSION.md (Phase 5) and
plans/IREIOS_3.0_EXPANSION_CHANGELOG.md.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import re
from typing import Optional, Set

from config import settings, use_tenant
from database import SessionLocal, set_tenant_context_for_client
from models import Lead, Message, Session
from sqlalchemy.orm import Session as DBSession

from app.automation_engine.engine import submit as ae_submit
from app.industry.profile_loader import (
    HOT_PATH,
    WARM_PATH,
    classify_temperature,
    load_profile,
    resolve_threshold,
)

logger = logging.getLogger("whatsapp_agent_v3")

# Keep fire-and-forget post-turn tasks alive until done (prod path).
_post_turn_tasks: Set[asyncio.Task] = set()

_PROP_TYPE_RE = re.compile(r"\b(1bhk|2bhk|3bhk|4bhk|villa|plot|studio|penthouse|flat|apartment)\b", re.I)
_AREA_RE = re.compile(r"\b(\d{3,5})\s*sq\s*(ft|feet)\b", re.I)

# Post-G3 Approach B: structured media URL for the current turn (TwiML path).
# ContextVar keeps concurrent requests isolated; per-session map avoids races when
# multiple turns finish under different tasks; module fallback covers tests that
# call process_chat via asyncio.run (new context copy).
_outbound_media_ctx: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "wa_outbound_media", default=None
)
_outbound_media_fallback: Optional[str] = None
_outbound_media_by_session: dict[str, str] = {}
_outbound_media_session_ctx: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "wa_outbound_media_session", default=None
)


def take_outbound_media_url(session_id: Optional[str] = None) -> Optional[str]:
    """Return and clear the media URL staged for this turn (if any)."""
    global _outbound_media_fallback
    sid = session_id or _outbound_media_session_ctx.get()
    if sid and sid in _outbound_media_by_session:
        return _outbound_media_by_session.pop(sid, None)
    url = _outbound_media_ctx.get()
    _outbound_media_ctx.set(None)
    if url is None:
        url = _outbound_media_fallback
    _outbound_media_fallback = None
    return url


def peek_outbound_media_url(session_id: Optional[str] = None) -> Optional[str]:
    """Read staged media URL without clearing (tests)."""
    sid = session_id or _outbound_media_session_ctx.get()
    if sid and sid in _outbound_media_by_session:
        return _outbound_media_by_session.get(sid)
    return _outbound_media_ctx.get() or _outbound_media_fallback


def _stage_outbound_media_url(url: Optional[str], session_id: Optional[str] = None) -> None:
    global _outbound_media_fallback
    val = url if url else None
    sid = session_id or _outbound_media_session_ctx.get()
    if sid:
        if val:
            _outbound_media_by_session[sid] = val
        else:
            _outbound_media_by_session.pop(sid, None)
    _outbound_media_ctx.set(val)
    _outbound_media_fallback = val


def resolve_tool_media_url(tool: str) -> Optional[str]:
    """Return public HTTPS media URL for brochure|floorplan, or None (text fallback).

    Approach B: Twilio fetches this URL and delivers a document bubble.
    Non-HTTPS values are rejected so broken local paths never reach Twilio.
    """
    raw = None
    if tool == "brochure":
        raw = (getattr(settings, "BROCHURE_MEDIA_URL", None) or "").strip()
    elif tool == "floorplan":
        raw = (getattr(settings, "FLOORPLAN_MEDIA_URL", None) or "").strip()
    if not raw:
        return None
    if not raw.lower().startswith("https://"):
        logger.warning("rejecting non-HTTPS media URL for tool=%s", tool)
        return None
    return raw


def detect_tool_intent(message: str) -> Optional[str]:
    """Return 'brochure' | 'floorplan' | None based on the user message."""
    m = (message or "").lower()
    if any(k in m for k in ("brochure", "send details", "property details", "more info", "share details")):
        return "brochure"
    if any(k in m for k in ("floor plan", "floorplan", "layout", "floor map", "plan")):
        return "floorplan"
    return None


def _fmt_budget(budget: Optional[str]) -> str:
    return budget or "as per your preference"


def generate_brochure(lead: Lead) -> str:
    """Deterministic brochure text derived from captured lead fields."""
    pt = lead.property_type or "property"
    loc = lead.location or "Pune"
    budget = _fmt_budget(lead.budget)
    name = lead.name or "there"
    return (
        f"Hi {name}, here is the brochure for {pt} options in {loc}.\n"
        f"• Property type: {pt}\n"
        f"• Location: {loc}\n"
        f"• Budget range: {budget}\n"
        f"• Highlights: ready possession, gated community, Vastu-compliant, "
        f"clubhouse & parking.\n"
        f"Reply 'floor plan' to see the layout, or share a visit date to book a site tour."
    )


def generate_floorplan(lead: Lead) -> str:
    """Deterministic floor-plan description derived from captured lead fields."""
    pt = lead.property_type or "2BHK"
    match = _PROP_TYPE_RE.search(pt) or _PROP_TYPE_RE.search(lead.intent or "")
    label = (match.group(1).upper() if match else "2BHK").upper()
    area = _AREA_RE.search(lead.budget or "") or _AREA_RE.search(lead.intent or "")
    sqft = area.group(1) if area else ("950" if "1bhk" in label.lower() else "1250" if "2bhk" in label.lower() else "1800")
    name = lead.name or "there"
    return (
        f"Hi {name}, here is the {label} floor plan (~{sqft} sq ft):\n"
        f"• Entrance lobby → living/dining\n"
        f"• {label} bedrooms with attached baths\n"
        f"• Modular kitchen + utility\n"
        f"• Balcony facing the greens\n"
        f"Want me to share the brochure or lock a site-visit date?"
    )


def _tenant_override(overrides: Optional[dict], path: str):
    if not overrides:
        return None
    if path in overrides:
        return overrides[path]
    return overrides.get(path.rsplit(".", 1)[-1])


def score_lead(
    lead: Lead,
    tenant_overrides: Optional[dict] = None,
    *,
    db=None,
    client_id: Optional[int] = None,
) -> dict:
    """Compute lead scores and persist them on the lead row.

    Profile-driven (no LLM) so it is fast and deterministic. The published
    ``real_estate`` v1 profile is the source of truth for the engagement cap,
    probability blend, hot/warm cuts, and the full-qualify / visit floors.

    Budget alignment reads the tenant catalog (``pricing_rules`` /
    ``inventory_units``) through ``db``. With no session or no matching row the
    status is ``unknown``; field presence alone never produces ``aligned``.
    """
    profile = load_profile("real_estate", 1)
    rules = profile["scoring_rules"]
    engagement_rules = rules["engagement"]
    probability_rules = rules["probability"]
    temperature_rules = rules["temperature"]

    core = [lead.name, lead.phone, lead.budget, lead.location, lead.property_type, lead.visit_date]
    filled = sum(1 for c in core if c)
    engagement = min(
        engagement_rules["cap"],
        filled * engagement_rules["points_per_field"]
        + (lead.whatsapp_opt_in and engagement_rules["opt_in_points"] or 0),
    )

    temp = (lead.lead_temperature or "cold").lower()
    weights = probability_rules["temperature_weights"]
    temp_weight = weights.get(temp, weights.get("cold", 15))
    prob = min(
        probability_rules["cap"],
        int(
            engagement * probability_rules["engagement_weight"]
            + temp_weight * probability_rules["temperature_weight"]
        ),
    )

    # The weighted blend caps below the hot threshold on its own. A present
    # floor is read from the loaded profile. A missing floor leaves the blend.
    qualify_floor = temperature_rules.get("full_qualify_floor")
    if all(core):
        # A missing floor leaves the blend. Do not also apply the visit floor.
        if qualify_floor is not None:
            prob = max(prob, qualify_floor)
    elif lead.visit_date:
        prob = max(
            prob,
            (temperature_rules.get("field_floors") or {}).get(
                "visit_date", temperature_rules["hot_min_probability"]
            ),
        )

    hot_min = resolve_threshold(
        profile, HOT_PATH, _tenant_override(tenant_overrides, HOT_PATH)
    )
    warm_min = resolve_threshold(
        profile, WARM_PATH, _tenant_override(tenant_overrides, WARM_PATH)
    )
    temperature = classify_temperature(prob, hot_min, warm_min)

    if lead.visit_date:
        urgency = "high"
    elif lead.budget and lead.location:
        urgency = "medium"
    else:
        urgency = "low"

    alignment = "unknown"
    if db is not None and lead.budget and lead.location and lead.property_type:
        from app.intelligence.budget_alignment import evaluate_budget_alignment

        owner = client_id if client_id is not None else getattr(lead, "client_id", None)
        try:
            result = evaluate_budget_alignment(
                budget_text=lead.budget,
                location=lead.location,
                property_type=lead.property_type,
                intent=getattr(lead, "intent", None) or "buy",
                db=db,
                client_id=owner,
            )
        except Exception as exc:  # never break scoring on a catalog error
            logger.warning("budget alignment lookup failed: %s", exc)
            result = {}
        status = result.get("alignment_status", "unknown")
        if status in ("excellent", "strong"):
            alignment = "aligned"
        elif status != "unknown":
            alignment = "mismatch"

    return {
        "engagement_score": engagement,
        "conversion_probability": prob,
        "lead_temperature": temperature,
        "urgency_level": urgency,
        "budget_alignment_status": alignment,
    }


class WhatsAppAgent:
    """v3 chat agent. Delegates qualification to the shared pipeline and adds
    brochure/floorplan tools + scoring + Neo4j graph context on the reply path."""

    def _upsert_lead_snapshot(self, lead: Optional[Lead], client_id: int) -> None:
        """Best-effort Neo4j Lead upsert from current ORM fields (never raises)."""
        if not lead or not getattr(lead, "id", None):
            return
        try:
            from app.knowledge_graph.neo4j_kg import knowledge_graph

            if not knowledge_graph.available:
                return
            knowledge_graph.upsert_lead(
                lead.id,
                client_id,
                {
                    k: v
                    for k, v in {
                        "name": lead.name,
                        "location": lead.location,
                        "property_type": lead.property_type,
                        "lead_temperature": lead.lead_temperature,
                        "intent": lead.intent,
                        "conversion_probability": getattr(
                            lead, "conversion_probability", None
                        ),
                    }.items()
                    if v is not None
                },
            )
        except Exception as e:  # noqa: BLE001
            logger.debug("graph upsert skipped: %s", e)

    def _graph_extra_context(self, lead: Optional[Lead], client_id: int) -> str:
        """BD-5: sync Neo4j context for the LLM (never raises). Prefer async wrapper."""
        if not lead or not getattr(lead, "id", None):
            return ""
        try:
            from app.clients.graph_client import format_graph_context_for_llm, graph_client

            # Ensure this lead exists in the graph so similarity queries can anchor.
            self._upsert_lead_snapshot(lead, client_id)

            ctx = graph_client.get_lead_context(lead.id, client_id)
            return format_graph_context_for_llm(ctx)
        except Exception as e:  # noqa: BLE001
            logger.debug("graph context skipped: %s", e)
            return ""

    async def _graph_extra_context_soft(self, lead: Optional[Lead], client_id: int) -> str:
        """BD-5 with hard budget so a slow Neo4j cannot burn the WA race window."""
        timeout = float(getattr(settings, "GRAPH_CONTEXT_TIMEOUT_SECONDS", 0.5))
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._graph_extra_context, lead, client_id),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            logger.debug(
                "graph context soft-timeout after %ss lead=%s",
                timeout,
                getattr(lead, "id", None),
            )
            return ""
        except Exception as e:  # noqa: BLE001
            logger.debug("graph context soft path skipped: %s", e)
            return ""

    async def _post_turn_side_effects(
        self,
        *,
        lead_id: int,
        client_id: int,
        session_id: str,
        user_message: str,
    ) -> None:
        """Score + negotiation Layer 2 + graph upsert + memory (own DB session).

        Runs off the TwiML critical path in production (fire-and-forget).
        Awaited when TEST_MODE so unit tests see scores immediately.
        """
        try:
            with use_tenant(f"Client_{client_id}"):
                with SessionLocal() as db:
                    set_tenant_context_for_client(db, client_id)
                    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.client_id == client_id).first()
                    if not lead:
                        return

                scores = score_lead(lead, db=db, client_id=client_id)
                for k, v in scores.items():
                    setattr(lead, k, v)
                db.commit()

                if scores.get("budget_alignment_status") and scores["budget_alignment_status"] not in (
                    "aligned",
                    "unknown",
                ):
                    if not lead.is_negotiating:
                        lead.is_negotiating = True
                        db.commit()

                from app.migration.app_dual_write import dual_write_lead_aggregate, is_dual_write_enabled

                if is_dual_write_enabled():
                    sess = db.query(Session).filter(Session.id == session_id).first()
                    dual_write_lead_aggregate(db, sess, lead)
                    try:
                        from app.events.negotiation import publish_negotiation_started

                        await publish_negotiation_started(
                            client_id=client_id,
                            lead_id=lead.id,
                            session_id=session_id,
                            trigger="budget_misaligned",
                            budget=lead.budget or "",
                            budget_alignment_status=scores["budget_alignment_status"],
                            source="whatsapp_agent_v3",
                        )
                    except Exception as e:  # noqa: BLE001
                        logger.debug("negotiation event publish skipped: %s", e)

                self._upsert_lead_snapshot(lead, client_id)

                try:
                    from app.memory.conversation_memory import conversation_memory

                    conversation_memory.extract_and_store(
                        db, lead=lead, client_id=client_id, user_message=user_message or ""
                    )
                except Exception as e:  # noqa: BLE001
                    logger.debug("memory auto-write skipped: %s", e)
        except Exception as e:  # noqa: BLE001
            logger.debug("post-turn side effects skipped: %s", e)

    def _schedule_post_turn(
        self,
        *,
        lead_id: int,
        client_id: int,
        session_id: str,
        user_message: str,
    ) -> asyncio.Task:
        task = asyncio.create_task(
            self._post_turn_side_effects(
                lead_id=lead_id,
                client_id=client_id,
                session_id=session_id,
                user_message=user_message,
            )
        )
        _post_turn_tasks.add(task)
        task.add_done_callback(_post_turn_tasks.discard)
        return task

    async def process_chat(
        self,
        session_id: str,
        user_message: str,
        db: DBSession,
        client_id: int = 1,
        is_background: bool = False,
        dispatch_via_ae: bool = False,
    ) -> str:
        # Shared qualification core (app.agents.qualification → agent.process_chat).
        from app.agents.qualification import process_chat as qualify_chat

        lead_pre = db.query(Lead).filter(Lead.session_id == session_id).first()
        extra = await self._graph_extra_context_soft(lead_pre, client_id)

        reply = await qualify_chat(
            session_id,
            user_message,
            db,
            client_id=client_id,
            is_background=is_background,
            extra_context=extra or None,
        )

        lead = db.query(Lead).filter(Lead.session_id == session_id).first()
        if not lead:
            return reply

        _outbound_media_session_ctx.set(session_id)
        # Clear any stale staged media from a prior turn for this session.
        _stage_outbound_media_url(None, session_id=session_id)

        final_reply = reply

        # v3 tool routing stays on critical path (changes the user-visible reply).
        # Do NOT also AE-send here on the Twilio webhook path (double-deliver).
        intent = detect_tool_intent(user_message)
        if intent and lead.whatsapp_opt_in:
            media_url = resolve_tool_media_url(intent)
            if media_url:
                name = lead.name or "there"
                pt = lead.property_type or "property"
                loc = lead.location or ""
                label = "floor plan" if intent == "floorplan" else intent
                tool_reply = f"Hi {name}, here is the {label} for {pt} in {loc}."
            else:
                tool_reply = generate_brochure(lead) if intent == "brochure" else generate_floorplan(lead)
            tool_msg = Message(session_id=session_id, client_id=client_id, role="assistant", content=tool_reply)
            db.add(tool_msg)
            db.commit()
            from app.migration.app_dual_write import dual_write_messages

            dual_write_messages(db, tool_msg)
            if dispatch_via_ae:
                await self._dispatch_outbound(session_id, client_id, lead, tool_reply, tool=intent, media_url=media_url)
                if media_url:
                    try:
                        from app.clients.event_bus_client import event_bus

                        if getattr(event_bus, "_running", False):
                            await event_bus.publish(
                                f"{intent}.sent",
                                f"Client_{client_id}",
                                str(lead.id),
                                {"lead_id": lead.id},
                                source="whatsapp_agent_v3",
                            )
                    except Exception as e:  # pragma: no cover
                        logger.debug("tool sent event publish skipped: %s", e)
            else:
                if media_url:
                    _stage_outbound_media_url(media_url, session_id=session_id)

                try:
                    from app.clients.event_bus_client import event_bus

                    if getattr(event_bus, "_running", False):
                        evt = f"{intent}.sent" if media_url else f"{intent}.generated"
                        await event_bus.publish(
                            evt,
                            f"Client_{client_id}",
                            str(lead.id),
                            {"lead_id": lead.id},
                            source="whatsapp_agent_v3",
                        )
                except Exception as e:  # pragma: no cover
                    logger.debug("tool event publish skipped: %s", e)
            final_reply = tool_reply

        # Score / negotiation / graph / memory — off critical path in prod.
        post_task = self._schedule_post_turn(
            lead_id=lead.id,
            client_id=client_id,
            session_id=session_id,
            user_message=user_message or "",
        )
        if getattr(settings, "TEST_MODE", False):
            await post_task

        return final_reply

    async def _dispatch_outbound(self, session_id, client_id, lead, text, tool="brochure", media_url=None):
        try:
            params = {
                "to": lead.phone or session_id.split("_")[-1],
                "body": text,
                "source": "whatsapp_agent_v3",
                "tool": tool,
            }
            if media_url:
                params["media_url"] = media_url
            await ae_submit(
                {
                    "action_type": "send_whatsapp",
                    "tenant_id": f"Client_{client_id}",
                    "entity_id": session_id,
                    "parameters": params,
                    "source": "whatsapp_agent_v3",
                }
            )
        except Exception as e:
            logger.warning(f"v3 outbound dispatch failed (queued best-effort): {e}")


whatsapp_agent_v3 = WhatsAppAgent()
