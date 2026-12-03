"""Prove the Industry Profile publish lock. No database. No network.

Prints INDUSTRY_PROFILE_GUARD_OK when every example publishes cleanly, the
schema const equals the code denylist, and the seeded set is the fixture set.
Exit 1 otherwise.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.industry.profile_guard import (  # noqa: E402
    assert_publish_safe,
    assert_schema_lock,
    validate_profile_document,
)

SEEDED = ("real_estate", "healthcare")
NOT_SEEDED = ("hospitality", "finance", "automotive", "travel")


def main() -> int:
    path = Path(__file__).resolve().parent.parent / "Industry_Profile_Schema.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    try:
        assert_schema_lock(schema)
        examples = {profile["key"]: profile for profile in schema["examples"]}
        for key, example in examples.items():
            assert_publish_safe(example)
            validate_profile_document(example)

        missing = [key for key in SEEDED if key not in examples]
        if missing:
            raise AssertionError(f"seeded profiles missing: {missing}")
        unexpected = [key for key in NOT_SEEDED if key in examples]
        if unexpected:
            raise AssertionError(f"unsupported industries published: {unexpected}")

        real_estate_floor = examples["real_estate"].get("booking_min_score")
        if real_estate_floor != 82:
            raise AssertionError(f"real_estate booking_min_score is {real_estate_floor}")
        healthcare_floor = examples["healthcare"].get("booking_min_score")
        if healthcare_floor == real_estate_floor:
            raise AssertionError("healthcare must not reuse the real-estate booking floor")

        if "education" not in examples:
            raise AssertionError("the education loader example was removed")
    except Exception as exc:
        print(f"INDUSTRY_PROFILE_GUARD_FAIL {exc}")
        return 1
    print("INDUSTRY_PROFILE_GUARD_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
