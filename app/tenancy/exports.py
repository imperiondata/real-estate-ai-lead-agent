"""Tenant-scoped export object keys.

The key is logical. It is not a filesystem path, and it is never opened by the
download route. Phase 3 still builds bytes in memory only after the ownership
check. Nothing is written under the repo or under ``evidence/staging/``.
"""

from __future__ import annotations

import uuid


def export_object_key(tenant_id: uuid.UUID | str, job_id: uuid.UUID | str) -> str:
    """Return ``exports/tenants/{tenant_id}/{job_id}.csv``.

    Both ids must be UUIDs. A ``../`` fragment cannot become an object key.
    """
    tenant = _uuid(tenant_id, "tenant_id")
    job = _uuid(job_id, "job_id")
    return f"exports/tenants/{tenant}/{job}.csv"


def _uuid(value: uuid.UUID | str | None, label: str) -> uuid.UUID:
    if value is None or not str(value).strip():
        raise ValueError(f"{label} is required")
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise ValueError(f"{label} must be a UUID") from None
