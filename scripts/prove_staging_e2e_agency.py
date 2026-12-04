#!/usr/bin/env python3
"""Staging proof: end-to-end agency (external staging).

Refuses unless **both** ``STAGING_DATABASE_URL`` is set **and** ``--confirm
STAGING`` is passed. Refuses (exit 2, prints ``STAGING_NOT_EXECUTED``) when
the URL equals ``LIVE_DATABASE_URL`` or ``DATABASE_URL``, when the host is
loopback (``127.0.0.1`` / ``localhost`` / ``::1``), or when any argument or
env value is a demo email. ``render.com`` / ``dpg-*`` hosts are **not**
refused just for being on Render; refuse only when the URL matches the live
URL. The shared check runs **before importing a database driver** and
**before opening a socket**. No database driver is imported in this pass.

``--self-test`` prints ``staging_claim=false render_used=false
live_database_used=false``, connects to nothing, writes nothing, exits 0.
That is **not** a pass. ``staging_claim=false render_used=false
live_database_used=false``.

Future checks, and **only** these (not in this pass; this run is not this
task):

* WhatsApp delivery id;
* webhook tenant from ``webhook_destinations``;
* website lead;
* CRM hit on ``STAGING_CRM_WEBHOOK_URL``;
* Resend delivery id;
* Resend retry id;
* cross-tenant rejection on API, database, RAG, Redis, and export.

Clients are **Apex Growth Partners**, **Crestview Realty** (``real_estate``
v1), **MedPulse Diagnostics** (``healthcare`` v1), and **Horizon Dental
Studio** through the 13 onboarding steps as ``healthcare`` v1. No dental
industry key. No Meta or Resend calls. No ``evidence/staging/`` pass file is
written. Not staging evidence. M-16 remains Target-only.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.staging_proof_common import (  # noqa: E402
    PROOF_LINE,
    SELF_TEST_FLAG,
    STAGING_NOT_EXECUTED,
    StagingNotExecuted,
    reject_demo_email,
    require_staging_confirmation,
    self_test,
)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if SELF_TEST_FLAG in args:
        # Reject demo email before the self-test return. Connects/writes nothing.
        try:
            reject_demo_email(argv=args)
        except StagingNotExecuted as exc:
            print(str(exc))
            print(STAGING_NOT_EXECUTED)
            print(PROOF_LINE)
            return 2
        return self_test()

    # Shared refusal check: called before importing a database driver and
    # before opening a socket.
    try:
        require_staging_confirmation(argv=args)
    except StagingNotExecuted as exc:
        print(str(exc))
        print(STAGING_NOT_EXECUTED)
        print(PROOF_LINE)
        return 2

    # Staging execution is not part of this pass. Nothing is connected or
    # written; no evidence/staging/ pass file is written.
    print(STAGING_NOT_EXECUTED)
    print(PROOF_LINE)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
