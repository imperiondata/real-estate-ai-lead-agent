"""Staging benchmark runner. Refuses to run until staging is provisioned.

This is a stub. It does not run the eight benchmarks and it does not write a
report. A future staging run, which this script does not perform, would cover:

1. 50 concurrent workers across tenants.
2. ``EXPLAIN ANALYZE`` showing composite ``(tenant_id, ...)`` index use.
3. Background-worker throughput.
4. LLM backoff and provider fallback.
5. Event idempotency and DLQ recovery.
6. Redis tenant-key isolation and restart.
7. ``get_agency_portfolio_metrics`` latency (owned elsewhere; not implemented here).
8. Timed ``pg_dump`` / ``pg_restore`` with row counts and checksums.

It never calls ``assert_isolated_dsn``: that helper refuses every ``render.com``
host, and a future staging database will be on Render. It refuses instead on
its own rules.
"""

from __future__ import annotations

import os
import sys

REFUSED_EMAILS = (
    "owner@imperionagency.demo",
    "member@imperionagency.demo",
    "admin@skylineestates.demo",
)


def main() -> int:
    staging_dsn = os.environ.get("STAGING_DATABASE_URL") or ""
    staging_url = os.environ.get("STAGING_BASE_URL") or ""
    if not staging_dsn or not staging_url:
        print("STAGING_NOT_EXECUTED", flush=True)
        return 2

    live = os.environ.get("LIVE_DATABASE_URL") or ""
    app = os.environ.get("DATABASE_URL") or ""
    if staging_dsn in {live, app}:
        print("STAGING_REFUSED reason=dsn_matches_live_or_app", flush=True)
        return 2

    seed_blob = " ".join(
        os.environ.get(name, "")
        for name in ("STAGING_SEED_EMAILS", "STAGING_ADMIN_EMAIL")
    )
    for email in REFUSED_EMAILS:
        if email in seed_blob:
            print(f"STAGING_REFUSED reason=demo_email email={email}", flush=True)
            return 2

    # Staging mode is not implemented. Reaching here means the inputs were
    # present and safe, and the benchmarks still did not run.
    print("STAGING_NOT_EXECUTED", flush=True)
    return 2


if __name__ == "__main__":
    sys.exit(main())
