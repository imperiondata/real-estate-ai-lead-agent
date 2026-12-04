"""Tenant-scoped Redis keys and filter helpers.

Legacy keys are not migrated. ``session_lock:{session_id}`` and the other keys
already written by ``main.py`` keep their current names. Do not claim every
Redis key is prefixed.

This module is not row-level security. It builds a key or a filter for new
memory, RAG, and graph helpers. It does not change the WhatsApp reply path.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

TENANT_PREFIX = "tenant:"


def tenant_key(tenant_id: uuid.UUID | str, *parts: str) -> str:
    """Return ``tenant:{tenant_id}:{parts}``.

    ``tenant_id`` is required. An empty value is not defaulted to tenant 1.
    """
    parsed = _required_tenant(tenant_id)
    segments = [str(parsed)]
    for part in parts:
        text = str(part).strip(":")
        if not text:
            raise ValueError("redis key part is empty; not defaulted")
        segments.append(text)
    return TENANT_PREFIX + ":".join(segments)


def tenant_scope_filter(tenant_id: uuid.UUID | str, **extra: Any) -> Mapping[str, Any]:
    """Return a filter dict that every new tenant-owned query must carry.

    Pass this to a new memory, RAG, or graph helper. Do not call it from
    ``WhatsAppAgent`` or from the existing knowledge-graph modules.
    """
    return {"tenant_id": str(_required_tenant(tenant_id)), **extra}


def _required_tenant(tenant_id: uuid.UUID | str | None) -> uuid.UUID:
    if tenant_id is None or not str(tenant_id).strip():
        raise ValueError("tenant_id is required; not defaulted")
    try:
        return uuid.UUID(str(tenant_id))
    except ValueError:
        raise ValueError("tenant_id must be a UUID") from None
