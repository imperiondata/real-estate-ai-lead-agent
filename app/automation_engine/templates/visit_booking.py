"""Named AE template: visit-booking action_request.

Returns a dict suitable for ``ae_submit``. The caller may override
``template_type`` (default ``"linear"``) to route through n8n etc.
"""


def build_visit_action(
    *,
    tenant_id: str,
    lead_id: int,
    visit_date: str,
    lead_name: str = "",
    lead_phone: str = "",
    property_type: str = "",
    template_type: str = "linear",
    workflow_id: str = "",
    profile: dict | None = None,
    score: int | None = None,
    lead_fields: dict | None = None,
) -> dict:
    """Build the AE request. The booking gate always runs.

    ``profile`` and ``score`` are required. Omitting either raises before an
    action dict exists, so a caller cannot skip the gate by forgetting them.
    A missing required field or a score below the published floor also raises.
    """
    from app.industry.profile_guard import ProfileGuardError, assert_booking_allowed

    if profile is None or score is None:
        raise ProfileGuardError(
            "booking_profile_required",
            "profile and score are required before a booking action is built",
        )
    fields = dict(lead_fields or {})
    fields.setdefault("visit_date", visit_date)
    fields.setdefault("name", lead_name)
    fields.setdefault("phone", lead_phone)
    fields.setdefault("property_type", property_type)
    assert_booking_allowed(profile, fields, score=score)

    return {
        "action_type": "schedule_visit",
        "tenant_id": tenant_id,
        "entity_id": str(lead_id),
        "parameters": {
            "visit_date": visit_date,
            "lead_name": lead_name,
            "lead_phone": lead_phone,
            "property_type": property_type,
            "message": f"Site visit booked: {lead_name or lead_phone} at {visit_date}",
        },
        "template_type": template_type,
        "workflow_id": workflow_id,
        "source": "visit_booking_template",
    }
