"""Resolve the active Industry Profile for a tenant.

The tenant binding lives in ``clients.settings["industry_profile"]``::

    {"key": "healthcare", "version": 1}

No database column is added. An absent or malformed binding resolves to
``real_estate/1``. A binding that names an unknown or unseeded profile raises;
it never silently falls back to the default, so a tenant cannot smuggle in a
profile the engine has not validated.

This module does not decide tenancy. The caller passes the authenticated
client row (or its settings dict); a client-supplied header is not proof.
"""

from __future__ import annotations

from typing import Any, Optional

from app.industry.profile_guard import (
    ProfileGuardError,
    validate_profile_document,
)
from app.industry.profile_loader import load_profile

SETTINGS_KEY = "industry_profile"
DEFAULT_KEY = "real_estate"
DEFAULT_VERSION = 1


def resolve_binding(client_or_settings: Any) -> tuple[str, int]:
    """Return ``(key, version)`` from a client row or a settings dict."""
    if client_or_settings is None:
        return DEFAULT_KEY, DEFAULT_VERSION
    if isinstance(client_or_settings, dict):
        settings = client_or_settings
    else:
        # A tenant row whose ``settings`` column is NULL has no binding.
        settings = getattr(client_or_settings, "settings", None)
    if settings is None:
        return DEFAULT_KEY, DEFAULT_VERSION
    if not isinstance(settings, dict):
        raise ProfileGuardError("profile_binding_invalid", "settings is not an object")

    binding = settings.get(SETTINGS_KEY)
    if binding is None:
        return DEFAULT_KEY, DEFAULT_VERSION
    if not isinstance(binding, dict):
        raise ProfileGuardError("profile_binding_invalid", "industry_profile is not an object")

    key = binding.get("key", DEFAULT_KEY)
    version = binding.get("version", DEFAULT_VERSION)
    if not isinstance(key, str) or not key:
        raise ProfileGuardError("profile_binding_invalid", f"key={key!r}")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ProfileGuardError("profile_binding_invalid", f"version={version!r}")
    return key, version


def postgres_store(db: Any) -> Optional[Any]:
    """A seeded ``DbProfileStore`` when ``db`` is PostgreSQL, else ``None``.

    SQLite and missing sessions keep the file loader. JSONB profile rows are
    not created on a non-Postgres bind. There is no Alembic revision; the
    table is created with ``checkfirst`` on the Postgres path only.
    """
    if db is None:
        return None
    get_bind = getattr(db, "get_bind", None)
    if not callable(get_bind):
        return None
    try:
        bind = get_bind()
    except Exception:
        return None
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect != "postgresql":
        return None
    from sqlalchemy.orm import sessionmaker

    from app.industry.profile_store import DbProfileStore

    store = DbProfileStore(sessionmaker(bind=bind))
    store.ensure_seeded()
    return store


def resolve_for_request(db: Any, client_or_settings: Any = None) -> dict:
    """Load the tenant profile from Postgres when that bind is available.

    A Postgres session does not fall back to the JSON file. A missing row or
    an unseeded key raises ``ProfileGuardError``.
    """
    return resolve_active_profile(client_or_settings, store=postgres_store(db))


def resolve_active_profile(
    client_or_settings: Any = None,
    *,
    store: Optional[Any] = None,
) -> dict:
    """Load and validate the active profile for a tenant.

    ``store`` is a ``DbProfileStore`` when the caller has a session; otherwise
    the published JSON example is used. Both paths run the same validator.
    """
    key, version = resolve_binding(client_or_settings)
    if store is not None:
        return store.load(key, version)
    return validate_profile_document(load_profile(key, version))


def booking_min_score(profile: dict) -> int:
    """The published booking floor. Not overridable by a tenant."""
    score = profile.get("booking_min_score")
    if score is None:
        return int(profile["scoring_rules"]["temperature"]["hot_min_probability"])
    return int(score)


def required_for_booking(profile: dict) -> list[str]:
    return list(profile["qualification_schema"]["required_for_booking"])
