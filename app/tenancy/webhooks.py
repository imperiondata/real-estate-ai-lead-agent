"""Tenant resolution for webhook events.

The tenant comes only from ``webhook_destinations.phone_number_id`` or from an
already-verified API key. A ``tenant_id`` inside the provider payload is never
trusted. This module does not replace the Twilio handler in ``main.py``.

Logs carry ``tenant_id`` and go through ``app.utils.redaction``. Tokens and API
keys are stripped before logging, not just masked.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.tenancy.models import Tenant, TenantWebhookEvent, WebhookDestination
from app.utils.redaction import redact_payload

logger = logging.getLogger(__name__)

_SECRET_KEYS = ("token", "api_key", "apikey", "authorization", "secret", "password")


class WebhookTenantError(ValueError):
    """The event cannot be attributed to a tenant. Nothing is stored."""


def resolve_webhook_tenant(
    db: Session,
    *,
    phone_number_id: str | None = None,
    verified_tenant_id: uuid.UUID | str | None = None,
    payload: dict[str, Any] | None = None,
    provider: str = "meta",
    external_id: str | None = None,
) -> TenantWebhookEvent:
    """Store one tenant webhook event and return it.

    Destination mapping wins. When no destination row exists, the already
    verified tenant id is used. The payload's ``tenant_id`` is ignored in both
    cases. If neither source exists, raise ``WebhookTenantError`` and insert
    nothing.
    """
    body = payload if isinstance(payload, dict) else {}
    tenant_id = _destination_tenant(db, phone_number_id)
    if tenant_id is None and verified_tenant_id is not None:
        tenant_id = _existing_tenant(db, verified_tenant_id)
    if tenant_id is None:
        raise WebhookTenantError("webhook tenant cannot be resolved; payload tenant_id is not trusted")

    event = TenantWebhookEvent(
        tenant_id=tenant_id,
        provider=provider,
        external_id=external_id,
        payload=body,
    )
    db.add(event)
    db.commit()
    db.refresh(event)

    logger.info(
        json.dumps(
            {
                "event": "tenant_webhook_stored",
                "tenant_id": str(tenant_id),
                "provider": provider,
                "external_id": external_id,
                "payload": redact_payload(_strip_secrets(body)),
            },
            default=str,
        )
    )
    return event


def webhook_public_view(event: TenantWebhookEvent) -> dict[str, Any]:
    """Client-facing shape for a stored webhook event.

    Only ``id``, ``tenant_id``, ``provider``, and ``external_id``. The stored
    payload (which may contain secrets and PII) is never returned to a caller.
    """
    return {
        "id": str(event.id),
        "tenant_id": str(event.tenant_id),
        "provider": event.provider,
        "external_id": event.external_id,
    }


def _destination_tenant(db: Session, phone_number_id: str | None) -> uuid.UUID | None:
    if phone_number_id is None or not str(phone_number_id).strip():
        return None
    row = (
        db.query(WebhookDestination)
        .filter(WebhookDestination.phone_number_id == str(phone_number_id).strip())
        .one_or_none()
    )
    return row.tenant_id if row is not None else None


def _existing_tenant(db: Session, tenant_id: uuid.UUID | str) -> uuid.UUID:
    try:
        parsed = uuid.UUID(str(tenant_id))
    except ValueError:
        raise WebhookTenantError("verified tenant id must be a UUID") from None
    exists = db.query(Tenant.id).filter(Tenant.id == parsed).one_or_none()
    if exists is None:
        raise WebhookTenantError("verified tenant does not exist")
    return parsed


def _strip_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _strip_secrets(item)
            for key, item in value.items()
            if not any(term in str(key).lower() for term in _SECRET_KEYS)
        }
    if isinstance(value, list):
        return [_strip_secrets(item) for item in value]
    return value
