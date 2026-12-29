# Phase 1 synthetic fixtures

**Status:** docs/fixtures only — no production code, migrations, or live provider calls.

All data in this directory is synthetic:

- Phone numbers use the fake Indian range `+91 99999 000xx` / `9199999000xx`.
- Emails use `@example.test`.
- Webhook IDs use `wamid.TEST-...` and fake business/phone IDs.
- Names, locations, and projects are generic test labels only.
- No real client, lead, pricing, address, credential, or production ID is present.

## Files

| File | Purpose | Related test cases |
|---|---|---|
| `meta_webhooks/valid_text.json` | Valid Meta WhatsApp inbound text webhook body; sign at test runtime with the test-only app secret. | P1-HMAC-01, P1-WAMID-01 |
| `meta_webhooks/tampered_text.json` | Same `wamid` with a modified text body; send with the signature computed for `valid_text.json` to prove raw-body HMAC rejection. | P1-HMAC-03, P1-HMAC-04 |
| `meta_webhooks/duplicate_wamid.json` | Duplicate delivery of the same inbound `wamid` (timestamp advanced by 1 second). | P1-WAMID-01, P1-WAMID-02 |
| `meta_webhooks/out_of_order_delivered.json` | Older `delivered` status arriving after an outbound message was already marked replied/terminal. | P1-WAMID-03 / ordering case |
| `csv/leads_clean.csv` | Clean synthetic leads for baseline import. | P1-CSV-01 |
| `csv/leads_unverified_quarantine.csv` | Mixed `source_verification_status` rows (`unverified`, `unverified_no_consent`, `verified`) to prove only unverified rows are quarantined. | P1-CSV-02, P1-CSV-03 |
| `csv/leads_formula_injection.csv` | Formula/DDE-style payloads in identifier and text cells (`=`, `+`, `-`, `@`, leading tab, `HYPERLINK`, quoted DDE form). | P1-CSV-04, P1-CSV-05 |
| `manifest.json` | Machine-readable map of fixtures to planned case IDs and signature notes. | all |

## HMAC fixture rules

- Do **not** commit a Meta app secret, even a real-looking one.
- Tests should compute `X-Hub-Signature-256` at runtime over the **raw request body bytes** using a clearly fake test secret supplied by the test harness (for example an env var named `PHASE1_TEST_META_SECRET` with a value explicitly marked test-only in test code).
- Valid case: send `valid_text.json` bytes with `sha256=<hex HMAC-SHA256(secret, raw_body)>`.
- Tampered case: compute the signature over `valid_text.json`, then send `tampered_text.json` bytes with that signature.
- Missing-header and malformed-header cases reuse `valid_text.json` with no/incorrect signature.

## Ordering fixture note

`out_of_order_delivered.json` uses `timestamp=1767000050` for `wamid.TEST-OUTBOUND-0001`. The test setup should seed that outbound message/reply as already advanced (for example replied/read at `1767000100`) before posting this fixture. Expected outcome: no state regression, no duplicate outbound action, and an audit entry for ignored stale status.

## CSV safety

The CSV files are inert text. Do not open them in a spreadsheet for review; parse them with Python's `csv` module or a text editor. `leads_formula_injection.csv` intentionally contains formula-like strings and a leading tab to test import neutralization and export escaping.
