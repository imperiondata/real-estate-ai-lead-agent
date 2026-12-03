"""Track A: agency -> client tenancy, RLS, RBAC, and onboarding.

New code lives here so it cannot collide with the V1 modules that Track B and
the live WhatsApp path still import. Models use a separate declarative base
(see ``app/tenancy/models.py``).
"""

from __future__ import annotations

__all__ = ["models"]
