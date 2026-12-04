"""The staging benchmark stub refuses to run and never touches a database."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "scripts/benchmark_staging.py"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


def test_missing_staging_inputs_exit_2():
    proc = _run({})
    assert proc.returncode == 2
    assert "STAGING_NOT_EXECUTED" in proc.stdout
    source = Path("scripts/benchmark_staging.py").read_text(encoding="utf-8")
    assert "assert_isolated_dsn(" not in source


def test_refuses_a_dsn_equal_to_live_or_app():
    for key in ("LIVE_DATABASE_URL", "DATABASE_URL"):
        proc = _run(
            {
                key: "postgresql://u:p@db.render.com:5432/app",
                "STAGING_DATABASE_URL": "postgresql://u:p@db.render.com:5432/app",
                "STAGING_BASE_URL": "https://staging.example",
            }
        )
        assert proc.returncode == 2, key
        assert "STAGING_REFUSED" in proc.stdout


def test_refuses_the_demo_emails():
    proc = _run(
        {
            "STAGING_DATABASE_URL": "postgresql://u:p@db.render.com:5432/staging",
            "STAGING_BASE_URL": "https://staging.example",
            "STAGING_SEED_EMAILS": "owner@imperionagency.demo",
        }
    )
    assert proc.returncode == 2
    assert "STAGING_REFUSED" in proc.stdout
    assert "demo_email" in proc.stdout
