"""Phase 6 proof-script refusal tests.

Subprocess both proof scripts. No staging run, no DB, no network. Every
asserted line includes ``staging_claim=false render_used=false
live_database_used=false``. ``STAGING_NOT_EXECUTED`` + exit 2 on refusal;
``--self-test`` exits 0 and is not a pass. No new file under
``evidence/staging/``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = (
    REPO_ROOT / "scripts" / "prove_staging_postgres_rls.py",
    REPO_ROOT / "scripts" / "prove_staging_e2e_agency.py",
)
PROOF = "staging_claim=false render_used=false live_database_used=false"
STAGING_NOT_EXECUTED = "STAGING_NOT_EXECUTED"
STAGING_URL = "postgresql://user:pass@staging.example.com:5432/staging"
LIVE_URL = "postgresql://user:pass@dpg-live.render.com/live"
DEMO_EMAILS = (
    "owner@imperionagency.demo",
    "member@imperionagency.demo",
    "admin@skylineestates.demo",
)


def _line(detail: str) -> str:
    line = f"{detail} {PROOF}"
    print(line)
    return line


def _staging_dir() -> Path:
    return REPO_ROOT / "evidence" / "staging"


def _snapshot() -> set[str]:
    d = _staging_dir()
    if not d.exists():
        return set()
    return {str(p) for p in d.rglob("*")}


def _clean_env(**overrides: str | None) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("STAGING_DATABASE_URL", "LIVE_DATABASE_URL", "DATABASE_URL"):
        env.pop(key, None)
    for key in list(env):
        if env[key] in DEMO_EMAILS:
            env.pop(key)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def _run(script: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _assert_refused(result: subprocess.CompletedProcess, before: set[str], label: str) -> None:
    combined = (result.stdout or "") + (result.stderr or "")
    assert result.returncode == 2, _line(f"{label}: exit 2; got {result.returncode}; {combined!r}")
    assert STAGING_NOT_EXECUTED in combined, _line(f"{label}: prints {STAGING_NOT_EXECUTED}")
    assert PROOF in combined, _line(f"{label}: proof line present")
    assert _snapshot() == before, _line(f"{label}: no new file under evidence/staging/")


# Each refusal case, applied to BOTH scripts.
def test_missing_staging_database_url_refused() -> None:
    before = _snapshot()
    for script in SCRIPTS:
        result = _run(script, ["--confirm", "STAGING"], _clean_env(STAGING_DATABASE_URL=None))
        _assert_refused(result, before, f"{script.name} missing STAGING_DATABASE_URL")


def test_missing_confirm_refused() -> None:
    before = _snapshot()
    for script in SCRIPTS:
        result = _run(script, [], _clean_env(STAGING_DATABASE_URL=STAGING_URL))
        _assert_refused(result, before, f"{script.name} missing --confirm STAGING")


def test_missing_url_and_confirm_both_required_one_is_not_enough() -> None:
    before = _snapshot()
    for script in SCRIPTS:
        # one of them alone is not enough
        r1 = _run(script, ["--confirm", "STAGING"], _clean_env(STAGING_DATABASE_URL=None))
        _assert_refused(r1, before, f"{script.name} confirm without URL")
        r2 = _run(script, [], _clean_env(STAGING_DATABASE_URL=STAGING_URL))
        _assert_refused(r2, before, f"{script.name} URL without confirm")


def test_url_equal_live_database_url_refused() -> None:
    before = _snapshot()
    for script in SCRIPTS:
        result = _run(
            script,
            ["--confirm", "STAGING"],
            _clean_env(STAGING_DATABASE_URL=LIVE_URL, LIVE_DATABASE_URL=LIVE_URL),
        )
        _assert_refused(result, before, f"{script.name} URL == LIVE_DATABASE_URL")


def test_url_equal_database_url_refused() -> None:
    before = _snapshot()
    for script in SCRIPTS:
        result = _run(
            script,
            ["--confirm", "STAGING"],
            _clean_env(STAGING_DATABASE_URL=STAGING_URL, DATABASE_URL=STAGING_URL),
        )
        _assert_refused(result, before, f"{script.name} URL == DATABASE_URL")


def test_loopback_url_with_confirm_refused() -> None:
    before = _snapshot()
    loopbacks = (
        "postgresql://user:pass@127.0.0.1:5432/staging",
        "postgresql://user:pass@localhost:5432/staging",
        "postgresql://user:pass@[::1]:5432/staging",
    )
    for script in SCRIPTS:
        for url in loopbacks:
            result = _run(script, ["--confirm", "STAGING"], _clean_env(STAGING_DATABASE_URL=url))
            _assert_refused(result, before, f"{script.name} loopback {url}")


def test_demo_email_refused() -> None:
    before = _snapshot()
    for script in SCRIPTS:
        for email in DEMO_EMAILS:
            # demo email as an argument
            result = _run(
                script,
                ["--confirm", "STAGING", "--user", email],
                _clean_env(STAGING_DATABASE_URL=STAGING_URL),
            )
            _assert_refused(result, before, f"{script.name} demo email arg {email}")
            # demo email as an env value
            result = _run(
                script,
                ["--confirm", "STAGING"],
                _clean_env(STAGING_DATABASE_URL=STAGING_URL, DEMO_EMAIL=email),
            )
            _assert_refused(result, before, f"{script.name} demo email env {email}")


def test_render_host_not_refused_when_not_live_url() -> None:
    # render.com / dpg-* is not automatically live; not refused on that basis.
    before = _snapshot()
    render_staging = "postgresql://user:pass@dpg-staging.render.com:5432/staging"
    for script in SCRIPTS:
        result = _run(script, ["--confirm", "STAGING"], _clean_env(STAGING_DATABASE_URL=render_staging))
        combined = (result.stdout or "") + (result.stderr or "")
        assert "is the live URL" not in combined, _line(f"{script.name} render host not treated as live")
        assert _snapshot() == before, _line(f"{script.name} no new file under evidence/staging/")


def test_self_test_rejects_demo_email_before_returning() -> None:
    before = _snapshot()
    for script in SCRIPTS:
        for email in DEMO_EMAILS:
            # demo email as an argument alongside --self-test
            result = _run(script, ["--self-test", "--user", email], _clean_env(STAGING_DATABASE_URL=None))
            _assert_refused(result, before, f"{script.name} --self-test + demo email arg {email}")
            # demo email as an env value alongside --self-test
            result = _run(script, ["--self-test"], _clean_env(STAGING_DATABASE_URL=None, DEMO_EMAIL=email))
            _assert_refused(result, before, f"{script.name} --self-test + demo email env {email}")
        # bare --self-test still exits 0 and prints staging_claim=false
        result = _run(script, ["--self-test"], _clean_env(STAGING_DATABASE_URL=None))
        assert result.returncode == 0, _line(f"{script.name} bare --self-test exits 0")
        assert "staging_claim=false" in (result.stdout or ""), _line(f"{script.name} bare --self-test prints staging_claim=false")
        assert STAGING_NOT_EXECUTED not in (result.stdout or ""), _line(f"{script.name} bare --self-test not refused")
        assert _snapshot() == before, _line(f"{script.name} --self-test writes nothing")


def test_self_test_exits_0_prints_proof_not_a_pass() -> None:
    before = _snapshot()
    for script in SCRIPTS:
        result = _run(script, ["--self-test"], _clean_env(STAGING_DATABASE_URL=None))
        assert result.returncode == 0, _line(f"{script.name} --self-test exits 0; got {result.returncode}")
        out = result.stdout or ""
        assert "staging_claim=false" in out, _line(f"{script.name} --self-test prints staging_claim=false")
        assert PROOF in out, _line(f"{script.name} --self-test prints proof line")
        assert STAGING_NOT_EXECUTED not in out, _line(f"{script.name} --self-test is not a pass")
        assert _snapshot() == before, _line(f"{script.name} --self-test writes nothing")
