"""Guard the dual-write call-path evidence against the pre-wiring baseline.

No database, no network. The 24 November body stays; the historical banner and
the corrected application call path are what this file locks.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "plans" / "evidence"
DOC = EVIDENCE / "DUAL_WRITE_CALL_PATH.md"
LOG = EVIDENCE / "DUAL_WRITE_CALL_PATH.log"
AUTHORITATIVE = "plans/evidence/APP_DUAL_WRITE_INTEGRATION.md"

BANNER = (
    "HISTORICAL EVIDENCE (Pre-Application Wiring Baseline — "
    "Superseded by APP_DUAL_WRITE_INTEGRATION.md)"
)

CALLERS = (
    "dual_write_lead_aggregate",
    "dual_write_messages",
    "dual_write_webhook_log",
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_banner_is_the_first_line_of_both_files():
    for path in (DOC, LOG):
        first = _text(path).splitlines()[0].strip()
        assert first == BANNER, f"{path.name} first line is {first!r}"


def test_stale_no_caller_claims_are_gone():
    for path in (DOC, LOG):
        text = _text(path)
        assert not re.search(r"does not declare[^.\n]*V2_DUAL_WRITE", text, re.I), path.name
        assert not re.search(r"V2_DUAL_WRITE[^.\n]*does not declare", text, re.I), path.name
        assert "no live HTTP endpoint" not in text.lower(), path.name
        assert not re.search(r"zero[^.\n]{0,80}apply_dual_write", text, re.I), path.name
        assert not re.search(r"apply_dual_write[^.\n]{0,80}zero", text, re.I), path.name


def test_both_files_name_the_three_application_callers():
    for path in (DOC, LOG):
        text = _text(path)
        for caller in CALLERS:
            assert caller in text, (path.name, caller)


def test_both_files_say_the_default_is_false():
    for path in (DOC, LOG):
        text = _text(path)
        assert re.search(r"default\s+is\s+false", text, re.I), path.name


def test_authoritative_doc_is_named_and_the_log_body_is_kept():
    assert AUTHORITATIVE in _text(DOC)
    assert AUTHORITATIVE in _text(LOG)
    log_text = _text(LOG)
    assert "PROCESS_RESTART_DRILL_START" in log_text
    assert "PROCESS_RESTART_DRILL_PASS" in log_text
    assert "database=v2_process_restart" in log_text
