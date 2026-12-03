"""Tenant -> Industry Profile binding (no database).

The binding lives in ``clients.settings["industry_profile"]``. Absent means the
``real_estate`` default. An unknown key raises; it never falls back silently.
"""

from __future__ import annotations

import pytest

from app.industry.profile_guard import ProfileGuardError
from app.industry.tenant_profile import (
    DEFAULT_KEY,
    DEFAULT_VERSION,
    booking_min_score,
    required_for_booking,
    resolve_active_profile,
    resolve_binding,
)


def test_absent_binding_uses_the_default():
    assert resolve_binding(None) == (DEFAULT_KEY, DEFAULT_VERSION)
    assert resolve_binding({}) == (DEFAULT_KEY, DEFAULT_VERSION)
    profile = resolve_active_profile(None)
    assert profile["key"] == "real_estate"
    assert profile["version"] == 1


def test_binding_from_a_settings_dict():
    assert resolve_binding({"industry_profile": {"key": "healthcare", "version": 1}}) == (
        "healthcare",
        1,
    )


def test_binding_from_a_client_row():
    class Row:
        settings = {"industry_profile": {"key": "healthcare", "version": 1}}

    assert resolve_binding(Row()) == ("healthcare", 1)


def test_unknown_profile_raises_instead_of_falling_back():
    with pytest.raises(ProfileGuardError) as excinfo:
        resolve_active_profile({"industry_profile": {"key": "hospitality", "version": 1}})
    assert excinfo.value.code == "profile_not_found"


def test_malformed_binding_is_rejected():
    for binding in ({"industry_profile": "healthcare"}, {"industry_profile": {"key": ""}},
                    {"industry_profile": {"version": 0}}):
        with pytest.raises(ProfileGuardError) as excinfo:
            resolve_binding(binding)
        assert excinfo.value.code == "profile_binding_invalid"


def test_booking_helpers_read_the_published_profile():
    real_estate = resolve_active_profile(None)
    healthcare = resolve_active_profile({"industry_profile": {"key": "healthcare", "version": 1}})
    assert booking_min_score(real_estate) == 82
    assert booking_min_score(healthcare) == 76
    assert required_for_booking(healthcare) == ["test_type", "center", "preferred_date"]
    assert "visit_date" not in required_for_booking(healthcare)
