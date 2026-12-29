# Security Audit — Track B

**Auditor:** Aritro Bhattacharya
**Audit date:** 2026-12-29
**Repository:** `imperiondata/real-estate-ai-lead-agent`
**Scanned commit:** `fec189a701c1d962454d0b858796f6bd53105949` (`feat/v2-multi-industry-staging`)
**Scope:** git history and working tree secrets, CI log/artifact exposure, Python/Node dependency vulnerabilities, SAST, and Phase 1/3 preparation.
**Constraints observed:** read-only audit; no changes to `remediation/p0-security-fixes` (`836079ac`), migrations `0001`–`0004`, migration `0005`, `V2_DUAL_WRITE`, or deployment configuration. No credentials were validated against any service, and no local ignored files were modified or deleted.

> All findings below are redacted (path:line, finding type, and non-secret context only). Raw scanner outputs were written outside the repository and are not committed.

---

## Executive summary

| Severity | Count | Summary |
|---|---:|---|
| **Critical** | 0 | No verified live production secret or real client PII found in scanned tracked history. Local ignored/untracked credential material is ranked separately in `B-06` (not committed). |
| **High** | 3 | Hardcoded non-placeholder loopback DB credential in a tracked script; critical-severity `next` advisories in frontend; 45 unique advisories across 7 pinned backend packages in `requirements.lock`. |
| **Medium** | 3 | CI uploads/echoes raw pytest output without redaction; 29 Bandit medium findings requiring manual triage (SQL-string construction, URL scheme, XML parsing); local ignored/untracked credential material in the working tree. |
| **Low** | 2 | Tracked evidence log contains a loopback disposable DSN credential; GitHub Actions are tag-pinned rather than SHA-pinned. |

**Key points**
- `gitleaks git --all` returned 20 historical hits and TruffleHog returned 17 unverified hits; all were triaged as test/documentation placeholders (demo API keys, synthetic `example.test`/loopback DSNs) or non-secret false positives. None were verified live credentials.
- A targeted DSN scan found the real issue gitleaks missed: a tracked script default argument containing a non-placeholder password for a loopback database (`B-01`), plus a similar loopback disposable credential in an evidence log (`B-07`).
- `gitleaks dir` returned 191 working-tree hits: 175 are ignored build/vendor artifacts under `.venv/` or `frontend/.next/`; 5 are tracked documentation/test false positives; and 11 are local ignored/untracked credential-like files: `.env` (9 matches at lines 2, 5, 15, 19, 28, 109, 159, 160, 165), `my-project-0047-503215-b3b1c8b87623.json:5` (private key), and untracked `RESUME_EVIDENCE.md:271`. `.env` and the service-account JSON are ignored and absent from all git history; the untracked file was left untouched/unstaged. These local working-tree items are ranked in `B-06`.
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
| Targeted pattern scan | Custom read-only Python scan (path:line + category only) | all tracked files at the scanned commit; explicit scoped scan over 160 files in `.github/workflows/`, `plans/`, `scripts/`, and `tests/`; checked key prefixes (`EAAl`, `re_`, `sk-`, `AIza`, `ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_`), DSNs, `webhook[.]site`, `JWT_SECRET`, `TENANT_SECRETS_KEY`, hardcoded passwords, Bearer literals, and `api_key`/`token` assignments. Full redacted inventory in Appendix A. |
| CI review | Static review of `.github/workflows/v2-full-suite.yml` and `v2-isolation.yml` plus referenced scripts | logs, annotations, artifacts, permissions |
| Python dependency + SAST | pip-audit 2.10.1 (`requirements.txt` and `requirements.lock`), Bandit 1.9.4 (`-r . -x ./tests,./.venv -ll`) | backend/scripts/migrations |
| Node audit | npm 11.21.3 / Node 26.14.0 `npm audit --json` | `frontend/` (lockfile unchanged) |

Raw scanner outputs (gitleaks git/dir, TruffleHog, pip-audit, npm audit, Bandit) were saved outside the repository in the operator temp workspace and are not committed.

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
- **Redacted evidence:** `default="postgresql://<REDACTED>@<loopback>:5432/<drill_db>"` (URL-encoded literal password; user and value omitted)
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

### B-06 — Medium — Local ignored/untracked credential material present in working tree

- **Locations (redacted; values not reproduced):**
  - `.env:2,5,15,19,28,109,159,160,165` — 9 gitleaks matches (`gcp-api-key`, `jwt`, `generic-api-key`); ignored via `.gitignore:4`
  - `my-project-0047-503215-b3b1c8b87623.json:5` — `private-key` match (service-account JSON); ignored via `.gitignore:11`
  - `RESUME_EVIDENCE.md:271` — `generic-api-key` match; untracked and not ignored; left untouched/unstaged per task constraints
- **Git/history status:** `.env` and `my-project-*.json` are ignored, not tracked, and absent from all refs/history. `RESUME_EVIDENCE.md` is untracked and was not committed. None of these files were modified or removed during this read-only audit.
- **Type:** Local working-tree credential material (not a git-tracked leak)
- **Impact:** Credential-like material is not exposed through the repository or its history, but remains on the workstation in the repository folder. It could leak through local archives/backups, CI runners/caches, accidental `git add -f`, or future misconfiguration. The service-account private key is the highest-value local item.
- **Recommendation:** Confirm these are intended local-only credentials and keep the ignore rules intact. Move the service-account key out of the repo working directory or into a secret manager; rotate any key believed exposed; decide with the owner whether `RESUME_EVIDENCE.md` should be removed or ignored. No changes were made here.

### B-07 — Low — Tracked evidence log contains a loopback disposable DB credential

- **Location:** `plans/evidence/APP_DUAL_WRITE_INTEGRATION.log:2`
- **Introduced in:** commit `14878b0`
- **Type:** Credential in log artifact
- **Redacted evidence:** `# database: postgresql://<REDACTED>@<loopback>:5432/<disposable_db> (disposable synthetic DB on loopback)`
- **Impact:** Low: short credential for a disposable loopback database, but raw connection strings should not be committed.
- **Recommendation:** Redact credentials from generated evidence logs before committing; regenerate the log with the DSN masked.

### B-08 — Low — GitHub Actions pinned to mutable tags

- **Location:** `.github/workflows/v2-full-suite.yml:54,55,89`; `.github/workflows/v2-isolation.yml:55,56`
- **Type:** CI supply-chain hygiene
- **Evidence:** `actions/checkout@v4`, `actions/setup-python@v5`, `actions/upload-artifact@v4` use major-version tags instead of commit SHAs; container images use mutable major tags (`postgres:18`, `redis:8.8.0`).
- **Impact:** An upstream tag compromise or unexpected release could alter CI behavior. Mitigated by `permissions: contents: read` and absence of repository secrets.
- **Recommendation:** Pin actions to verified commit SHAs (and optionally image digests) with Dependabot/Renovate or a documented update process.

---

## Appendix A — Redacted targeted pattern scan evidence

**Scope:** all tracked files at the scanned commit (this report excluded so its redacted examples do not match); explicit prefix-scoped scan over 160 files in `.github/workflows/`, `plans/`, `scripts/`, and `tests/`. No raw values are reproduced.

### A.1 Zero-hit pattern checks (all tracked files)

| Pattern / category | Hits | Note |
|---|---:|---|
| Meta token prefix `EAAl...` | 0 | No matches |
| Resend key prefix `re_...` | 0 | No matches |
| OpenAI-style key prefix `sk-...` | 0 | No matches |
| Google API key prefix `AIza...` | 0 | No matches |
| GitHub token prefixes `ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_` | 0 | No matches |
| `webhook[.]site` | 0 | Bracketed here only to avoid a self-match in this report |
| `JWT_SECRET` name/literal | 0 | No matches |
| `TENANT_SECRETS_KEY` name references | 7 | Env-var/documentation references only; no literal value (listed below) |

### A.2 DSN / connection-string matches (83 sites)

Two sites contain literal passwords and are ranked above:
- `scripts/verify_restore_integrity.py:25` — loopback PostgreSQL, URL-encoded literal password (`B-01`; reclassified from a template heuristic on manual review).
- `plans/evidence/APP_DUAL_WRITE_INTEGRATION.log:2` — loopback PostgreSQL, short literal password (`B-07`).

Remaining 81 sites are placeholders, templates, docs examples, or passwordless Redis/local-only DSNs used by tests, CI, and drill scripts (hosts are loopback, `example.test`, `*.render.com`, or generic placeholder hosts):
- `.env.example:8,11`
- `.github/workflows/v2-full-suite.yml:45,46`
- `README.md:285,288,442`
- `app/migration/crash_boundary_worker.py:40`
- `app/migration/isolated_drill.py:33,35`
- `app/migration/isolation_drill.py:26,28`
- `app/migration/post_cutover_rollback_drill.py:40,42`
- `app/migration/process_restart_worker.py:37,39`
- `app/migration/reliability_drill.py:24,26`
- `config.py:29`
- `docs/BACKUP_RESTORE_DRILL.md:27`
- `docs/MAINTENANCE.md:148`
- `scripts/benchmark_staging.py:511,512`
- `scripts/prove_staging_e2e_agency.py:423,424`
- `scripts/prove_staging_postgres_rls.py:214`
- `scripts/prove_v2_app_rollback.py:35,37`
- `scripts/verify_restore_integrity.py:7`
- `task3_runner.py:66`
- `tests/conftest.py:15`
- `tests/test_e0_env.py:93`
- `tests/test_e1_eventbus.py:112,237,593`
- `tests/test_e1b_sse.py:34,107,253`
- `tests/test_inf01_s3_drill_guard.py:11,29,37,50,52`
- `tests/test_live_dr.py:22,24,30,35`
- `tests/test_live_migration.py:28`
- `tests/test_local_backup_guard.py:13,14,22`
- `tests/test_staging_postgres_rls.py:37`
- `tests/test_v2_app_dual_write_integration.py:40,42`
- `tests/test_v2_benchmark_stub.py:35,36,47`
- `tests/test_v2_catalog_pricing.py:31,34`
- `tests/test_v2_crash_boundaries.py:33,35,286`
- `tests/test_v2_full_operational_rls.py:44`
- `tests/test_v2_industry_profile_store.py:34,37`
- `tests/test_v2_migration_dry_run.py:202,204,205,213`
- `tests/test_v2_post_cutover_rollback.py:37`
- `tests/test_v2_track_a_isolation.py:35`
- `tests/test_v2_track_a_onboarding.py:42`
- `tests/test_v2_track_a_proof_scripts.py:24,25,134,135,136,167`
- `tests/test_v2_track_a_rbac.py:41`
- `tests/test_v2_track_a_rls.py:30`
- `tests/test_v2_track_a_schema.py:29`

### A.3 Other pattern hits (all non-secret placeholders/names)

- **`TENANT_SECRETS_KEY` name references (7):** `app/tenancy/onboarding.py:40,332`; `scripts/prove_staging_e2e_agency.py:78`; `tests/test_v2_track_a_onboarding.py:130,141,249,264`.
- **Literal `api_key`/`token`/`password` assignment regex hits (21 lines, all reviewed as low-entropy demo/test placeholders; values not reprinted):** `dashboard/script.js:1`; `docs/EMAIL_ESCALATION_TESTING.md:75`; `scripts/benchmark_staging.py:150,157`; `scripts/prove_staging_e2e_agency.py:110,118`; `scripts/prove_v2_app_rollback.py:133`; `seed.py:24,76`; `tests/test_e4_followup.py:37`; `tests/test_live_dr.py:51`; `tests/test_twilio_auth.py:52,65,78`; `tests/test_v2_app_dual_write_integration.py:101`; `tests/test_v2_catalog_pricing.py:80`; `tests/test_v2_crash_boundaries.py:96`; `tests/test_v2_track_a_isolation.py:42,43`; `tests/test_v2_track_a_onboarding.py:49`; `tests/test_v2_track_a_rbac.py:47`. `tests/test_live_dr.py:51` is a redaction assertion string; the others are seed/demo/proof selector labels or obvious test fixture passphrases.
- **Literal Bearer auth headers (2):** `README.md:392`; `docs/N8N_GOOGLE_CREDENTIALS_SETUP.md:343` — documentation `curl` examples with placeholder auth values (also seen as curl-auth-header false positives in gitleaks).

---

## Appendix B — False positives / expected placeholders

- **gitleaks git (20 hits across all refs):** documentation `curl`/example auth headers (`AGENTS.md:290`, `README.md:357,391`, `docs/MAINTENANCE.md:252,256`, `docs/N8N_GOOGLE_CREDENTIALS_SETUP.md:342`, `plans/IREIOS_3.0_API_SSE_CONTRACTS.md:24`, `negotiation.md:88,94,245,259,263,447`); test/demo constants (`tests/test_live_migration.py:95`, `tests/test_p0_security_remediation.py:442`, `gate_isolation_test.py:8-9`, `smoke_test.py:11`, `plans/progress_reports/PROGRESS_REPORT_ARITRO_BACKEND_ARCHITECTURE.md:72`); variable-name false positive (`app/execution_engine/calendar_executor.py:62`). No live credential was identified in git history.
- **TruffleHog (17 unverified hits):** Postgres detectors in tests using synthetic hosts such as `example.test`, `*.render.com` placeholders, and loopback with dummy users/passwords. None verified.
- **gitleaks dir (191 hits):** 175 are ignored build/vendor artifacts under `.venv/` or `frontend/.next/`; 5 are tracked false positives (`README.md:391`, `docs/N8N_GOOGLE_CREDENTIALS_SETUP.md:342`, `app/execution_engine/calendar_executor.py:121`, `tests/test_live_migration.py:106`, `tests/test_p0_security_remediation.py:442`); 9 are local `.env` matches, 1 is the ignored `my-project-*.json` private-key match, and 1 is untracked `RESUME_EVIDENCE.md:271`. The local/untracked files are ranked in `B-06` with paths/lines only; none are in git history.
- **Working-tree hygiene:** No raw scanner reports, `.env` contents, credential values, or real PII were written into the repository. All raw reports remain outside the repo.

---

## Recommended follow-up order (not executed)

1. Rotate the loopback/script password from `B-01` if reused anywhere; remove the literal default in a normal code PR.
2. Patch `next` and the pinned Python lock in a controlled, tested upgrade PR after the freeze (`B-02`, `B-03`).
3. Harden CI logging/artifacts (`B-04`), review local credential storage/rotation (`B-06`), and pin actions (`B-08`).
4. Triage Bandit B608/B310/B314 sites and redact the tracked evidence log (`B-05`, `B-07`).
