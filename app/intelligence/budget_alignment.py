# app/intelligence/budget_alignment.py
"""Budget alignment from the tenant's own catalog.

The engine ships no market data. A price comes from the authenticated client's
``pricing_rules`` row (or an available ``inventory_units`` row when no rule
matches). When the catalog has no matching row the status is ``unknown``. It is
never inferred from field presence and never read from a bundled Pune table.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

RUPEES_PER_LAKH = 100_000

_BHK = re.compile(r"(\d+)\s*bhk", re.I)


# ==========================================
# PARSE USER BUDGET
# ==========================================

def parse_budget_to_lakhs(text):
    text = (text or "").lower()

    # FIX: Added 'k' and 'thousand' to handle rental budgets
    match = re.search(r'(\d+(?:\.\d+)?)\s*(cr|crore|l|lac|lakh|k|thousand)', text)

    if not match:
        return None

    value = float(match.group(1))
    unit = match.group(2)

    if unit in ["cr", "crore"]:
        return value * 100
    elif unit in ["k", "thousand"]:
        return value / 100  # Convert thousands to lakhs (e.g., 25k -> 0.25 Lakhs)

    return value


# ==========================================
# TENANT CATALOG PRICE
# ==========================================

def _normalise_bhk(property_type: Optional[str]) -> Optional[str]:
    if not property_type:
        return None
    match = _BHK.search(property_type)
    if match:
        return f"{int(match.group(1))}BHK"
    return property_type.strip() or None


def _location_terms(location: Optional[str]) -> list[str]:
    """Match the full location first, then each comma-separated part."""
    if not location:
        return []
    terms: list[str] = []
    for candidate in [location.strip(), *location.split(",")]:
        candidate = candidate.strip()
        if candidate and candidate not in terms:
            terms.append(candidate)
    return terms


def _matching_rows(db, model, client_id, terms, bhk, tenant_id, extra=None):
    """Return rows for the most specific location term that has any."""
    from sqlalchemy import or_

    for term in sorted(terms, key=len, reverse=True):
        query = db.query(model).filter(
            model.client_id == client_id,
            model.location.ilike(f"%{term}%"),
        )
        if bhk:
            query = query.filter(model.bhk == bhk)
        if tenant_id is not None and hasattr(model, "tenant_id"):
            query = query.filter(
                or_(model.tenant_id.is_(None), model.tenant_id == str(tenant_id))
            )
        if extra is not None:
            query = query.filter(extra)
        rows = query.all()
        if rows:
            return rows
    return []


def lookup_catalog_price(
    db,
    *,
    client_id: Optional[int],
    location: Optional[str],
    property_type: Optional[str],
    intent: str = "buy",
    tenant_id: Optional[str] = None,
) -> Optional[float]:
    """Return the tenant's catalog price in lakhs, or ``None`` when absent.

    ``intent`` is accepted for call-site stability. The catalog stores one
    price per row today, so it does not change the lookup.
    """
    if db is None or client_id is None:
        return None

    bhk = _normalise_bhk(property_type)
    terms = _location_terms(location)
    if not bhk or not terms:
        return None

    try:
        from models import InventoryUnit, PricingRule

        rows = _matching_rows(db, PricingRule, client_id, terms, bhk, tenant_id)
        prices = [row.list_price for row in rows if row.list_price]
        if not prices:
            rows = _matching_rows(
                db,
                InventoryUnit,
                client_id,
                terms,
                bhk,
                tenant_id,
                extra=InventoryUnit.status == "available",
            )
            prices = [row.list_price for row in rows if row.list_price]
    except SQLAlchemyError as exc:  # chat path must not crash on a catalog error
        logger.warning("catalog price lookup failed: %s", exc)
        return None

    if not prices:
        return None
    return round((sum(prices) / len(prices)) / RUPEES_PER_LAKH, 2)


# ==========================================
# BUDGET ALIGNMENT SCORING
# ==========================================

def evaluate_budget_alignment(
    budget_text,
    location,
    property_type,
    intent="buy",  # <-- Added intent keyword argument here
    *,
    db=None,
    client_id: Optional[int] = None,
    tenant_id: Optional[str] = None,
):
    user_budget = parse_budget_to_lakhs(budget_text or "")

    avg_price = lookup_catalog_price(
        db,
        client_id=client_id,
        location=location,
        property_type=property_type,
        intent=intent,
        tenant_id=tenant_id,
    )

    if not user_budget or not avg_price:
        return {
            "alignment_score": 50,
            "alignment_status": "unknown",
        }

    ratio = user_budget / avg_price

    alignment_score = 0

    alignment_status = "weak"

    # ==========================================
    # BASE ALIGNMENT
    # ==========================================

    if ratio >= 1.0:

        alignment_score = 92
        alignment_status = "excellent"

    elif ratio >= 0.85:

        alignment_score = 78
        alignment_status = "strong"

    elif ratio >= 0.65:

        alignment_score = 58
        alignment_status = "moderate"

    elif ratio >= 0.45:

        alignment_score = 35
        alignment_status = "weak"

    else:

        alignment_score = 12
        alignment_status = "very_low"

    # ==========================================
    # NORMALIZATION
    # ==========================================

    alignment_score = max(
        0,
        min(100, alignment_score)
    )

    return {

        "alignment_score":
            round(alignment_score),

        "alignment_status":
            alignment_status
    }
