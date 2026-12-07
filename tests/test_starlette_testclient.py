"""Starlette TestClient must use httpx2, not the deprecated httpx fallback.

``fastapi.testclient`` re-exports ``starlette.testclient.TestClient``. Starlette
1.3 warns with ``StarletteDeprecationWarning`` (stack pointing at
``fastapi/testclient.py``) when ``httpx2`` is missing. Install ``httpx2``; do
not filter the warning, and do not touch ``InsecureKeyLengthWarning``.
"""
from __future__ import annotations

import subprocess
import sys


def test_starlette_testclient_binds_httpx2():
    import httpx
    import httpx2
    import starlette.testclient as testclient

    assert testclient.httpx is httpx2
    assert testclient.httpx is not httpx


def test_fastapi_testclient_import_emits_no_starlette_deprecation():
    code = """
import warnings
from starlette.exceptions import StarletteDeprecationWarning
with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    from fastapi.testclient import TestClient
bad = [w for w in caught if issubclass(w.category, StarletteDeprecationWarning)]
raise SystemExit(1 if bad else 0)
"""
    proc = subprocess.run(
        [sys.executable, "-W", "always", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
