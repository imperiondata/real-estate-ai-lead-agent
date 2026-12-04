"""Publish-time lock for Industry Profile overrides.

Publishing a profile must not be able to change tenant isolation, API auth,
or server-side security controls. The denylist in this module is the source
of truth. ``Industry_Profile_Schema.json`` repeats it as a const. A publish
that shrinks, deletes, or overrides that const is rejected.

This module does not open a database and does not load a profile into the
live engine.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional

_CAMEL = re.compile(r"([a-z0-9])([A-Z])")

# Closed set. A tenant override may name only these leaves.
SAFE_OVERRIDE_PATHS = (
    "scoring_rules.temperature.hot_min_probability",
    "scoring_rules.temperature.warm_min_probability",
    "scoring_rules.manual_review.when_confidence_below",
    "dashboard_config.card_fields",
    "dashboard_config.filters",
    "dashboard_config.badges",
)

NUMERIC_OVERRIDE_PATHS = frozenset(
    {
        "scoring_rules.temperature.hot_min_probability",
        "scoring_rules.temperature.warm_min_probability",
        "scoring_rules.manual_review.when_confidence_below",
    }
)

# Grouped so a review can see the three controls Piyush locked.
# The published const is the sorted union, not a prose list.
FORBIDDEN_GROUPS = {
    "tenant_isolation": (
        "agency_id",
        "client_id",
        "current_tenant_id",
        "membership",
        "rls",
        "tenant_id",
    ),
    "api_auth": (
        "admin_key",
        "api_key",
        "api_key_hash",
        "hashed_password",
        "jwt",
        "twilio_auth_token",
        "twilio_secret",
    ),
    "server_controls": (
        "bypass",
        "claim_check",
        "database_url",
        "dlq",
        "test_mode",
        "webhook_signature",
    ),
}

FORBIDDEN_TOKENS = tuple(
    sorted({token for group in FORBIDDEN_GROUPS.values() for token in group})
)

SECURITY_BOUNDARY = {
    "locked": True,
    "forbidden": list(FORBIDDEN_TOKENS),
}


class ProfileGuardError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def normalize_segment(segment: str) -> str:
    text = _CAMEL.sub(r"\1_\2", segment)
    text = text.replace("-", "_").replace(".", "_").replace(" ", "_").lower()
    text = re.sub(r"[^a-z0-9_]", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text


def path_hits_denylist(path: str) -> str | None:
    """Return the longest forbidden token a path normalizes onto, or None."""
    best: str | None = None
    for raw in str(path).split("."):
        if not raw:
            continue
        parts = [part for part in normalize_segment(raw).split("_") if part]
        for token in FORBIDDEN_TOKENS:
            token_parts = token.split("_")
            width = len(token_parts)
            if width == 0 or width > len(parts):
                continue
            for index in range(len(parts) - width + 1):
                if parts[index : index + width] == token_parts:
                    if best is None or len(token) > len(best):
                        best = token
    return best


def _lookup(document: dict, path: str) -> Any:
    node: Any = document
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            raise ProfileGuardError("override_missing", path)
        node = node[part]
    return node


def _iter_key_paths(node: Any, prefix: str = "") -> Iterable[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            yield path
            if path == "security_boundary":
                # The forbidden list is the declaration of the tokens, not an
                # override. Walk its keys only.
                if isinstance(value, dict):
                    for child in value:
                        yield f"{path}.{child}"
                continue
            yield from _iter_key_paths(value, path)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                yield from _iter_key_paths(item, prefix)


def assert_schema_lock(schema: dict) -> None:
    try:
        const = schema["$defs"]["security_boundary"]["const"]
    except (KeyError, TypeError) as exc:
        raise ProfileGuardError("schema_drift", "security_boundary const missing") from exc
    if const != SECURITY_BOUNDARY:
        raise ProfileGuardError(
            "schema_drift",
            "schema const does not equal the code denylist",
        )
    allowed_enum = schema["$defs"]["overrides"]["properties"]["allowed"]["items"]["enum"]
    if list(allowed_enum) != list(SAFE_OVERRIDE_PATHS):
        raise ProfileGuardError("schema_drift", "overrides.allowed enum drifted")


def _iter_list_strings(node: Any, prefix: str = "") -> Iterable[str]:
    """Yield string values that sit inside lists. Keys are walked separately."""
    if isinstance(node, dict):
        if prefix == "security_boundary" or prefix.startswith("security_boundary."):
            return
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if path == "overrides.allowed":
                # assert_override_safe owns this list and raises the precise code.
                continue
            yield from _iter_list_strings(value, path)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, str):
                yield item
            elif isinstance(item, (dict, list)):
                yield from _iter_list_strings(item, prefix)


def _field_value(fields: Any, key: str) -> Any:
    if isinstance(fields, dict):
        return fields.get(key)
    return getattr(fields, key, None)


def _is_present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def assert_booking_allowed(profile: dict, fields: Any, *, score: Optional[int] = None) -> None:
    """Reject a booking that misses a profile field or the published floor.

    ``fields`` is a dict or an ORM row. The prompt is advisory; this function is
    the code gate. ``booking_min_score`` is published, never tenant-overridable.
    """
    # ``name`` and ``phone`` are global columns, not profile fields (the schema
    # forbids them inside the profile), but no booking is valid without them.
    required = list(profile["qualification_schema"].get("required_for_booking") or [])
    for global_field in ("name", "phone"):
        if global_field not in required:
            required.append(global_field)
    missing = [key for key in required if not _is_present(_field_value(fields, key))]
    if missing:
        raise ProfileGuardError("booking_field_missing", ",".join(missing))

    if score is None:
        raise ProfileGuardError("booking_score_missing", "no conversion probability")
    floor = profile.get("booking_min_score")
    if floor is None:
        floor = profile["scoring_rules"]["temperature"]["hot_min_probability"]
    if int(score) < int(floor):
        raise ProfileGuardError(
            "booking_score_below_minimum", f"{int(score)} < {int(floor)}"
        )


def assert_publish_safe(document: dict) -> None:
    if not isinstance(document, dict):
        raise ProfileGuardError("boundary_missing", "profile is not an object")
    boundary = document.get("security_boundary")
    if boundary != SECURITY_BOUNDARY:
        if not isinstance(boundary, dict) or "forbidden" not in boundary:
            raise ProfileGuardError("boundary_missing", "security_boundary const missing")
        published = set(boundary.get("forbidden") or [])
        required = set(FORBIDDEN_TOKENS)
        if boundary.get("locked") is not True or not required <= published:
            raise ProfileGuardError(
                "boundary_drift",
                "publishing cannot shrink or unlock security_boundary",
            )
        raise ProfileGuardError("boundary_drift", "security_boundary is not the locked const")

    for path in _iter_key_paths(document):
        if path == "security_boundary" or path.startswith("security_boundary."):
            continue
        hit = path_hits_denylist(path)
        if hit:
            raise ProfileGuardError("forbidden_path", f"{path} hits {hit}")

    for value in _iter_list_strings(document):
        hit = path_hits_denylist(value)
        if hit:
            raise ProfileGuardError("forbidden_value", f"{value!r} hits {hit}")

    overrides = document.get("overrides")
    if not isinstance(overrides, dict):
        raise ProfileGuardError("override_missing", "overrides missing")
    assert_override_safe(overrides, document)


def assert_override_safe(overrides: dict, document: dict) -> None:
    if set(overrides) - {"allowed", "ranges"}:
        raise ProfileGuardError("boundary_override", "overrides has an unknown key")
    allowed = overrides.get("allowed")
    ranges = overrides.get("ranges")
    if not isinstance(allowed, list) or not isinstance(ranges, dict):
        raise ProfileGuardError("override_missing", "overrides.allowed or ranges missing")

    allowed_set = set(allowed)
    forbidden_hits: set[str] = set()
    for path in allowed:
        if path == "security_boundary" or str(path).startswith("security_boundary."):
            raise ProfileGuardError("boundary_override", path)
        if path not in SAFE_OVERRIDE_PATHS:
            raise ProfileGuardError("override_not_allowed", str(path))
        hit = path_hits_denylist(str(path))
        if hit:
            forbidden_hits.add(str(path))
            raise ProfileGuardError("forbidden_path", f"{path} hits {hit}")
        _lookup(document, str(path))

    if forbidden_hits:
        raise ProfileGuardError("forbidden_path", "allowed intersects the denylist")

    for path, bounds in ranges.items():
        if path_hits_denylist(str(path)):
            raise ProfileGuardError("forbidden_path", str(path))
        if path not in allowed_set:
            raise ProfileGuardError("range_violation", f"{path} is not an allowed override")
        if not isinstance(bounds, dict) or "min" not in bounds or "max" not in bounds:
            raise ProfileGuardError("range_violation", str(path))
        if bounds["min"] > bounds["max"]:
            raise ProfileGuardError("range_violation", str(path))
        if path in NUMERIC_OVERRIDE_PATHS:
            default = _lookup(document, str(path))
            if not isinstance(default, (int, float)) or isinstance(default, bool):
                raise ProfileGuardError("range_violation", f"{path} default is not numeric")
            if not bounds["min"] <= default <= bounds["max"]:
                raise ProfileGuardError("range_violation", f"{path} default is outside its range")

    for path in allowed:
        if path in NUMERIC_OVERRIDE_PATHS and path not in ranges:
            raise ProfileGuardError("range_violation", f"{path} is numeric and has no range")


def validate_override_value(document: dict, path: str, value: Any) -> Any:
    """Reject a tenant override value outside the published schema range.

    ``assert_override_safe`` validates that a document's declared range contains
    its own default. This function validates a *tenant value* for an allowed
    numeric leaf: unknown paths, non-numeric values, and values below ``min`` or
    above ``max`` are rejected. A rejected value must not change the score.
    """
    overrides = document.get("overrides")
    if not isinstance(overrides, dict):
        raise ProfileGuardError("override_missing", "overrides missing")
    if path not in (overrides.get("allowed") or []):
        raise ProfileGuardError("override_not_allowed", str(path))
    if path not in NUMERIC_OVERRIDE_PATHS:
        raise ProfileGuardError("override_not_numeric", str(path))
    bounds = (overrides.get("ranges") or {}).get(path)
    if not isinstance(bounds, dict) or "min" not in bounds or "max" not in bounds:
        raise ProfileGuardError("range_violation", f"{path} has no range")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProfileGuardError("override_not_numeric", str(path))
    if not bounds["min"] <= value <= bounds["max"]:
        raise ProfileGuardError("range_violation", f"{path} value outside range")
    return value


def allowed_forbidden_intersection(document: dict) -> set[str]:
    hits = set()
    for path in document.get("overrides", {}).get("allowed", []):
        if path_hits_denylist(str(path)):
            hits.add(str(path))
    return hits


_FIELD_SLOT = re.compile(r"\{\{field:([a-z0-9_]+)\}\}")
_TENANT_SLOT = re.compile(r"\{\{tenant:([a-z0-9_]+)\}\}")
TENANT_SLOT_COLUMNS = frozenset({"name"})


def validate_profile_document(document: dict) -> dict:
    """Run the publish lock plus the structural checks the meta-schema cannot express.

    No database. Used by the file loader script, the durable store (on write and
    on load), and the booking gate. ``assert_publish_safe`` is the security
    boundary; this function adds the stage, prompt, booking-key, and threshold
    checks that JSON Schema leaves open.
    """
    if not isinstance(document, dict):
        raise ProfileGuardError("profile_invalid", "document is not an object")
    assert_publish_safe(document)

    for required in (
        "key",
        "version",
        "status",
        "qualification_schema",
        "scoring_rules",
        "dashboard_config",
        "pipeline_stages",
        "base_ai_prompt",
        "overrides",
    ):
        if required not in document:
            raise ProfileGuardError("profile_invalid", f"missing {required}")

    qualification = document["qualification_schema"]
    properties = qualification.get("properties") or {}
    for key in list(qualification.get("required_for_booking") or []):
        if key not in properties:
            raise ProfileGuardError("booking_key_missing", str(key))
    if "name" in properties or "phone" in properties:
        raise ProfileGuardError(
            "booking_key_reserved", "name and phone are global, not profile fields"
        )

    stages = document["pipeline_stages"]
    keys = [stage["key"] for stage in stages]
    if not keys or len(set(keys)) != len(keys):
        raise ProfileGuardError("stage_duplicate", "pipeline_stages")
    positions = sorted(stage["position"] for stage in stages)
    if positions != list(range(1, len(stages) + 1)):
        raise ProfileGuardError("stage_positions", "pipeline_stages")
    if set(document["dashboard_config"]["kanban"]) != set(keys):
        raise ProfileGuardError("kanban_mismatch", "dashboard_config.kanban")

    prompt = document["base_ai_prompt"]
    unknown_fields = set(_FIELD_SLOT.findall(prompt)) - set(properties)
    if unknown_fields:
        raise ProfileGuardError("prompt_slot_missing", ",".join(sorted(unknown_fields)))
    unknown_tenants = set(_TENANT_SLOT.findall(prompt)) - TENANT_SLOT_COLUMNS
    if unknown_tenants:
        raise ProfileGuardError("prompt_slot_missing", ",".join(sorted(unknown_tenants)))

    temperature = document["scoring_rules"]["temperature"]
    if temperature["hot_min_probability"] <= temperature["warm_min_probability"]:
        raise ProfileGuardError("temperature_order", "hot must exceed warm")
    for field, floor in (temperature.get("field_floors") or {}).items():
        if isinstance(floor, bool) or not isinstance(floor, int) or not 0 <= floor <= 100:
            raise ProfileGuardError("field_floor_invalid", str(field))

    score = document.get("booking_min_score")
    if score is not None:
        if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
            raise ProfileGuardError("booking_min_score_invalid", str(score))

    return document
