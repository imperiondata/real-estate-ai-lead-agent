# Security Audit — Track B

**Auditor:** Aritro Bhattacharya
**Audit date:** 2026-12-29
**Repository:** `imperiondata/real-estate-ai-lead-agent`
**Scanned commit:** `fec189a701c1d962454d0b858796f6bd53105949` (`feat/v2-multi-industry-staging`)
**Scope:** git history and working tree secrets, CI log/artifact exposure, Python/Node dependency vulnerabilities, SAST, and Phase 1/3 preparation.
**Constraints observed:** read-only audit; no changes to `remediation/p0-security-fixes` (`836079ac`), migrations `0001`–`0004`, migration `0005`, `V2_DUAL_WRITE`, or deployment configuration. No credentials were validated against any service.

> All findings below are redacted. Raw scanner outputs were written outside the repository and are not committed.

---

## Executive summary

| Severity | Count | Summary |
|---|---:|---|
| **Critical** | 0 | No verified live production secret or real client PII found in the scanned tracked history and working tree. |
| **High** | 3 | Hardcoded non-placeholder loopback DB credential in a tracked script; critical-severity `next` advisories in frontend; 45 unique advisories across 7 pinned backend packages in `requirements.lock`. |
| **Medium** | 2 | CI uploads/echoes raw pytest output without redaction; 29 Bandit medium findings requiring manual triage (SQL-string construction, URL scheme, XML parsing). |
| **Low** | 2 | Tracked evidence log contains a loopback disposable DSN credential; GitHub Actions are tag-pinned rather than SHA-pinned. |

**Key points**
- `gitleaks git --all` returned 20 historical hits and TruffleHog returned 17 unverified hits; all were triaged as test/documentation placeholders (demo API keys, synthetic `example.test`/loopback DSNs) or non-secret false positives. None were verified live credentials.
- A targeted DSN scan found the real issue gitleaks missed: a tracked script default argument containing a non-placeholder password for a loopback database (`B-01`), plus a similar loopback disposable credential in an evidence log (`B-06`).
- Local `.env`, `.venv`, `frontend/.next`, and `my-project-*.json` contain credential-like values but are ignored/untracked and absent from all git history; they were not added to git. No action was taken on them.
- `pip-audit -r requirements.txt -l` reported 0 vulnerabilities because `requirements.txt` is mostly unpinned and resolves to current releases; the pinned `requirements.lock` reported 45 unique advisories across 7 packages.
- `npm audit` reported 22 vulnerabilities (2 critical, 10 high, 10 moderate) in the frontend dependency tree, including direct dependency `next@16.2.6` (fix available: `next@16.5.3`).
- No worker/platform changes were made; all findings are recommendations only.

---

## Method

| Check | Tool / version | Scope |
|---|---|---|
| Git history secrets | gitleaks 8.30.1 `git --all --redact=100` | all refs, all commits |
| Working-tree secrets | gitleaks 8.30.1 `dir --redact=100` | repository directory (including ignored/vendor files for inventory) |
| Verified/unknown secrets | TruffleHog 3.101.0 `git file://. --results=verified,unknown` | all refs |
| Targeted pattern scan | Custom read-only Python scan (path:line + category only) | all tracked files; key prefixes, DSNs, secret literals, webhook.site, env names |
| CI review | Static review of `.github/workflows/v2-full-suite.yml` and `v2-isolation.yml` plus referenced scripts | logs, annotations, artifacts, permissions |
| Python dependency + SAST | pip-audit 2.10.1 (`requirements.txt` and `requirements.lock`), Bandit 1.9.4 (`-r . -x ./tests,./.venv -ll`) | backend/scripts/migrations |
| Node audit | npm 11.21.3 / Node 26.14.0 `npm audit --json` | `frontend/` (lockfile unchanged) |

**Limitations**
- Secret scanners can miss custom formats or low-entropy values; the targeted scan covered common key prefixes and DSN/secret literal patterns but is not a guarantee of absence.
- No credential was used or tested against a live provider, so “verified” status is limited to harness detection and manual classification.
- `trufflehog` v3.101.0 has no `--redact` flag; its raw JSON output was captured only in the external temp directory and only redacted metadata was reviewed.
- The requirements-file audit resolves unpinned packages, so it does not describe the pinned deployment set; the lockfile audit is the actionable backend dependency result.
- No penetration testing or runtime exploit validation was performed.

---

## Findings (ranked)

### B-01 — High — Hardcoded loopback DB password in tracked utility default

- **Location:** `scripts/verify_restore_integrity.py:25`
- **Introduced in:** commit `8899de8` (present on `main` and `remediation/p0-security-fixes` history)
- **Type:** Hardcoded credential / credential-in-URL
- **Redacted evidence:** `default="postgresql://<user>:<REDACTED>@<loopback>:5432/<drill_db>"`
- **Impact:** Tracked source contains a non-placeholder-looking password literal for a local drill database. Even though the endpoint is loopback, password reuse across environments cannot be ruled out, and the value remains in git history.
- **Recommendation:** Remove the literal default; require `--db-url` or an environment variable. Treat the exposed password as compromised and rotate it wherever reused. History rewrite/purge is a separate approved operation, not part of this audit.
- **Note:** Not flagged by gitleaks; found by the targeted DSN scan.

### B-02 — High — Frontend dependency tree has critical and high advisories

- **Location:** `frontend/package.json:17` (`next: 16.2.6`), lock entry `frontend/package-lock.json:6727`
- **Type:** Vulnerable dependency
- **Evidence:** `npm audit` reports 22 vulnerabilities: **2 critical, 10 high, 10 moderate**. Direct dependency `next` is reported at **critical** aggregate severity in the vulnerable range `9.3.4-canary.0–16.4.4`, with available fix `next@16.5.3` (not a semver-major upgrade). A transitive `cross-spawn` critical advisory is also present, along with high-severity transitive advisories (`brace-expansion`, `browserslist`, `dompurify`, `es-toolkit`, `js-yaml`, `nanoid`, `postcss`, `sharp`, `source-map-js`, `zod`).
- **Impact:** Publicly documented supply-chain/runtime vulnerabilities in the frontend build/runtime stack. Some are dev-toolchain-only; `next` is production-facing and is listed as direct.
- **Recommendation:** Plan a controlled dependency-upgrade PR after the freeze; start with `next@16.5.3` and lockfile refresh, then re-run `npm audit`, frontend lint/build, and the full test suite. No dependency changes were made in this track.

### B-03 — High — Pinned backend lockfile contains 45 unique advisories across 7 packages

- **Location:** `requirements.lock` — `aiohttp==3.14.1` (:3), `certifi==2026.6.17` (:14), `cryptography==49.0.0` (:19), `multidict==6.7.1` (:43), `pyasn1==0.6.4` (:55), `pyjwt==2.13.0` (:61), `urllib3==2.7.0` (:86)
- **Type:** Vulnerable dependency
- **Evidence:** `pip-audit -r requirements.lock -l` reported **45 unique package/advisory pairs**:
  - `aiohttp` — 20 advisories (fixes include 3.14.2/3.14.3/3.14.4)
  - `pyjwt` — 15 advisories (fixes include 2.14.0; at least one advisory has no listed fix)
  - `pyasn1` — 4 advisories (fix 0.6.5)
  - `urllib3` — 3 advisories (fix 2.8.0)
  - `certifi` — 1 advisory (fix 2026.10.18)
  - `cryptography` — 1 advisory (fix 50.0.0)
  - `multidict` — 1 advisory (fix 6.9.1)
- **Cross-check:** `pip-audit -r requirements.txt -l` reported 0 vulnerabilities because the file mostly lacks version pins and resolves to newer releases. The lockfile is therefore the actionable deployment baseline.
- **Impact:** Known issues include auth/JWT and HTTP/TLS dependency components. Risk depends on actual runtime reachability and versions deployed; no exploit testing was performed.
- **Recommendation:** Schedule a pinned-lock upgrade PR with regression tests and `pip-audit` re-run; do not apply upgrades during the current freeze. Track the one `pyjwt` advisory without a fix separately for compensating controls or vendor guidance.

### B-04 — Medium — CI echoes raw test output and uploads raw test artifacts

- **Location:** `.github/workflows/v2-full-suite.yml:66-68`, `:75-80`, `:89-94`
- **Type:** CI log/artifact data exposure
- **Evidence:** On failure, bootstrap/test output lines are echoed into workflow error annotations (`echo "::error::$clean"`, truncated to 180 chars) and `pytest-run.txt` plus `pytest-report.xml` are uploaded as artifacts. The workflow limits token permissions to `contents: read` and uses throwaway CI-only values for Postgres/Redis/JWT/admin settings (`:26`, `:45`, `:51-52`), so no repository secrets are directly referenced.
- **Impact:** Test logs, tracebacks, request bodies, fixture data, or future PII/secrets emitted by tests could be published in Actions logs/artifacts to anyone with repo read access and retained for the artifact retention period.
- **Recommendation:** Avoid echoing raw lines into annotations (emit only a bounded failure summary/check name), configure short artifact retention, and ensure tests never log request bodies/env values. If raw artifacts are required for triage, restrict their visibility/retention and add automated redaction. The second workflow (`v2-isolation.yml`) does not upload artifacts.

### B-05 — Medium — Bandit: 29 medium findings requiring manual triage

- **Location:** see representative entries below; full JSON report is in the external audit temp directory
- **Type:** Static-analysis findings (not confirmed vulnerabilities)
- **Evidence:** Bandit reported **0 high, 29 medium, 125 low**. The medium set consists of:
  - **B608 string-built SQL (26 sites):** `alembic/versions/0002_rls_portfolio.py:120,185`; `alembic/versions/0004_full_operational_rls_and_composite_fks.py:91,127,138,150,161,335,357`; `app/automation_engine/n8n_claim.py:169`; `app/migration/app_dual_write.py:267,631,636`; `app/migration/crash_boundary_worker.py:99,110,121`; `app/migration/post_cutover_rollback_drill.py:374,381,390`; `app/migration/reconciliation_sweep.py:91,97,111,125`; `scripts/benchmark_staging.py:67,449`; `scripts/prove_inf01_s3_drill.py:212`
  - **B310 URL open scheme (2 sites):** `app/services/tenant_delivery.py:146`; `live_dr.py:177`
  - **B314 XML parsing (1 site):** `scripts/check_v2_suite_provenance.py:53`
- **Impact:** Most B608 hits use f-strings for column/table identifiers or static migration names rather than request input, but identifiers derived from configuration or external input could become injection vectors. B310 accepts URLs from config; scheme validation should reject `file:` and unexpected schemes. B314 parses a CI-generated local report; risk is low but untrusted XML parsing is flagged.
- **Recommendation:** Manually review each B608 site and assert identifiers come from allowlisted constants; validate URL schemes before `urlopen`; use `defusedxml` or confirm report provenance. No code changes made.

### B-06 — Low — Tracked evidence log contains a loopback disposable DB credential

- **Location:** `plans/evidence/APP_DUAL_WRITE_INTEGRATION.log:2`
- **Introduced in:** commit `14878b0`
- **Type:** Credential in log artifact
- **Redacted evidence:** `postgresql://<user>:<REDACTED>@<loopback>:5432/<disposable_db> (disposable synthetic DB on loopback)`
- **Impact:** Low: short credential for a disposable loopback database, but raw connection strings should not be committed.
- **Recommendation:** Redact credentials from generated evidence logs before committing; regenerate the log with the DSN masked.

### B-07 — Low — GitHub Actions pinned to mutable tags

- **Location:** `.github/workflows/v2-full-suite.yml:54,55,89`; `.github/workflows/v2-isolation.yml:55,56`
- **Type:** CI supply-chain hygiene
- **Evidence:** `actions/checkout@v4`, `actions/setup-python@v5`, `actions/upload-artifact@v4` use major-version tags instead of commit SHAs; container images use mutable major tags (`postgres:18`, `redis:8.8.0`).
- **Impact:** An upstream tag compromise or unexpected release could alter CI behavior. Mitigated by `permissions: contents: read` and absence of repository secrets.
- **Recommendation:** Pin actions to verified commit SHAs (and optionally image digests) with Dependabot/Renovate or a documented update process.

---

## Appendix — false positives / expected placeholders

- **gitleaks git (20 hits):** documentation `curl` examples with demo `X-API-Key`/Bearer values; test constants (`tests/test_live_migration.py:95-106`, `tests/test_p0_security_remediation.py:442`, `gate_isolation_test.py:8-9`); historical seed/demo keys; variable-name false positives (`calendar_executor.py:62`). No live credential was identified.
- **TruffleHog (17 unverified hits):** Postgres detectors in tests using synthetic hosts such as `example.test`, `*.render.com` placeholders, and loopback with dummy users/passwords. None verified.
- **gitleaks dir (191 hits):** 175 are vendor/build artifacts under `.venv/` or `frontend/.next/`; the remaining hits are the 9 local `.env` matches, the untracked `RESUME_EVIDENCE.md`, docs examples, ignored `my-project-*.json` service-account file, and test literals. `.env`, `.next`, and `my-project-*.json` are ignored and absent from all git history.
- **Targeted tracked scan:** literal `api_key=` assignments in seed/test/proof scripts were checked and classified as low-entropy synthetic placeholders (demo/test/phase keys), not production credentials. `JWT_SECRET`/`TENANT_SECRETS_KEY` occurrences in tests/scripts are variable name references, not hardcoded secrets. CI `JWT_SECRET_KEY`/`ADMIN_API_KEY` values are explicitly documented throwaway CI-only values.
- **Working-tree hygiene:** No raw scanner reports, `.env` contents, or real PII were written into the repository. All raw reports remain outside the repo.

---

## Recommended follow-up order (not executed)

1. Rotate the loopback/script password from `B-01` if reused anywhere; remove the literal default in a normal code PR.
2. Patch `next` and the pinned Python lock in a controlled, tested upgrade PR after the freeze.
3. Harden CI logging/artifacts (`B-04`) and pin actions (`B-07`).
4. Triage Bandit B608/B310/B314 sites and redact tracked evidence log (`B-05`, `B-06`).
