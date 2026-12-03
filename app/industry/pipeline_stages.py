"""Pipeline stages resolved from a tenant's Industry Profile.

``agent.FUNNEL_STAGES`` stays the V1 write vocabulary: the backend keeps
auto-setting those five labels and existing rows keep their value. This module
maps a stored value (legacy label, profile label, or profile key) onto the
profile's canonical stage key so the dashboard can render a per-industry board
without a second copy of the list.

A stage that belongs to a different profile resolves to ``None``; the board puts
it in its "Other" column instead of leaking it into a column of this industry.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Iterable, Optional


def _ordered(profile: dict) -> list[dict]:
    return sorted(profile["pipeline_stages"], key=lambda stage: stage["position"])


def stage_keys(profile: dict) -> list[str]:
    return [stage["key"] for stage in _ordered(profile)]


def stage_labels(profile: dict) -> dict[str, str]:
    return {stage["key"]: stage["label"] for stage in _ordered(profile)}


def stage_options(profile: dict) -> list[dict]:
    """The board's column contract: ordered ``{key, label, position}``."""
    return [
        {"key": stage["key"], "label": stage["label"], "position": stage["position"]}
        for stage in _ordered(profile)
    ]


@lru_cache(maxsize=1)
def default_profile() -> dict:
    """The published default profile, for callers without a tenant row."""
    from app.industry.profile_loader import load_profile

    return load_profile("real_estate", 1)


@lru_cache(maxsize=8)
def _lookup(profile_key: str, version: int) -> dict[str, str]:
    from app.industry.profile_loader import load_profile

    profile = load_profile(profile_key, version)
    lookup: dict[str, str] = {}
    for stage in _ordered(profile):
        lookup[stage["key"].lower()] = stage["key"]
        lookup[stage["label"].lower()] = stage["key"]
    return lookup


def resolve_stage_key(profile: dict, value: Any) -> Optional[str]:
    """Canonical key for a profile key, profile label, or legacy label."""
    if not isinstance(value, str) or not value.strip():
        return None
    lookup = _lookup(profile["key"], int(profile["version"]))
    return lookup.get(value.strip().lower())


def resolve_stage(profile: dict, value: Any, *, legacy: Iterable[str] = ()) -> str:
    """Return the value to persist, or raise ``ValueError``.

    A legacy label is stored unchanged only when it maps to a key in *this*
    profile. A real-estate label such as ``New`` is therefore rejected for
    healthcare. A profile key or label is stored as the profile key.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("stage must be a non-empty string")
    candidate = value.strip()
    key = resolve_stage_key(profile, candidate)
    if key is None:
        raise ValueError(
            f"Invalid stage '{candidate}' for industry profile "
            f"{profile.get('key')}/{profile.get('version')}"
        )
    if candidate in set(legacy):
        return candidate
    return key


def booked_stage_to_store(profile: dict) -> Optional[str]:
    """Real-estate visit label, or ``None`` when this profile has no such stage.

    Healthcare books ``consult_booked`` / ``test_booked``. Those are not guessed
    from a real-estate label. Callers leave ``funnel_stage`` unchanged when this
    returns ``None``.
    """
    keys = {stage.get("key") for stage in profile.get("pipeline_stages") or []}
    if "appointment_scheduled" in keys:
        return "Appointment Scheduled"
    return None


@lru_cache(maxsize=1)
def published_stage_values() -> frozenset[str]:
    """Every stage key and label published by any example profile."""
    from app.industry.profile_loader import load_schema

    values: set[str] = set()
    for profile in load_schema().get("examples", []):
        for stage in profile.get("pipeline_stages", []):
            values.add(stage["key"])
            values.add(stage["label"])
    return frozenset(values)
