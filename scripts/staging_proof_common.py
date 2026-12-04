"""Shared refusal check for staging proof scripts.

This is not a third proof. Both ``prove_staging_postgres_rls`` and
``prove_staging_e2e_agency`` call ``require_staging_confirmation`` **before**
importing a database driver and **before** opening a socket.

Refuse (raise ``StagingNotExecuted``; callers exit 2 and print
``STAGING_NOT_EXECUTED``) when any of these is true:

* ``STAGING_DATABASE_URL`` is missing, or ``--confirm STAGING`` was not passed.
  Both are required; one of them is not enough.
* The URL equals ``LIVE_DATABASE_URL`` or ``DATABASE_URL``.
* The host is ``127.0.0.1``, ``localhost``, or ``::1``. Loopback is a fail for
  the external checks, not a staging pass.
* The host contains ``render.com`` or starts with ``dpg-`` **only if it is the
  live URL**. A future staging host may be on Render; do not treat every
  ``render.com`` host as live. Refuse it only when it matches
  ``LIVE_DATABASE_URL``.
* Any argument or env value is ``owner@imperionagency.demo``,
  ``member@imperionagency.demo``, or ``admin@skylineestates.demo``.

No database driver is imported here. Nothing opens a socket. Nothing is
written. ``staging_claim=false render_used=false live_database_used=false``.
"""

from __future__ import annotations

import os
import sys
from urllib.parse import urlparse

STAGING_NOT_EXECUTED = "STAGING_NOT_EXECUTED"
PROOF_LINE = "staging_claim=false render_used=false live_database_used=false"

STAGING_URL_ENV = "STAGING_DATABASE_URL"
LIVE_URL_ENV = "LIVE_DATABASE_URL"
DATABASE_URL_ENV = "DATABASE_URL"
CONFIRM_FLAG = "--confirm"
CONFIRM_VALUE = "STAGING"
SELF_TEST_FLAG = "--self-test"

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

DEMO_EMAILS = (
    "owner@imperionagency.demo",
    "member@imperionagency.demo",
    "admin@skylineestates.demo",
)


class StagingNotExecuted(RuntimeError):
    """Raised when the shared refusal check refuses. Nothing was connected."""


def require_staging_confirmation(argv=None, env=None) -> None:
    """Raise ``StagingNotExecuted`` unless staging mode is explicitly confirmed.

    Called before importing a database driver and before opening a socket.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    environ = dict(os.environ if env is None else env)

    _reject_demo_email(args, environ)

    staging_url = (environ.get(STAGING_URL_ENV) or "").strip()
    if not staging_url:
        raise StagingNotExecuted(f"{STAGING_URL_ENV} is missing; staging is not executed")

    if not _confirm_staging_passed(args):
        raise StagingNotExecuted(f"--confirm {CONFIRM_VALUE} was not passed; staging is not executed")

    live_url = (environ.get(LIVE_URL_ENV) or "").strip()
    database_url = (environ.get(DATABASE_URL_ENV) or "").strip()

    if live_url and staging_url == live_url.strip():
        raise StagingNotExecuted("STAGING_DATABASE_URL equals LIVE_DATABASE_URL; refused")
    if database_url and staging_url == database_url.strip():
        raise StagingNotExecuted("STAGING_DATABASE_URL equals DATABASE_URL; refused")

    host = (urlparse(staging_url).hostname or "").lower()
    if host in LOOPBACK_HOSTS:
        raise StagingNotExecuted(f"host {host!r} is loopback; external staging checks require a non-loopback host")

    # render.com / dpg-* hosts are NOT auto-refused. Refuse only when the URL
    # matches the live URL (checked above). A future staging host may be on Render.
    if _is_render_host(host) and _is_live_url(staging_url, live_url, database_url):
        raise StagingNotExecuted("staging URL is the live URL on a Render host; refused")

    return None


def reject_demo_email(argv=None, env=None) -> None:
    """Raise ``StagingNotExecuted`` if any argument or env value is a demo email.

    Usable before ``--self-test``: connects to nothing, writes nothing.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    environ = dict(os.environ if env is None else env)
    _reject_demo_email(args, environ)


def _confirm_staging_passed(args: list[str]) -> bool:
    for i, arg in enumerate(args):
        if arg == f"{CONFIRM_FLAG}={CONFIRM_VALUE}":
            return True
        if arg == CONFIRM_FLAG and i + 1 < len(args) and args[i + 1] == CONFIRM_VALUE:
            return True
    return False


def _reject_demo_email(args: list[str], environ: dict) -> None:
    haystacks = list(args) + [str(v) for v in environ.values()] + list(environ.keys())
    for email in DEMO_EMAILS:
        for value in haystacks:
            if email in value:
                raise StagingNotExecuted(f"demo email {email!r} is not allowed; refused")


def _is_render_host(host: str) -> bool:
    return "render.com" in host or host.startswith("dpg-")


def _is_live_url(url: str, live_url: str, database_url: str) -> bool:
    return bool((live_url and url == live_url.strip()) or (database_url and url == database_url.strip()))


def self_test() -> int:
    """Print proof line. Connect to nothing. Write nothing. Not a pass. Exit 0."""
    print(PROOF_LINE)
    return 0
