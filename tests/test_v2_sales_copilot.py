"""Sales Copilot reads through a same-origin route handler, not the backend.

The page used to fetch ``NEXT_PUBLIC_API_URL`` directly, which drops the
HttpOnly ``jwt`` cookie cross-origin, and rendered a hardcoded placeholder.
Both are gone. The route handler resolves the tenant from the authenticated
session server-side and forwards the cookie; it never accepts a tenant id from
the client.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "frontend" / "src" / "app" / "(command-center)" / "sales-copilot" / "page.tsx"
ROUTE = ROOT / "frontend" / "src" / "app" / "api" / "sales-copilot" / "[leadId]" / "route.ts"

PLACEHOLDERS = ("John Doe", "Tower B", "FinanceAgent")


def test_page_has_no_placeholder_and_no_direct_backend_call():
    page = PAGE.read_text(encoding="utf-8")
    for placeholder in PLACEHOLDERS:
        assert placeholder not in page, placeholder
    assert "NEXT_PUBLIC_API_URL" not in page
    assert "localhost:8000" not in page
    assert "/api/sales-copilot/" in page
    assert "QUALIFICATION_FIELDS" not in page
    assert "card_fields" in page
    assert "cardFields" in page
    # A bare score of 92 must not survive as a literal.
    assert "92" not in page


def test_route_handler_forwards_the_cookie_and_ignores_client_tenant():
    route = ROUTE.read_text(encoding="utf-8")
    assert "cookies()" in route
    assert "jwt" in route
    assert "Authorization" in route
    assert "/api/v1/leads" in route
    assert "/api/v1/events/leads/" in route
    assert "api_key" not in route
    # Tenant comes from the authenticated session, never a client header.
    assert "X-Active-Tenant" not in route
    assert "tenant_id" not in route
    assert "card_fields" in route
