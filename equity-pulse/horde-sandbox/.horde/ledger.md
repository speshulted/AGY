# Horde Ledger

## Run 2 — horde (2026-12-11 20:00 ET)

Claims are recorded before investigation starts. Each reviewer is cross-verified by another.

| Reviewer | Claimed idea (focus) | Verified by | Status |
|---|---|---|---|
| R1 | Authorization / object-level access (IDOR) | R2 | verified (R1-2 partly disputed) |
| R2 | Input validation / path traversal / injection | R3 | verified (R2-2 partly disputed) |
| R3 | Privilege and role logic | R4 | verified |
| R4 | Data exposure / robustness / error handling | R1 | verified (R4-7 rejected as informational) |

Result: `.horde/horde_findings.md`, with 3 High, 3 Medium and 3 Low findings. `python -B .horde/repro.py` reproduces 16 of 16 checks.

## Fixes (2026-12-14)

All 9 horde findings are fixed in `sample_api.py`.
- `python -B .horde/test_fixes.py` passes 10 of 10.
- The original code is kept as `.horde/sample_api_prefix.py`. `repro.py` now runs against that copy and still reproduces 16 of 16 checks.
- Behavior changes for callers:
  - `export_report` returns a status dict, not a `str`.
  - `update_role` returns only `id` and `role`.
  - `is_internal` is ignored.
  - New statuses: 401 (unknown caller), 400 (bad input or role), 409 (last admin).

## Run 1 — solo review (2026-12-10)

| ID | Idea | Claimed by | Status |
|----|------|-----------|--------|
| H1 | IDOR in `get_invoice` | antigravity | verified |
| H2 | Path traversal in `export_report` | antigravity | verified |
| M1 | `is_internal` flag bypass in `update_role` | antigravity | verified |
| M2 | Unvalidated `new_role` | antigravity | verified |
| M3 | Last-admin lockout | antigravity | verified |
| L1 | Returned dicts alias shared store | antigravity | verified |
| L2 | Unhandled `KeyError` on missing user id | antigravity | verified |

Verification: `python .horde/repro.py` (run from `horde-sandbox/`).
